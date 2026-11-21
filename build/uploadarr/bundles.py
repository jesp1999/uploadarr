"""Zipped album uploads: safe extraction, then reading the album out of tags, folders and filenames."""
from __future__ import annotations

import re
import shutil
import stat
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ARCHIVE_EXTS = (".zip", ".7z", ".rar", ".gz", ".tgz", ".tar", ".bz2", ".xz")
JUNK_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}
JUNK_EXTS = {".itl", ".xml"}  # iTunes library files
CHUNK = 1 << 20
BIG_ENTRY = 50 * 2**20
MAX_RATIO = 200
MAX_NAME_BYTES = 150
MAX_SKIPPED_LISTED = 50


class ZipRejected(Exception):
    """A zip that was refused. The message is shown to the uploader."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass
class ExtractResult:
    files: list[str] = field(default_factory=list)  # relative posix paths of extracted audio and images
    skipped: list[str] = field(default_factory=list)  # base names of other files that were not extracted


def _clean_part(part: str, is_file: bool) -> str:
    text = "".join(ch for ch in unicodedata.normalize("NFC", part) if unicodedata.category(ch)[0] != "C")
    text = text.strip().rstrip(". ")
    if not text:
        raise ZipRejected("The zip contains an unsafe or empty file name.")
    if len(text.encode()) > MAX_NAME_BYTES:
        suffix = Path(text).suffix if is_file else ""
        stem = text[: len(text) - len(suffix)]
        text = stem.encode()[: MAX_NAME_BYTES - len(suffix.encode())].decode("utf-8", "ignore").rstrip(". ") + suffix
    return text


def _entry_parts(name: str) -> list[str]:
    """Safe relative path components for an entry name, or raise."""
    name = name.replace("\\", "/")
    if "\x00" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ZipRejected(f"The zip contains an unsafe path: {name[:80]!r}")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ZipRejected(f"The zip contains an unsafe path: {name[:80]!r}")
    return [_clean_part(p, is_file=i == len(parts) - 1) for i, p in enumerate(parts)]


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return info.create_system == 3 and stat.S_ISLNK(info.external_attr >> 16)


def extract_zip(cfg: Config, zip_path: Path, album_dir: Path) -> ExtractResult:
    """Extract only audio and image files into album_dir, or raise ZipRejected leaving nothing behind."""
    try:
        return _extract(cfg, zip_path, album_dir)
    except BaseException:
        shutil.rmtree(album_dir, ignore_errors=True)
        raise


def _extract(cfg: Config, zip_path: Path, album_dir: Path) -> ExtractResult:
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError, NotImplementedError) as exc:
        raise ZipRejected("This is not a valid zip file.") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > cfg.max_zip_entries:
            raise ZipRejected(f"The zip holds more than {cfg.max_zip_entries} files.")
        result = ExtractResult()
        selected: list[tuple[zipfile.ZipInfo, list[str]]] = []
        seen: set[str] = set()
        for info in infos:
            if info.flag_bits & 0x1:
                raise ZipRejected("The zip is password-protected; it cannot be checked.")
            if _is_symlink(info):
                raise ZipRejected("The zip contains a symbolic link, which is not accepted.")
            if info.is_dir():
                continue
            parts = _entry_parts(info.filename)
            if not parts or "__MACOSX" in parts:
                continue
            base, ext = parts[-1], Path(parts[-1]).suffix.lower()
            if ext == ".m4p":
                raise ZipRejected("DRM-protected iTunes files (.m4p) cannot be accepted. Use the unprotected version.")
            if ext in ARCHIVE_EXTS or base.lower().endswith(".tar.gz"):
                raise ZipRejected(f"The zip contains another archive ({base}). Unpack it and zip the album folder.")
            if base.lower() in JUNK_NAMES or base.startswith("._") or ext in JUNK_EXTS:
                continue
            if ext not in AUDIO_EXTS and ext not in IMAGE_EXTS:
                if len(result.skipped) < MAX_SKIPPED_LISTED:
                    result.skipped.append(base)
                continue
            key = "/".join(parts).casefold()
            if key in seen:
                raise ZipRejected(f"The zip has two files with the same name: {'/'.join(parts)}")
            seen.add(key)
            if info.file_size > BIG_ENTRY and info.compress_size and info.file_size / info.compress_size > MAX_RATIO:
                raise ZipRejected(f"{base} compresses suspiciously well; it may be a zip bomb.")
            selected.append((info, parts))

        declared = sum(info.file_size for info, _ in selected)
        if declared > cfg.max_zip_unpacked_bytes:
            raise ZipRejected(f"The zip would unpack to more than {cfg.max_zip_unpacked_bytes} bytes.")
        album_dir.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(album_dir.parent).free - declared < cfg.min_free_bytes:
            raise ZipRejected("The server is low on disk space. Try again later.", 507)

        album_dir.mkdir(parents=True, exist_ok=True)
        root = album_dir.resolve()
        total = 0
        for info, parts in selected:
            dest = album_dir.joinpath(*parts)
            if root not in dest.resolve().parents:
                raise ZipRejected("The zip contains an unsafe path.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            try:
                with archive.open(info) as src, open(dest, "xb") as out:
                    while chunk := src.read(CHUNK):
                        written += len(chunk)
                        total += len(chunk)
                        if written > info.file_size or total > cfg.max_zip_unpacked_bytes:
                            raise ZipRejected(f"{parts[-1]} is larger than the zip declared; it may be a zip bomb.")
                        out.write(chunk)
            except (zipfile.BadZipFile, OSError, NotImplementedError, RuntimeError, EOFError) as exc:
                raise ZipRejected(f"{parts[-1]} could not be read from the zip: {exc}") from exc
            result.files.append("/".join(parts))
    return result


# --- reading the album ---------------------------------------------------------------------------

DISC_FOLDER = re.compile(r"^(disc|disk|cd|vinyl|lp|digital media|medium)\s*0*(\d+)$", re.I)
MEDIUM_NAMES = {"disc": "CD", "disk": "CD", "cd": "CD", "medium": "CD", "vinyl": "Vinyl", "lp": "Vinyl",
                "digital media": "Digital Media"}
ALBUM_YEAR = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")
YEAR_IN_TAG = re.compile(r"(\d{4})")
QUALITY_TAIL = re.compile(
    r"\s+(?:FLAC|ALAC|WAV|Opus|OGG|WMA|MP3(?:-[A-Za-z0-9]+)*|AAC(?:-[A-Za-z0-9]+)*)(?:\s+(?:Proper|Repack))*$", re.I)
LIDARR_NAME = re.compile(r"^(.+?) - (.+?) - (\d{1,3}) - (.+)$")
ITUNES_NAME = re.compile(r"^(\d{1,2})-(\d{1,3})[\s._-]+(.+)$")
DASHED_NAME = re.compile(r"^(\d{1,3})\s*[-._)]\s*(.+)$")
SPACED_NAME = re.compile(r"^(\d{1,3})\s+(.+)$")
COVER_STEMS = ("cover", "folder", "front", "album")
ALBUMART_LARGE = re.compile(r"^albumart_.*_large$", re.I)
UNKNOWN = {"unknown artist", "unknown album"}
MAX_FAILURES_LISTED = 5
ART_CHECK_TIMEOUT = 60


@dataclass
class Track:
    rel: str
    ext: str
    size: int
    duration: float | None
    disc: int | None
    track: int | None
    title: str
    artist: str
    quality: str = ""


@dataclass
class AlbumInfo:
    album_artist: str
    album: str
    year: int | None
    tracks: list[Track]
    art: str | None = None
    embedded_art: bool = False
    skipped: list[str] = field(default_factory=list)
    medium: str = "CD"
    problems: list[dict] = field(default_factory=list)  # set by build_album; see problems.py

    def to_json(self) -> dict:
        from dataclasses import asdict
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> "AlbumInfo":
        data = dict(data)
        data["tracks"] = [Track(**t) for t in data.get("tracks", [])]
        return cls(**data)


def parse_track_name(stem: str) -> tuple[int | None, int | None, str]:
    """(disc, track, title) from a filename without extension; each part None when it is not there."""
    stem = unicodedata.normalize("NFKC", stem).strip()
    if m := LIDARR_NAME.match(stem):
        title = QUALITY_TAIL.sub("", m[4]).strip()
        return None, int(m[3]), title or m[4]
    if m := ITUNES_NAME.match(stem):
        return int(m[1]), int(m[2]), m[3].strip()
    if m := DASHED_NAME.match(stem):
        return None, int(m[1]), m[2].strip()
    if m := SPACED_NAME.match(stem):
        return None, int(m[1]), m[2].strip()
    return None, None, stem


def lidarr_artist(stem: str) -> str:
    m = LIDARR_NAME.match(unicodedata.normalize("NFKC", stem).strip())
    return m[1].strip() if m else ""


def quality_label(ext: str, codec: str, bit_rate: int | None) -> str:
    """Lidarr-style quality for the filename: FLAC, MP3-320, MP3-VBR, AAC-256, and so on."""
    codec = (codec or "").lower()
    kbps = round(bit_rate / 1000) if bit_rate else None
    if codec == "flac":
        return "FLAC"
    if codec == "alac":
        return "ALAC"
    if codec.startswith("pcm") or ext == ".wav":
        return "WAV"
    if codec == "opus":
        return "Opus"
    if codec == "vorbis":
        return "OGG"
    if codec.startswith("wma"):
        return "WMA"
    if codec == "mp3" or ext == ".mp3":
        if kbps:
            for standard in (320, 256, 224, 192, 160, 128, 112, 96, 64):
                if abs(kbps - standard) <= standard * 0.03:
                    return f"MP3-{standard}"
        return "MP3-VBR"
    if codec == "aac" or ext in (".m4a", ".aac"):
        return f"AAC-{kbps}" if kbps else "AAC"
    return codec.upper() or ext.lstrip(".").upper()


def _tag(tags: dict[str, str], *names: str) -> str:
    for name in names:
        value = (tags.get(name) or "").strip()
        if value:
            return value
    return ""


def _number(value: str) -> int | None:
    m = re.match(r"\s*(\d+)", value or "")
    return int(m[1]) if m and int(m[1]) >= 1 else None


def _common(values: list[str]) -> str:
    counts: dict[str, list] = {}
    for value in values:
        entry = counts.setdefault(value.casefold(), [0, value])
        entry[0] += 1
    return max(counts.values(), key=lambda e: e[0])[1] if counts else ""


def read_album(probes: dict[str, "Probe"], sizes: dict[str, int], images: list[str],
               skipped: list[str]) -> AlbumInfo:
    """Work out the album and its tracks from tags first, then folders, then filenames."""
    from .validate import Probe  # noqa: F401  (type only)
    rows = []
    for rel, probe in probes.items():
        parts = rel.split("/")
        dirs, medium, folder_disc = parts[:-1], "", None
        if dirs and (m := DISC_FOLDER.match(dirs[-1])):
            medium, folder_disc, dirs = MEDIUM_NAMES[m[1].casefold()], int(m[2]), dirs[:-1]
        stem = Path(parts[-1]).stem
        name_disc, name_track, name_title = parse_track_name(stem)
        tags = probe.tags
        rows.append({
            "rel": rel, "dirs": dirs, "medium": medium, "stem": stem, "probe": probe,
            "disc": _number(_tag(tags, "disc", "discnumber", "part_of_set")) or folder_disc or name_disc,
            "track": _number(_tag(tags, "track", "tracknumber")) or name_track,
            "title": _tag(tags, "title") or name_title,
            "artist": _tag(tags, "artist"),
            "tag_album": _tag(tags, "album"),
            "tag_album_artist": _tag(tags, "album_artist", "albumartist"),
            "date": _tag(tags, "date", "year", "originaldate"),
        })

    tag_albums = {r["tag_album"].casefold() for r in rows if r["tag_album"]}
    folder_albums = {tuple(r["dirs"]) for r in rows}
    if len(tag_albums) > 1 or (not tag_albums and len(folder_albums) > 1):
        names = sorted({r["tag_album"] for r in rows if r["tag_album"]} or {"/".join(d) for d in folder_albums})
        raise ZipRejected("The zip holds more than one album (" + ", ".join(names[:4]) + "). Upload one album per zip.")

    first_dirs = rows[0]["dirs"]
    album_folder = first_dirs[-1] if first_dirs else ""
    artist_folder = first_dirs[-2] if len(first_dirs) > 1 else ""
    folder_year = None
    if m := ALBUM_YEAR.match(album_folder):
        album_folder, folder_year = m[1].strip(), int(m[2])
    album = _common([r["tag_album"] for r in rows if r["tag_album"]]) or album_folder
    if album.casefold() in UNKNOWN:
        album = ""

    album_artist = _common([r["tag_album_artist"] for r in rows if r["tag_album_artist"]])
    if not album_artist and artist_folder:
        album_artist = "Various Artists" if artist_folder.casefold() == "compilations" else artist_folder
    if not album_artist:
        artists = {r["artist"].casefold(): r["artist"] for r in rows if r["artist"]}
        if len(artists) == 1:
            album_artist = next(iter(artists.values()))
        elif len(artists) > 1:
            album_artist = "Various Artists"
    if not album_artist:
        album_artist = _common([lidarr_artist(r["stem"]) for r in rows if lidarr_artist(r["stem"])])
    if album_artist.casefold() in UNKNOWN:
        album_artist = ""

    years = [int(m[1]) for r in rows if (m := YEAR_IN_TAG.search(r["date"]))]
    year = int(_common([str(y) for y in years])) if years else folder_year

    tracks = [Track(
        rel=r["rel"], ext=Path(r["rel"]).suffix.lower(), size=sizes.get(r["rel"], 0), duration=r["probe"].duration,
        disc=r["disc"], track=r["track"], title=r["title"], artist=r["artist"],
        quality=quality_label(Path(r["rel"]).suffix.lower(), r["probe"].codec, r["probe"].bit_rate)) for r in rows]
    tracks.sort(key=lambda t: (t.disc or 1, t.track or 9999, t.rel.casefold()))
    medium = next((r["medium"] for r in rows if r["medium"]), "CD")
    return AlbumInfo(album_artist=album_artist, album=album, year=year, tracks=tracks, art=_pick_art(images),
                     embedded_art=False, skipped=skipped, medium=medium)


def _pick_art(images: list[str]) -> str | None:
    def rank(rel: str) -> tuple | None:
        stem = Path(rel).stem.casefold()
        if stem in COVER_STEMS:
            return (0, COVER_STEMS.index(stem), rel.count("/"), rel.casefold())
        if ALBUMART_LARGE.match(stem):
            return (1, 0, rel.count("/"), rel.casefold())
        return None
    ranked = sorted((r, rel) for rel in images if (r := rank(rel)) is not None)
    return ranked[0][1] if ranked else None


def _check_image(path: Path) -> None:
    import subprocess
    try:
        done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
                              capture_output=True, text=True, timeout=ART_CHECK_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ZipRejected(f"The cover image {path.name} could not be checked: {exc}") from exc
    if done.returncode != 0 or done.stderr.strip():
        raise ZipRejected(f"The cover image {path.name} is damaged or not a real image.")


def _extract_embedded_art(track: Path, dest: Path) -> Path | None:
    import subprocess
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(track), "-map", "0:v:0",
                        "-frames:v", "1", "-vf", "scale=600:-2", str(dest)], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return dest if dest.is_file() and dest.stat().st_size else None


@dataclass
class BuiltAlbum:
    info: AlbumInfo
    thumb: Path | None  # inside the extracted tree, or a loose file in the staging directory
    total: int
    duration: float
    files: list[str]  # audio and image paths (relative to the extracted tree) that belong to this album


def _album_key(rel: str) -> tuple[str, ...]:
    dirs = rel.split("/")[:-1]
    if dirs and DISC_FOLDER.match(dirs[-1]):
        dirs = dirs[:-1]
    return tuple(dirs)


def build_albums(cfg: Config, zip_path: Path, staging_dir: Path) -> tuple[list[BuiltAlbum], Path]:
    """Extract and validate a zip holding one album, or an artist folder of albums.

    Returns the albums (one per album folder) and the directory the zip was extracted into.
    """
    from .validate import InvalidMedia, validate_file
    album_dir = staging_dir / "album"
    result = extract_zip(cfg, zip_path, album_dir)
    try:
        audio = [f for f in result.files if Path(f).suffix.lower() in AUDIO_EXTS]
        images = [f for f in result.files if Path(f).suffix.lower() in IMAGE_EXTS]
        if not audio:
            raise ZipRejected("The zip contains no audio files.")
        probes, failures = {}, []
        for rel in audio:
            try:
                probe = validate_file(album_dir / rel)
                if probe.kind != "audio":
                    raise InvalidMedia("this is not an audio file")
                probes[rel] = probe
            except InvalidMedia as exc:
                failures.append(f"{rel}: {exc}")
        if failures:
            more = f" (and {len(failures) - MAX_FAILURES_LISTED} more)" if len(failures) > MAX_FAILURES_LISTED else ""
            raise ZipRejected(f"{len(failures)} file(s) in the zip failed the checks: "
                              + "; ".join(failures[:MAX_FAILURES_LISTED]) + more)
        keys = sorted({_album_key(rel) for rel in audio})
        groups = [(audio, images)] if len(keys) == 1 else [
            ([r for r in audio if _album_key(r) == key],
             [i for i in images if tuple(i.split("/")[:-1][:len(key)]) == key]) for key in keys]
        from .problems import check_album
        built = []
        for n, (g_audio, g_images) in enumerate(groups):
            sizes = {rel: (album_dir / rel).stat().st_size for rel in g_audio}
            info = read_album({r: probes[r] for r in g_audio}, sizes, g_images, result.skipped if n == 0 else [])
            thumb = None
            if info.art:
                thumb = album_dir / info.art
                _check_image(thumb)
            else:
                first = next((rel for rel in g_audio if probes[rel].has_cover), None)
                if first:
                    thumb = _extract_embedded_art(album_dir / first, staging_dir / f"thumb-{n}.jpg")
                    info.embedded_art = thumb is not None
            info.problems = [p.to_json() for p in check_album(info, {r: probes[r] for r in g_audio}, thumb is not None)]
            total = sum(sizes.values()) + sum((album_dir / i).stat().st_size for i in g_images)
            built.append(BuiltAlbum(info, thumb, total, sum(probes[r].duration or 0 for r in g_audio),
                                    g_audio + g_images))
        return built, album_dir
    except BaseException:
        shutil.rmtree(album_dir, ignore_errors=True)
        raise


def build_album(cfg: Config, zip_path: Path, staging_dir: Path) -> tuple[AlbumInfo, Path | None, int, float]:
    """Extract, validate and read a zip that must hold exactly one album."""
    built, album_dir = build_albums(cfg, zip_path, staging_dir)
    if len(built) > 1:
        shutil.rmtree(album_dir, ignore_errors=True)
        raise ZipRejected("The zip holds more than one album.")
    one = built[0]
    zip_path.unlink(missing_ok=True)
    return one.info, one.thumb, one.total, one.duration
