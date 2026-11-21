"""Check that an uploaded file is a real, readable media file or book before it is queued."""
from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

ALLOWED: dict[str, str] = {
    **{ext: "video" for ext in (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")},
    **{ext: "audio" for ext in (".mp3", ".flac", ".m4a", ".m4b", ".ogg", ".opus", ".wav", ".aac", ".wma")},
    **{ext: "book" for ext in (".epub", ".pdf", ".cbz", ".mobi", ".azw3")},
}
# ffprobe format_name values that agree with each extension.
CONTAINERS: dict[str, set[str]] = {
    ".mp4": {"mov", "mp4"}, ".m4v": {"mov", "mp4"}, ".mov": {"mov", "mp4"}, ".m4a": {"mov", "mp4"},
    ".m4b": {"mov", "mp4"}, ".mkv": {"matroska", "webm"}, ".webm": {"matroska", "webm"},
    ".avi": {"avi"}, ".mp3": {"mp3"}, ".flac": {"flac"}, ".ogg": {"ogg"}, ".opus": {"ogg"},
    ".wav": {"wav"}, ".aac": {"aac"}, ".wma": {"asf"},
}
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
FFPROBE_TIMEOUT = 30
DECODE_TIMEOUT = 120


class InvalidMedia(Exception):
    """The message is shown to the uploader as is."""


@dataclass
class Probe:
    kind: str  # video | audio | book
    container: str = ""
    duration: float | None = None
    tags: dict[str, str] = field(default_factory=dict)
    has_cover: bool = False
    codec: str = ""
    bit_rate: int | None = None  # audio stream bits per second
    width: int | None = None  # first real video stream
    height: int | None = None
    has_audio: bool = False
    chapters: int = 0


def _allowed_list() -> str:
    return ", ".join(sorted(ALLOWED))


def validate_file(path: Path) -> Probe:
    ext = path.suffix.lower()
    if ext == ".m4p":
        raise InvalidMedia("DRM-protected iTunes files (.m4p) cannot be accepted. Use the unprotected version.")
    group = ALLOWED.get(ext)
    if group is None:
        raise InvalidMedia(f"Files of type {ext or '(none)'} are not accepted. Allowed: {_allowed_list()}")
    if path.stat().st_size == 0:
        raise InvalidMedia("The file is empty.")
    if group == "book":
        return _validate_book(path, ext)
    return _validate_av(path, ext)


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise InvalidMedia("Checking the file took too long; it may be damaged.") from exc
    except OSError as exc:
        raise InvalidMedia(f"The server could not run its media checker: {exc}") from exc


def _validate_av(path: Path, ext: str) -> Probe:
    bad = InvalidMedia("This is not a valid media file (it could not be read as audio or video).")
    done = _run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", str(path)],
                FFPROBE_TIMEOUT)
    if done.returncode != 0:
        raise bad
    try:
        info = json.loads(done.stdout)
    except ValueError:
        raise bad from None
    fmt = info.get("format") or {}
    names = set((fmt.get("format_name") or "").split(","))
    if not names - {""}:
        raise bad
    if not names & CONTAINERS[ext]:
        raise InvalidMedia(
            f"The file's contents ({fmt.get('format_name')}) do not match its {ext} extension.")
    streams = info.get("streams") or []
    cover = [s for s in streams if (s.get("disposition") or {}).get("attached_pic")]
    real = [s for s in streams if s not in cover]
    video = [s for s in real if s.get("codec_type") == "video"]
    audio = [s for s in real if s.get("codec_type") == "audio"]
    if not video and not audio:
        raise InvalidMedia("The file has no audio or video stream.")
    try:
        duration = float(fmt.get("duration"))
    except (TypeError, ValueError):
        duration = None
    if not duration or duration <= 0:
        raise InvalidMedia("The file has no readable duration; it may be incomplete.")
    for label, args in (("start", ["-t", "5"]), ("end", ["-sseof", "-5"])):
        decoded = _run(["ffmpeg", "-v", "error", "-xerror", *args, "-i", str(path), "-f", "null", "-"],
                       DECODE_TIMEOUT)
        if decoded.returncode != 0 or decoded.stderr.strip():
            detail = (decoded.stderr.strip().splitlines() or ["decode failed"])[-1]
            raise InvalidMedia(f"The {label} of the file cannot be decoded; it may be damaged ({detail}).")
    tags: dict[str, str] = {}
    for source in ((audio[0].get("tags") or {}) if audio else {}, fmt.get("tags") or {}):
        tags.update({str(k).lower(): str(v) for k, v in source.items()})  # Opus and Ogg keep tags on the stream
    first = (audio or video)[0]
    try:
        bit_rate = int(first.get("bit_rate") or fmt.get("bit_rate"))
    except (TypeError, ValueError):
        bit_rate = None
    return Probe(kind="video" if video else "audio", container=fmt.get("format_name", ""),
                 duration=duration, tags=tags, has_cover=bool(cover),
                 codec=(audio[0].get("codec_name") if audio else "") or "", bit_rate=bit_rate,
                 width=video[0].get("width") if video else None, height=video[0].get("height") if video else None,
                 has_audio=bool(audio), chapters=len(info.get("chapters") or []))


def _validate_book(path: Path, ext: str) -> Probe:
    if ext == ".epub":
        return _epub(path)
    if ext == ".cbz":
        return _cbz(path)
    if ext == ".pdf":
        return _pdf(path)
    return _mobi(path, ext)


def _zip(path: Path) -> zipfile.ZipFile:
    try:
        archive = zipfile.ZipFile(path)
        bad = archive.testzip()
    except (zipfile.BadZipFile, OSError) as exc:
        raise InvalidMedia(f"This is not a valid {path.suffix.lower()[1:].upper()} (not a readable zip).") from exc
    if bad:
        raise InvalidMedia(f"The archive is damaged (bad entry {bad}).")
    return archive


def _epub(path: Path) -> Probe:
    with _zip(path) as archive:
        names = set(archive.namelist())
        if "mimetype" not in names or archive.read("mimetype").strip() != b"application/epub+zip":
            raise InvalidMedia("This is not a valid EPUB (missing or wrong mimetype entry).")
        if "META-INF/container.xml" not in names:
            raise InvalidMedia("This is not a valid EPUB (no META-INF/container.xml).")
        tags = _opf_tags(archive)
    return Probe(kind="book", container="epub", tags=tags)


def _opf_tags(archive: zipfile.ZipFile) -> dict[str, str]:
    try:
        container = ET.fromstring(archive.read("META-INF/container.xml"))
        rootfile = next((el.get("full-path") for el in container.iter() if el.tag.endswith("rootfile")), None)
        if not rootfile:
            return {}
        opf = ET.fromstring(archive.read(rootfile))
    except (KeyError, ET.ParseError, ValueError):
        return {}
    wanted = {"title": "title", "creator": "author", "date": "date", "description": "description"}
    tags: dict[str, str] = {}
    for el in opf.iter():
        name = el.tag.rsplit("}", 1)[-1]
        if name in wanted and el.text and wanted[name] not in tags:
            tags[wanted[name]] = el.text.strip()
    return tags


def _cbz(path: Path) -> Probe:
    with _zip(path) as archive:
        if not any(n.lower().endswith(IMAGE_EXTS) for n in archive.namelist()):
            raise InvalidMedia("This comic archive contains no images.")
    return Probe(kind="book", container="cbz")


def _pdf(path: Path) -> Probe:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        reader = PdfReader(str(path), strict=True)
        pages = len(reader.pages)
        meta = reader.metadata
    except (PyPdfError, OSError, ValueError, KeyError, AttributeError) as exc:
        raise InvalidMedia("This is not a valid PDF (it could not be read).") from exc
    if pages < 1:
        raise InvalidMedia("This PDF has no pages.")
    tags = {}
    if meta:
        if meta.title:
            tags["title"] = str(meta.title)
        if meta.author:
            tags["author"] = str(meta.author)
    return Probe(kind="book", container="pdf", tags=tags)


def _mobi(path: Path, ext: str) -> Probe:
    with open(path, "rb") as handle:
        head = handle.read(68)
    if head[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
        raise InvalidMedia(f"This is not a valid {ext[1:].upper()} file (bad header).")
    return Probe(kind="book", container=ext[1:])
