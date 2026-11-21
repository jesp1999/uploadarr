"""Plan, apply and undo filings of uploaded files into the Uploads_* libraries.

Rules enforced here:
- Files are hardlinked into the library first; the staged copy is removed only after the database
  commit, so a failed batch leaves the upload exactly where it was.
- Existing destination files are never overwritten.
- Source and target must be on one filesystem and reachable through one mount.
- A batch applies fully or not at all.
- Undo links the file back into staging before it removes anything from the library.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .db import log_event, now_iso
from .media import VIDEO_EXTS, QueueItem

UNSAFE = str.maketrans({":": " -", "/": "-", "\\": "-", "*": "", "?": "", '"': "'",
                        "<": "", ">": "", "|": "-"})
EPISODE_RE = re.compile(r"S(\d{1,4})E(\d{1,4})", re.I)
YEAR_SUFFIX = re.compile(r"\s*\(\d{4}\).*$")
MAX_NAME_BYTES = 150
MAX_FILENAME_BYTES = 240
XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
TYPES = ("show", "movie", "video", "music", "audiobook", "book")
FFMPEG_TIMEOUT = 600
TYPE_LABELS = {"show": "a show episode", "movie": "a movie", "video": "a video", "music": "music",
               "audiobook": "an audiobook", "book": "a book"}
# What each kind of upload (set by its extension and probe) may be filed as.
ALLOWED_TYPES = {"video": ("show", "movie", "video"), "audio": ("music", "audiobook"), "book": ("book",),
                 "album": ("music",)}


def allowed_types(kind: str) -> tuple[str, ...]:
    return ALLOWED_TYPES.get(kind, ())


class FilingError(Exception):
    pass


def safe_name(raw: str) -> str:
    """Turn a title into one safe path component, or raise."""
    text = unicodedata.normalize("NFKC", raw or "").translate(UNSAFE)
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = re.sub(r"\s+", " ", text).strip(" .")
    encoded = text.encode("utf-8")[:MAX_NAME_BYTES]
    text = encoded.decode("utf-8", "ignore").strip(" .")
    if not text:
        raise FilingError(f"Name is empty after cleaning: {raw!r}")
    return text


def _xml(root_tag: str, fields: list[tuple[str, object]]) -> bytes:
    root = ET.Element(root_tag)
    for tag, value in fields:
        if value not in (None, ""):
            ET.SubElement(root, tag).text = XML_ILLEGAL.sub("", str(value))
    # Stop Jellyfin filling gaps from TMDB/TVDB: it would attach another title's plot and director.
    ET.SubElement(root, "lockdata").text = "true"
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


@dataclass
class TrackEdit:
    """What the admin confirmed for one track of an album."""
    rel: str
    disc: int | None
    track: int | None
    title: str
    artist: str | None = None


@dataclass
class Classification:
    type: str  # one of TYPES
    title: str = ""
    year: int | None = None
    show: str | None = None
    season: int = 1
    episode: int | None = None
    show_plot: str | None = None
    show_year: int | None = None  # new shows only
    name: str | None = None  # video only
    folder: str | None = None  # video only: subfolder path under the Videos root, "/"-separated
    artist: str | None = None  # music only
    album: str | None = None  # music only
    track: int | None = None  # music only
    author: str | None = None  # book and audiobook
    plot: str | None = None
    medium: str | None = None  # album only: CD, Vinyl, Digital Media
    tracks: list[TrackEdit] = field(default_factory=list)  # album only


@dataclass
class Op:
    kind: str  # link | write | retag
    dst: Path
    role: str
    src: Path | None = None
    data: bytes | None = None
    tags: dict[str, object] | None = None  # retag only


@dataclass
class ShowContext:
    name: str
    folder: Path
    premiered: str | None
    exists: bool
    show_id: int | None
    year: int | None = None
    used: dict[int, set[int]] = field(default_factory=dict)
    ops: list[Op] = field(default_factory=list)
    manifest: dict = field(default_factory=lambda: {"files": [], "dirs": []})


@dataclass
class Entry:
    item: QueueItem
    cls: Classification
    root: Path
    dest: Path | None = None
    ops: list[Op] = field(default_factory=list)
    show: ShowContext | None = None
    season: int | None = None
    episode: int | None = None
    manifest: dict = field(default_factory=lambda: {"files": [], "dirs": [], "restore": []})

    @property
    def display(self) -> str:
        return self.cls.name or self.cls.title


@dataclass
class Plan:
    entries: list[Entry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    shows: dict[str, ShowContext] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def all_ops(self) -> list[Op]:
        ops: list[Op] = [op for show in self.shows.values() for op in show.ops]
        return ops + [op for entry in self.entries for op in entry.ops]


def _season_dir(folder: Path, season: int) -> Path:
    """Reuse an existing 'Season 1' folder rather than adding a 'Season 01' twin."""
    for candidate in (f"Season {season:02d}", f"Season {season}"):
        if (folder / candidate).is_dir():
            return folder / candidate
    return folder / f"Season {season:02d}"


def _episodes_on_disk(folder: Path, season: int) -> set[int]:
    directory = _season_dir(folder, season)
    if not directory.is_dir():
        return set()
    found = set()
    for child in directory.iterdir():
        match = EPISODE_RE.search(child.name)
        if match and child.suffix.lower() in VIDEO_EXTS and int(match[1]) == season:
            found.add(int(match[2]))
    return found


def _used_episodes(conn: sqlite3.Connection, ctx: ShowContext, season: int) -> set[int]:
    if season not in ctx.used:
        used = _episodes_on_disk(ctx.folder, season)
        if ctx.show_id is not None:
            rows = conn.execute("SELECT episode FROM filings WHERE show_id = ? AND season = ?",
                                (ctx.show_id, season))
            used |= {row["episode"] for row in rows}
        ctx.used[season] = used
    return ctx.used[season]


def next_episode(cfg: Config, conn: sqlite3.Connection, show: str, season: int = 1) -> int:
    """Default episode number for the form."""
    try:
        ctx = _resolve_show(cfg, conn, show, None)
    except FilingError:
        return 1
    return max(_used_episodes(conn, ctx, season), default=0) + 1


def existing_shows(cfg: Config, conn: sqlite3.Connection) -> list[str]:
    names = {row["folder"] for row in conn.execute("SELECT folder FROM shows")}
    try:
        names |= {child.name for child in cfg.shows_dir.iterdir() if child.is_dir()}
    except OSError:
        pass
    return sorted(names, key=str.casefold)


def _subpath_parts(raw: str | None) -> list[str]:
    """Split 'Comedy/Sketches' into safe components. Empty input means no subfolder."""
    return [safe_name(part) for part in (raw or "").replace("\\", "/").split("/") if part.strip()]


def _has_video(directory: Path) -> bool:
    try:
        return any(child.suffix.lower() in VIDEO_EXTS and child.is_file() for child in directory.iterdir())
    except OSError:
        return False


def video_folders(cfg: Config, max_depth: int = 3) -> list[str]:
    """Category folders under the Videos root, skipping per-video folders."""
    found: list[str] = []

    def walk(directory: Path, prefix: str, depth: int) -> None:
        try:
            children = sorted((c for c in directory.iterdir() if c.is_dir()), key=lambda c: c.name.casefold())
        except OSError:
            return
        for child in children:
            if _has_video(child):
                continue
            path = f"{prefix}{child.name}"
            found.append(path)
            if depth < max_depth:
                walk(child, path + "/", depth + 1)

    walk(cfg.videos_dir, "", 1)
    return found


def _reuse_dir(parent: Path, name: str) -> Path:
    """An existing child folder matching case-insensitively, else the path a new one would have."""
    try:
        match = next((c for c in parent.iterdir() if c.is_dir() and c.name.casefold() == name.casefold()), None)
    except OSError:
        match = None
    return match or parent / name


def resolve_video_folder(cfg: Config, raw: str | None) -> Path:
    """Map a typed subfolder onto existing folders case-insensitively, so 'vsauce' reuses 'Vsauce'."""
    current = cfg.videos_dir
    for part in _subpath_parts(raw):
        current = _reuse_dir(current, part)
    return current


def _child_names(root: Path) -> list[str]:
    try:
        names = [child.name for child in root.iterdir() if child.is_dir()]
    except OSError:
        return []
    return sorted(names, key=str.casefold)


def existing_artists(cfg: Config) -> list[str]:
    return _child_names(cfg.music_dir)


def existing_authors(cfg: Config, kind: str) -> list[str]:
    return _child_names(cfg.audiobooks_dir if kind == "audiobook" else cfg.books_dir)


def _clean_tag(value: object) -> str:
    return "".join(ch for ch in str(value) if unicodedata.category(ch)[0] != "C").strip()


def _retag_audio(op: Op) -> str:
    """Copy the audio (and cover) into a hidden temp file with the chosen tags, then link it into place.

    The link fails if the destination exists, so nothing is ever overwritten, and the file only
    appears under its real name once it is complete. Returns its sha256.
    """
    # A short fixed-length name: the real filename can already be near the 255-byte limit.
    tmp = op.dst.with_name(f".{hashlib.sha1(str(op.dst).encode()).hexdigest()[:16]}.partial{op.dst.suffix}")
    tags: list[str] = []
    for key, value in (op.tags or {}).items():
        if value not in (None, ""):
            tags += ["-metadata", f"{key}={_clean_tag(value)}"]

    def run(with_cover: bool) -> subprocess.CompletedProcess:
        maps = ["-map", "0:a"] + (["-map", "0:v?"] if with_cover else [])
        command = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(op.src), *maps,
                   "-c", "copy", "-map_metadata", "0", *tags, str(tmp)]
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise FilingError(f"ffmpeg took longer than {FFMPEG_TIMEOUT} s on {op.src.name}") from exc

    try:
        done = run(True)
        if done.returncode != 0:  # some containers cannot carry the picture; keep the audio and tags
            done = run(False)
        if done.returncode != 0:
            detail = (done.stderr.strip().splitlines() or ["no output"])[-1]
            raise FilingError(f"ffmpeg could not write the tags for {op.src.name}: {detail}")
        digest = hashlib.sha256()
        with open(tmp, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        os.link(tmp, op.dst, follow_symlinks=False)
        return digest.hexdigest()
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def show_exists(cfg: Config, conn: sqlite3.Connection, raw: str) -> bool:
    """True when filing under this name would reuse a show, so its year is already fixed."""
    try:
        return _resolve_show(cfg, conn, raw, None).exists
    except FilingError:
        return True  # ambiguous name: the user has to pick an existing folder anyway


def _resolve_show(cfg: Config, conn: sqlite3.Connection, raw: str, first_date: str | None,
                  year: int | None = None) -> ShowContext:
    name = safe_name(raw)
    row = conn.execute("SELECT * FROM shows WHERE name = ? COLLATE NOCASE OR folder = ?",
                       (name, name)).fetchone()
    if row:
        return ShowContext(row["name"], cfg.shows_dir / row["folder"], row["premiered"], True, row["id"])
    if (cfg.shows_dir / name).is_dir():
        return ShowContext(YEAR_SUFFIX.sub("", name) or name, cfg.shows_dir / name, None, True, None)
    pattern = re.compile(re.escape(name) + r" \(\d{4}\)$", re.I)
    try:
        matches = [c for c in cfg.shows_dir.iterdir() if c.is_dir() and pattern.match(c.name)]
    except OSError:
        matches = []
    if len(matches) > 1:
        options = ", ".join(sorted(m.name for m in matches))
        raise FilingError(f"'{name}' matches several show folders; enter the exact one: {options}")
    if matches:
        return ShowContext(name, matches[0], None, True, None)
    if year is not None and not 1800 <= year <= 2999:
        raise FilingError(f"Show year must be between 1800 and 2999, not {year}")
    folder = f"{name} ({year})" if year else name
    return ShowContext(name, cfg.shows_dir / folder, None, False, None, year=year)


def _thumb_op(item: QueueItem, dst: Path) -> list[Op]:
    if not item.thumb:
        return []
    return [Op("link", dst.with_suffix(item.thumb.suffix.lower()), "thumbnail", src=item.thumb)]


def _plan_show(cfg: Config, conn: sqlite3.Connection, plan: Plan, entry: Entry) -> None:
    item, cls = entry.item, entry.cls
    if not (cls.show or "").strip():
        raise FilingError("Show name is required.")
    key = safe_name(cls.show).casefold()
    ctx = plan.shows.get(key)
    new_ctx = ctx is None
    if new_ctx:
        ctx = _resolve_show(cfg, conn, cls.show, None, cls.show_year or item.year)
        plan.shows[key] = ctx
    if cls.season < 0:
        raise FilingError("Season cannot be negative")
    used = _used_episodes(conn, ctx, cls.season)
    episode = cls.episode if cls.episode is not None else max(used, default=0) + 1
    if episode < 1:
        raise FilingError("Episode must be 1 or higher")
    if episode in used:
        raise FilingError(f"{ctx.name} S{cls.season:02d}E{episode:02d} is already taken")
    used.add(episode)

    title = safe_name(cls.title)
    stem = f"{safe_name(ctx.name)} - S{cls.season:02d}E{episode:02d} - {title}"
    dest = _season_dir(ctx.folder, cls.season) / f"{stem}{item.ext}"
    entry.show, entry.season, entry.episode, entry.dest = ctx, cls.season, episode, dest
    entry.ops = [
        Op("link", dest, "video", src=item.path),
        Op("write", dest.with_suffix(".nfo"), "nfo", data=_xml("episodedetails", [
            ("title", cls.title), ("showtitle", ctx.name), ("season", cls.season),
            ("episode", episode), ("plot", cls.plot or item.plot)])),
        *_thumb_op(item, dest.with_name(f"{dest.stem}-thumb.jpg")),
    ]
    if new_ctx and not ctx.exists:
        ctx.ops = [
            Op("write", ctx.folder / "tvshow.nfo", "show-nfo", data=_xml("tvshow", [
                ("title", ctx.name), ("plot", cls.show_plot or cls.plot or item.plot),
                ("year", ctx.year)])),
            *_thumb_op(item, ctx.folder / "poster.jpg"),
        ]


def _plan_single_folder(entry: Entry, base: str, parent: Path | None = None, nfo: bool = True,
                        poster: str = "poster.jpg") -> None:
    """Movies and Videos: <parent>/<base>/<base>.ext with an NFO and poster beside it."""
    item, cls = entry.item, entry.cls
    folder = (parent or entry.root) / base
    if folder.exists():
        raise FilingError(f"Folder already exists: {folder}")
    dest = folder / f"{base}{item.ext}"
    entry.dest = dest
    entry.ops = [Op("link", dest, "video", src=item.path)]
    if nfo:
        entry.ops.append(Op("write", dest.with_suffix(".nfo"), "nfo", data=_xml("movie", [
            ("title", cls.name or cls.title), ("plot", cls.plot or item.plot),
            ("year", cls.year or item.year)])))
    entry.ops += _thumb_op(item, folder / poster)


def _album_folder(artist_dir: Path, album_name: str, year: int | None) -> Path:
    """The album folder for a single track: an existing one for this album, else <Album> (<Year>)."""
    wanted = f"{album_name} ({year})" if year else album_name
    exact = _reuse_dir(artist_dir, wanted)
    if exact.exists():
        return exact
    pattern = re.compile(re.escape(album_name) + r"( \(\d{4}\))?$", re.I)
    try:
        matches = [c for c in artist_dir.iterdir() if c.is_dir() and pattern.match(c.name)]
    except OSError:
        matches = []
    return matches[0] if len(matches) == 1 else exact


def _plan_music(entry: Entry, naming: str = "short") -> None:
    """A single music file: <Artist>/<Album> (<Year>)/[NN - ]<Title>.ext, or the Lidarr filename when
    MUSIC_NAMING=lidarr, tagged with the chosen fields.
    """
    item, cls = entry.item, entry.cls
    artist, album = (cls.artist or "").strip(), (cls.album or "").strip()
    if not artist:
        raise FilingError("Artist is required.")
    if not album:
        raise FilingError("Album is required.")
    if not (cls.title or "").strip():
        raise FilingError("Title is required.")
    if cls.track is not None and cls.track < 1:
        raise FilingError("Track number must be 1 or higher")
    year = cls.year or item.year
    if year is not None and not 1800 <= year <= 2999:
        raise FilingError(f"Year must be between 1800 and 2999, not {year}")
    artist_name, album_name = safe_name(artist), safe_name(album)
    folder = _album_folder(_reuse_dir(entry.root, artist_name), album_name, year)
    name = _track_filename(artist_name, album_name, f"{cls.track:02d} - " if cls.track else "",
                           safe_name(cls.title), f" {item.quality}" if item.quality else "", naming)
    entry.dest = folder / f"{name}{item.ext}"
    entry.ops = [Op("retag", entry.dest, "audio", src=item.path, tags={
        "title": cls.title, "artist": artist, "album_artist": artist, "album": album,
        "track": cls.track, "date": year})]


def _fit_filename(prefix: str, title: str, tail: str) -> str:
    """prefix + title + tail, with the title shortened so the whole name stays under the filename limit."""
    room = MAX_FILENAME_BYTES - len(prefix.encode()) - len(tail.encode())
    cut = title.encode()[: max(room, 8)].decode("utf-8", "ignore").rstrip(". ")
    return f"{prefix}{cut}{tail}"


def _clip_bytes(text: str, limit: int) -> str:
    return text.encode()[:limit].decode("utf-8", "ignore").rstrip(". ")


def _track_filename(artist: str, album: str, number: str, title: str, tail: str, naming: str = "short") -> str:
    """The track's filename without its extension.

    short:  '[NN - ]<Title>', because the folders already say the artist and album.
    lidarr: '<Artist> - <Album> - [NN - ]<Title> <Quality>', your Lidarr format, within the filename limit; a very
            long artist and album pair is shortened first, then the title.
    """
    if naming != "lidarr":
        return _fit_filename(number, title, "")
    prefix = f"{artist} - {album} - {number}"
    if len((prefix + tail).encode()) > MAX_FILENAME_BYTES - 40:
        prefix = f"{_clip_bytes(artist, 50)} - {_clip_bytes(album, 50)} - {number}"
    return _fit_filename(prefix, title, tail)


def _plan_album(entry: Entry, naming: str = "short") -> None:
    """Album bundle: <Artist>/<Album> (<Year>)/[<Medium> NN/]NN - <Title>.ext plus cover.<ext>; with
    MUSIC_NAMING=lidarr the filename is <Artist> - <Album> - NN - <Title> <Quality> instead.
    """
    item, cls = entry.item, entry.cls
    artist, album = (cls.artist or "").strip(), (cls.album or "").strip()
    if not artist:
        raise FilingError("Album artist is required.")
    if not album:
        raise FilingError("Album title is required.")
    if not cls.tracks:
        raise FilingError("The album has no tracks.")
    if cls.year is not None and not 1800 <= cls.year <= 2999:
        raise FilingError(f"Year must be between 1800 and 2999, not {cls.year}")
    known = {t.rel: t for t in item.album.tracks}
    seen: set[tuple[int, int]] = set()
    edits = []
    for edit in cls.tracks:
        if edit.rel not in known:
            raise FilingError(f"Unknown track: {edit.rel}")
        label = Path(edit.rel).name
        if not (edit.title or "").strip():
            raise FilingError(f"{label}: a title is required.")
        if edit.track is None or edit.track < 1:
            raise FilingError(f"{label}: a track number of 1 or more is required.")
        if edit.disc is not None and edit.disc < 1:
            raise FilingError(f"{label}: the disc number must be 1 or more.")
        key = (edit.disc or 1, edit.track)
        if key in seen:
            raise FilingError(f"{label}: disc {key[0]} track {key[1]} is used twice.")
        seen.add(key)
        edits.append(edit)

    artist_name, album_name = safe_name(artist), safe_name(album)
    folder_name = f"{album_name} ({cls.year})" if cls.year else album_name
    artist_dir = _reuse_dir(entry.root, artist_name)
    folder = _reuse_dir(artist_dir, folder_name)
    if folder.exists():
        raise FilingError(f"Album folder already exists: {folder}")
    multi = len({e.disc or 1 for e in edits}) > 1
    medium = safe_name(cls.medium or item.album.medium or "CD")
    entry.dest = folder
    entry.ops = []
    for edit in sorted(edits, key=lambda e: (e.disc or 1, e.track)):
        disc, ext = edit.disc or 1, known[edit.rel].ext
        quality = known[edit.rel].quality
        directory = folder / f"{medium} {disc:02d}" if multi else folder
        name = _track_filename(artist_name, album_name, f"{edit.track:02d} - ", safe_name(edit.title),
                               f" {quality}" if quality else "", naming)
        entry.ops.append(Op("retag", directory / f"{name}{ext}", "audio", src=item.path / edit.rel, tags={
            "title": edit.title, "artist": edit.artist or artist, "album_artist": artist, "album": album,
            "track": edit.track, "disc": disc if multi else None, "date": cls.year}))
    if item.thumb:
        entry.ops.append(Op("link", folder / f"cover{item.thumb.suffix.lower()}", "thumbnail", src=item.thumb))


def _plan_author_title(entry: Entry, audiobook: bool) -> None:
    """Books and audiobooks: <root>/<Author>/<Title>/<Title>.ext."""
    item, cls = entry.item, entry.cls
    author = (cls.author or "").strip()
    if not author:
        raise FilingError("Author is required.")
    if not (cls.title or "").strip():
        raise FilingError("Title is required.")
    author_dir = _reuse_dir(entry.root, safe_name(author))
    _plan_single_folder(entry, safe_name(cls.title), parent=author_dir, nfo=False, poster="cover.jpg")
    if audiobook:
        meta = {"title": cls.title, "authors": [author]}
        if cls.year or item.year:
            meta["publishedYear"] = str(cls.year or item.year)
        entry.ops.append(Op("write", entry.dest.parent / "metadata.json", "metadata",
                            data=(json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode()))


def _check_paths(plan: Plan) -> None:
    seen: set[Path] = set()
    for entry in plan.entries:
        for op in entry.ops:
            if op.src is None or op.kind != "link":
                continue  # only hardlinks need a shared filesystem
            try:
                same = os.stat(op.src).st_dev == os.stat(entry.root).st_dev
            except OSError as exc:
                plan.errors.append(f"Cannot check {op.src}: {exc.strerror}")
                continue
            if not same:
                plan.errors.append(
                    f"Refusing to file: {op.src} and {entry.root} are on different filesystems.")
    for op in plan.all_ops():
        if op.dst in seen:
            plan.errors.append(f"Two items would write the same file: {op.dst}")
        seen.add(op.dst)
        if os.path.lexists(op.dst):
            plan.errors.append(f"Already exists, will not overwrite: {op.dst}")


def build_plan(cfg: Config, conn: sqlite3.Connection, pairs: list[tuple[QueueItem, Classification]]) -> Plan:
    plan = Plan()
    roots = {"show": cfg.shows_dir, "movie": cfg.movies_dir, "video": cfg.videos_dir,
             "music": cfg.music_dir, "audiobook": cfg.audiobooks_dir, "book": cfg.books_dir}
    for item, cls in pairs:
        root = roots.get(cls.type)
        if root is None:
            plan.errors.append(f"Unknown type: {cls.type!r}")
            continue
        if not root.is_dir():
            plan.errors.append(f"Library folder does not exist: {root}")
            continue
        if cls.type not in allowed_types(item.kind):
            plan.errors.append(f"{item.path.name} is {item.kind} and cannot be filed as {TYPE_LABELS[cls.type]}.")
            continue
        if not (item.path.is_dir() if item.kind == "album" else item.path.is_file()):
            plan.errors.append(f"The staged file is missing: {item.original_name}")
            continue
        entry = Entry(item, cls, root)
        try:
            if cls.type == "show":
                _plan_show(cfg, conn, plan, entry)
            elif cls.type == "movie":
                year = cls.year or item.year
                if not (cls.title or "").strip():
                    raise FilingError("Title is required.")
                if not year:
                    raise FilingError(f"'{cls.title}' has no year; enter one.")
                if not 1800 <= year <= 2999:
                    raise FilingError(f"Year must be between 1800 and 2999, not {year}")
                cls.year = year
                _plan_single_folder(entry, f"{safe_name(cls.title)} ({year})")
            elif cls.type == "music":
                (_plan_album if item.kind == "album" else _plan_music)(entry, cfg.music_naming)
            elif cls.type in ("book", "audiobook"):
                _plan_author_title(entry, cls.type == "audiobook")
            else:
                if not (cls.name or cls.title or "").strip():
                    raise FilingError("A name is required.")
                _plan_single_folder(entry, safe_name(cls.name or cls.title),
                                    resolve_video_folder(cfg, cls.folder))
        except FilingError as exc:
            plan.errors.append(str(exc))
            continue
        plan.entries.append(entry)
    _check_paths(plan)
    return plan


def _mkdirs(directory: Path, created: list[str]) -> None:
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        current = current.parent
    for path in reversed(missing):
        path.mkdir()
        created.append(str(path))


def _run_op(op: Op, manifest: dict, created: list[Path], created_dirs: list[str]) -> None:
    before = len(created_dirs)
    _mkdirs(op.dst.parent, created_dirs)
    manifest["dirs"].extend(created_dirs[before:])
    if op.kind == "retag":
        digest = _retag_audio(op)
        created.append(op.dst)
        manifest["files"].append({"path": str(op.dst), "kind": "write", "role": op.role, "sha256": digest})
    elif op.kind == "link":
        os.link(op.src, op.dst, follow_symlinks=False)
        created.append(op.dst)
        manifest["files"].append({"path": str(op.dst), "kind": "link", "role": op.role,
                                  "ino": os.stat(op.dst).st_ino})
    else:
        with open(op.dst, "xb") as handle:
            created.append(op.dst)
            handle.write(op.data)
        manifest["files"].append({"path": str(op.dst), "kind": "write", "role": op.role,
                                  "sha256": hashlib.sha256(op.data).hexdigest()})


def _rollback(files: list[Path], dirs: list[str]) -> None:
    for path in reversed(files):
        try:
            path.unlink()
        except OSError:
            pass
    for directory in reversed(dirs):
        try:
            os.rmdir(directory)
        except OSError:
            pass


def _friendly(exc: OSError, op: Op | None) -> str:
    where = f" ({op.dst})" if op else ""
    if exc.errno == errno.EXDEV:
        return ("Refusing to file: the source and target are on different filesystems or "
                f"separate mounts{where}. Mount their common parent once in the container.")
    if exc.errno == errno.EPERM and op and op.kind == "link":
        return (f"The kernel refused the hardlink{where}. With fs.protected_hardlinks=1 the app's "
                "user must own the source or have read and write access to it.")
    return f"Filing failed{where}: {exc.strerror or exc}"


def apply_plan(cfg: Config, conn: sqlite3.Connection, plan: Plan) -> None:
    """Create all files, record them, then remove the staged copies. Any failure undoes what was created."""
    if not plan.ok:
        raise FilingError("; ".join(plan.errors))
    created: list[Path] = []
    created_dirs: list[str] = []
    current: Op | None = None
    try:
        old_umask = os.umask(0o002)
        try:
            for ctx in plan.shows.values():
                for current in ctx.ops:
                    _run_op(current, ctx.manifest, created, created_dirs)
            for entry in plan.entries:
                # Video last: Jellyfin's folder monitor can index it the moment it appears, and an NFO
                # written afterwards is not re-read.
                for current in sorted(entry.ops, key=lambda op: op.role in ("video", "audio")):
                    _run_op(current, entry.manifest, created, created_dirs)
                    if current.src is not None and current.role in ("video", "audio", "thumbnail"):
                        entry.manifest["restore"].append({"from": str(current.dst), "to": str(current.src),
                                                          "role": current.role})
        finally:
            os.umask(old_umask)
        with conn:
            for ctx in plan.shows.values():
                if ctx.show_id is None:
                    ctx.show_id = conn.execute(
                        "INSERT INTO shows (name, folder, premiered, created_by_app, manifest, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (ctx.name, ctx.folder.name, ctx.premiered, 0 if ctx.exists else 1,
                         json.dumps(ctx.manifest, ensure_ascii=False), now_iso())).lastrowid
            for entry in plan.entries:
                cls = entry.cls
                metadata = {"title": cls.title, "name": cls.name, "year": cls.year, "uploader": entry.item.uploader,
                            "artist": cls.artist, "album": cls.album, "track": cls.track, "author": cls.author,
                            "tracks": len(cls.tracks) or None}
                conn.execute(
                    "INSERT INTO filings (item_id, type, source_path, dest_path, show_id, season,"
                    " episode, metadata, manifest, filed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry.item.item_id, cls.type, str(entry.item.path), str(entry.dest),
                     entry.show.show_id if entry.show else None, entry.season, entry.episode,
                     json.dumps(metadata, ensure_ascii=False),
                     json.dumps(entry.manifest, ensure_ascii=False), now_iso()))
                conn.execute("UPDATE uploads SET state = 'filed', updated_at = ? WHERE item_id = ?",
                             (now_iso(), entry.item.item_id))
                log_event(conn, entry.item.item_id, "file", {"type": cls.type, "dest": str(entry.dest)})
    except OSError as exc:
        _rollback(created, created_dirs)
        raise FilingError(_friendly(exc, current)) from exc
    except Exception:
        _rollback(created, created_dirs)
        raise
    for entry in plan.entries:
        _remove_staged(entry.item)


def _remove_staged(item: QueueItem) -> None:
    """Drop the staged copies once the library holds the file. Failures only leave stray staging files."""
    for path in (item.path, item.thumb):
        try:
            if path is not None:
                path.unlink()
        except OSError:
            pass
    shutil.rmtree(item.path.parent, ignore_errors=True)


def _remove_files(manifest: dict, kept: list[str]) -> None:
    for record in manifest.get("files", []):
        path = Path(record["path"])
        try:
            if record["kind"] == "link":
                intact = os.lstat(path).st_ino == record["ino"]
            else:
                intact = hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"]
        except FileNotFoundError:
            continue
        except OSError as exc:
            kept.append(f"{path} ({exc.strerror})")
            continue
        if intact:
            path.unlink()
        else:
            kept.append(f"{path} (changed since filing)")


def _remove_dirs(directories: list[str]) -> None:
    for directory in sorted(directories, key=len, reverse=True):
        try:
            os.rmdir(directory)
        except OSError:
            pass  # not empty or already gone


def _restore_staged(manifest: dict) -> None:
    """Link the filed video (and thumbnail) back to where they were staged, before anything is removed."""
    for record in manifest.get("restore", []):
        source, library = Path(record["to"]), Path(record["from"])
        if os.path.lexists(source):
            continue
        if not os.path.lexists(library):
            if record["role"] == "thumbnail":
                continue
            raise FilingError("The library copy is gone and the staged copy was removed, so this file "
                              "cannot be restored. Nothing was changed.")
        source.parent.mkdir(parents=True, exist_ok=True)
        os.link(library, source, follow_symlinks=False)


def undo_filing(cfg: Config, conn: sqlite3.Connection, item_id: str) -> list[str]:
    """Return a filed upload to the queue. Returns any paths left in place because they changed."""
    row = conn.execute("SELECT * FROM filings WHERE item_id = ?", (item_id,)).fetchone()
    if row is None:
        raise FilingError("That upload is not filed.")
    manifest = json.loads(row["manifest"])
    try:
        _restore_staged(manifest)
    except OSError as exc:
        raise FilingError(f"Could not restore the staged copy: {exc.strerror or exc}") from exc

    kept: list[str] = []
    _remove_files(manifest, kept)
    _remove_dirs(manifest.get("dirs", []))
    with conn:
        conn.execute("DELETE FROM filings WHERE item_id = ?", (item_id,))
        conn.execute("UPDATE uploads SET state = 'queued', updated_at = ? WHERE item_id = ?",
                     (now_iso(), item_id))
        show_id = row["show_id"]
        if show_id is not None:
            remaining = conn.execute("SELECT COUNT(*) FROM filings WHERE show_id = ?",
                                     (show_id,)).fetchone()[0]
            if remaining == 0:
                show = conn.execute("SELECT * FROM shows WHERE id = ?", (show_id,)).fetchone()
                if show["created_by_app"]:
                    show_manifest = json.loads(show["manifest"])
                    _remove_files(show_manifest, kept)
                    folder = cfg.shows_dir / show["folder"]
                    if folder.is_dir():
                        for child in folder.iterdir():
                            if child.is_dir() and child.name.startswith("Season "):
                                _remove_dirs([str(child)])
                    _remove_dirs([str(folder)])
                conn.execute("DELETE FROM shows WHERE id = ?", (show_id,))
        log_event(conn, item_id, "undo", {"dest": row["dest_path"], "kept": kept})
    return kept
