"""The upload queue: stream a file into staging, validate it, and keep its row."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from .bundles import AlbumInfo, ZipRejected, build_albums, quality_label
from .config import Config
from .covers import book_cover
from .problems import Problem, check_file
from .db import log_event, now_iso
from .suggest import Suggestion, suggest
from .validate import InvalidMedia, Probe, validate_file

CHUNK = 1 << 20
MAX_NAME_BYTES = 150
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}


class UploadRejected(Exception):
    """An upload that was refused. `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass
class QueueItem:
    item_id: str
    path: Path
    uploader: str
    original_name: str
    kind: str
    size: int
    sha256: str
    duration: int | None
    thumb: Path | None
    tags: dict[str, str]
    suggestion: Suggestion
    state: str
    reason: str
    created_at: str
    has_cover: bool = False
    album: AlbumInfo | None = None
    quality: str = ""
    problems: list[Problem] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    @property
    def ext(self) -> str:
        return self.path.suffix.lower()

    @property
    def title(self) -> str:
        return self.suggestion.title or Path(self.original_name).stem

    @property
    def year(self) -> int | None:
        return self.suggestion.year

    @property
    def plot(self) -> str:
        return self.suggestion.plot


def safe_filename(raw: str) -> str:
    """One safe path component that keeps the extension, or raise."""
    text = unicodedata.normalize("NFKC", raw or "")
    text = re.split(r"[\\/]", text)[-1]
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = re.sub(r"\s+", " ", text).strip(" .")
    suffix = Path(text).suffix
    stem = text[: len(text) - len(suffix)].strip(" .")
    if not stem or not suffix or stem.strip(".") == "":
        raise UploadRejected("That filename is not usable. Rename the file and try again.")
    budget = MAX_NAME_BYTES - len(suffix.encode())
    stem = stem.encode()[:budget].decode("utf-8", "ignore").strip(" .")
    if not stem:
        raise UploadRejected("That filename is not usable. Rename the file and try again.")
    return stem + suffix


def _stream_to(cfg: Config, dest: Path, stream: BinaryIO, content_length: int | None) -> tuple[int, str]:
    digest, total = hashlib.sha256(), 0
    with open(dest, "wb") as out:
        while True:
            chunk = stream.read(CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > cfg.max_upload_bytes:
                raise UploadRejected(f"The file is larger than the {cfg.max_upload_bytes} byte limit.", 413)
            if shutil.disk_usage(cfg.staging_dir).free - (content_length or total) < cfg.min_free_bytes:
                raise UploadRejected("The server is low on disk space. Try again later.", 507)
            digest.update(chunk)
            out.write(chunk)
    return total, digest.hexdigest()


def _make_thumb(path: Path, probe: Probe, directory: Path) -> Path | None:
    if probe.kind == "book":
        return book_cover(path, directory)
    if probe.kind == "video":
        seek = ["-ss", f"{max(0.0, (probe.duration or 0) * 0.1):.2f}"]
    elif probe.kind == "audio" and probe.has_cover:
        seek = []
    else:
        return None
    thumb = directory / "thumb.jpg"
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", *seek, "-i", str(path),
                        "-frames:v", "1", "-vf", "scale=480:-2", str(thumb)],
                       capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return thumb if thumb.is_file() and thumb.stat().st_size else None


def ingest(cfg: Config, conn, uploader: str, filename: str, stream: BinaryIO,
           content_length: int | None, allow_zip: bool = False) -> QueueItem:
    """Stream, validate and queue one upload. Raises UploadRejected and leaves nothing behind."""
    return ingest_many(cfg, conn, uploader, filename, stream, content_length, allow_zip)[0]


def ingest_many(cfg: Config, conn, uploader: str, filename: str, stream: BinaryIO,
                content_length: int | None, allow_zip: bool = False) -> list[QueueItem]:
    """Like ingest, but an artist zip yields one queue item for each album in it."""
    if content_length is not None and content_length > cfg.max_upload_bytes:
        raise UploadRejected(f"The file is larger than the {cfg.max_upload_bytes} byte limit.", 413)
    try:
        name = safe_filename(filename)
        is_zip = Path(name).suffix.lower() == ".zip"
        if is_zip and not allow_zip:
            raise UploadRejected("Zip uploads are limited to trusted accounts.", 403)
    except UploadRejected as exc:
        _log_rejected(conn, uploader, filename, str(exc))
        raise
    item_id = uuid.uuid4().hex
    directory = cfg.staging_dir / item_id
    directory.mkdir(parents=True)
    made: list[Path] = [directory]
    rows = []  # (item_id, original name, path, kind, size, duration, probe)
    try:
        size, sha256 = _stream_to(cfg, directory / ".partial", stream, content_length)
        final = directory / name
        (directory / ".partial").rename(final)
        if is_zip:
            built, album_dir = build_albums(cfg, final, directory)
            for n, one in enumerate(built):
                gid = item_id if len(built) == 1 else uuid.uuid4().hex
                gdir = cfg.staging_dir / f"{gid}.new"
                made.append(gdir)
                for rel in one.files:
                    (gdir / "album" / rel).parent.mkdir(parents=True, exist_ok=True)
                    (album_dir / rel).rename(gdir / "album" / rel)
                thumb_rel = None
                if one.thumb:
                    if one.thumb.is_relative_to(album_dir):
                        thumb_rel = "album/" + one.thumb.relative_to(album_dir).as_posix()
                    else:
                        one.thumb.rename(gdir / "thumb.jpg")
                        thumb_rel = "thumb.jpg"
                label = name if len(built) == 1 else f"{name} \u203a {one.info.album or 'album'}"
                probe = {"container": "zip", "tags": {}, "has_cover": one.thumb is not None,
                         "album": one.info.to_json(), "thumb": thumb_rel, "problems": one.info.problems}
                rows.append((gid, gdir, label, "album", one.total, one.duration, probe))
        else:
            media = validate_file(final)
            thumb = _make_thumb(final, media, directory)
            probe = {"container": media.container, "tags": media.tags, "has_cover": media.has_cover,
                     "thumb": thumb.name if thumb else None, "codec": media.codec, "bit_rate": media.bit_rate,
                     "problems": [p.to_json() for p in _safe_problems(name, media, thumb is not None)]}
            rows.append((item_id, directory, name, media.kind, size, media.duration, probe))
        if is_zip:
            # Everything is read and checked; now put each album where the queue expects it.
            shutil.rmtree(directory, ignore_errors=True)
            for r in rows:
                r[1].rename(cfg.staging_dir / r[0])
            rows = [(r[0], cfg.staging_dir / r[0], *r[2:]) for r in rows]
            made = [r[1] for r in rows]
    except (InvalidMedia, ZipRejected) as exc:
        for d in made:
            shutil.rmtree(d, ignore_errors=True)
        _log_rejected(conn, uploader, filename, str(exc))
        raise UploadRejected(str(exc), getattr(exc, "status", 422)) from exc
    except BaseException as exc:
        for d in made:
            shutil.rmtree(d, ignore_errors=True)
        if isinstance(exc, UploadRejected):
            _log_rejected(conn, uploader, filename, str(exc))
        raise
    stamp = now_iso()
    with conn:
        for gid, gdir, label, kind, total, duration, probe in rows:
            path = gdir / "album" if kind == "album" else gdir / name
            conn.execute(
                "INSERT INTO uploads (item_id, uploader, original_name, path, kind, size, sha256, duration, probe,"
                " state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                (gid, uploader, label, str(path), kind, total, sha256, duration, json.dumps(probe), stamp, stamp))
            log_event(conn, gid, "upload", {"user": uploader, "name": name, "size": total, "kind": kind})
    return [get_item(conn, r[0]) for r in rows]


def _safe_problems(name: str, media: Probe, has_thumb: bool) -> list[Problem]:
    """The problems report is advice; a bug in it must never cost someone their upload."""
    try:
        return check_file(name, media, has_thumb)
    except Exception:
        return []


def _log_rejected(conn, uploader: str, filename: str, reason: str) -> None:
    with conn:
        log_event(conn, None, "upload-rejected", {"user": uploader, "name": filename[:200], "reason": reason})


def _build(row) -> QueueItem:
    probe = json.loads(row["probe"])
    path = Path(row["path"])
    album = AlbumInfo.from_json(probe["album"]) if probe.get("album") else None
    p = Probe(kind=row["kind"], container=probe.get("container", ""), duration=row["duration"],
              tags=probe.get("tags", {}), has_cover=probe.get("has_cover", False))
    thumb = path.parent / probe["thumb"] if probe.get("thumb") else None
    if album:
        suggestion = Suggestion(type="music", title=album.album, artist=album.album_artist,
                                album=album.album, year=album.year)
    else:
        suggestion = suggest(path.name, p)
    return QueueItem(
        item_id=row["item_id"], path=path, uploader=row["uploader"], original_name=row["original_name"],
        kind=row["kind"], size=row["size"], sha256=row["sha256"],
        duration=round(row["duration"]) if row["duration"] else None,
        thumb=thumb if thumb and thumb.exists() else None, tags=p.tags,
        suggestion=suggestion, state=row["state"], reason=row["reason"],
        created_at=row["created_at"], has_cover=p.has_cover, album=album,
        problems=[Problem.from_json(d) for d in probe.get("problems", [])],
        quality=quality_label(path.suffix.lower(), probe.get("codec", ""), probe.get("bit_rate"))
        if row["kind"] == "audio" else "")


def get_item(conn, item_id: str) -> QueueItem | None:
    row = conn.execute("SELECT * FROM uploads WHERE item_id = ?", (item_id,)).fetchone()
    return _build(row) if row else None


def list_items(conn, state: str, uploader: str | None = None) -> list[QueueItem]:
    sql, args = "SELECT * FROM uploads WHERE state = ?", [state]
    if uploader is not None:
        sql += " AND uploader = ?"
        args.append(uploader)
    return [_build(r) for r in conn.execute(sql + " ORDER BY created_at, item_id", args)]


def list_for_user(conn, uploader: str) -> list[QueueItem]:
    rows = conn.execute("SELECT * FROM uploads WHERE uploader = ? ORDER BY created_at DESC, item_id", (uploader,))
    return [_build(r) for r in rows]


def reject(cfg: Config, conn, item_id: str, reason: str) -> None:
    row = conn.execute("SELECT path FROM uploads WHERE item_id = ? AND state = 'queued'", (item_id,)).fetchone()
    if row is None:
        raise UploadRejected("That upload is not waiting in the queue.", 404)
    shutil.rmtree(Path(row["path"]).parent, ignore_errors=True)
    with conn:
        conn.execute("UPDATE uploads SET state = 'rejected', reason = ?, updated_at = ? WHERE item_id = ?",
                     (reason, now_iso(), item_id))
        log_event(conn, item_id, "reject", {"reason": reason})
