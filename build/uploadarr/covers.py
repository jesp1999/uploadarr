"""Best-effort cover images for books: EPUB, CBZ and PDF. A missing or unreadable cover is never an error."""
from __future__ import annotations

import posixpath
import re
import shutil
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MAX_COVER_BYTES = 20 * 2**20
TIMEOUT = 60


def book_cover(path: Path, directory: Path) -> Path | None:
    """Write directory/thumb.jpg from the book's cover and return it, or None when there is none."""
    ext = path.suffix.lower()
    try:
        if ext == ".epub":
            data = _epub_cover(path)
        elif ext == ".cbz":
            data = _cbz_cover(path)
        elif ext == ".pdf":
            return _pdf_cover(path, directory)
        else:
            return None
    except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, RuntimeError):
        return None
    return _to_thumb(data, directory) if data else None


def _to_thumb(data: bytes, directory: Path) -> Path | None:
    """Re-encode to a small JPEG with ffmpeg, which also proves the bytes are a real image."""
    source = directory / ".cover-source"
    thumb = directory / "thumb.jpg"
    try:
        source.write_bytes(data)
        done = subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(source), "-frames:v", "1",
                               "-vf", "scale=600:-2", str(thumb)], capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        thumb.unlink(missing_ok=True)
        return None
    finally:
        source.unlink(missing_ok=True)
    if done.returncode != 0 or not thumb.is_file() or thumb.stat().st_size == 0:
        thumb.unlink(missing_ok=True)
        return None
    return thumb


def _read_member(archive: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_COVER_BYTES:
        return None
    return archive.read(info)


def _epub_cover(path: Path) -> bytes | None:
    with zipfile.ZipFile(path) as archive:
        container = ET.fromstring(archive.read("META-INF/container.xml"))
        rootfile = next((el.get("full-path") for el in container.iter() if el.tag.endswith("rootfile")), None)
        if not rootfile:
            return None
        opf = ET.fromstring(archive.read(rootfile))
        base = posixpath.dirname(rootfile)
        items = [el for el in opf.iter() if el.tag.endswith("}item") or el.tag == "item"]
        cover_id = next((el.get("content") for el in opf.iter()
                         if el.tag.rsplit("}", 1)[-1] == "meta" and el.get("name") == "cover"), None)

        def is_image(el: ET.Element) -> bool:
            return (el.get("media-type") or "").startswith("image/") or (el.get("href") or "").lower().endswith(IMAGE_EXTS)

        candidates = [el for el in items if "cover-image" in (el.get("properties") or "").split()]
        candidates += [el for el in items if cover_id and el.get("id") == cover_id]
        candidates += [el for el in items if is_image(el) and "cover" in ((el.get("id") or "") + (el.get("href") or "")).lower()]
        for el in candidates:
            if not is_image(el) or not el.get("href"):
                continue
            member = posixpath.normpath(posixpath.join(base, urllib.parse.unquote(el.get("href"))))
            if member.startswith(("..", "/")):
                continue  # a zip member name is only ever looked up, never written to disk
            data = _read_member(archive, member)
            if data:
                return data
    return None


def _natural(name: str) -> list:
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", name)]


def _cbz_cover(path: Path) -> bytes | None:
    with zipfile.ZipFile(path) as archive:
        names = sorted((i.filename for i in archive.infolist()
                        if not i.is_dir() and i.filename.lower().endswith(IMAGE_EXTS)), key=_natural)
        for name in names:
            data = _read_member(archive, name)
            if data:
                return data
    return None


def _pdf_cover(path: Path, directory: Path) -> Path | None:
    """First page as the cover, if poppler's pdftoppm is installed."""
    if not shutil.which("pdftoppm"):
        return None
    stem = directory / ".cover-page"
    page = directory / ".cover-page.jpg"
    try:
        subprocess.run(["pdftoppm", "-jpeg", "-r", "60", "-f", "1", "-l", "1", "-singlefile", str(path), str(stem)],
                       capture_output=True, timeout=TIMEOUT)
        if not page.is_file() or page.stat().st_size == 0:
            return None
        return _to_thumb(page.read_bytes(), directory)
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        page.unlink(missing_ok=True)
