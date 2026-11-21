import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from pypdf import PdfWriter

from conftest import queue_upload
from uploadarr import covers
from uploadarr.covers import book_cover
from uploadarr.filing import Classification, apply_plan, build_plan, undo_filing


def image(tmp_path, name="c.jpg", size: int | str = 64) -> bytes:
    size = f"{size}x{size}" if isinstance(size, int) else size
    path = tmp_path / "gen" / name
    path.parent.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=1",
                    "-frames:v", "1", str(path)], check=True)
    return path.read_bytes()


def codec(path: Path) -> str:
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                           "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip()


def epub(path: Path, opf: str, files: dict[str, bytes] | None = None, opf_path="OEBPS/content.opf") -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   f'<container><rootfiles><rootfile full-path="{opf_path}"/></rootfiles></container>')
        z.writestr(opf_path, opf)
        for name, data in (files or {}).items():
            z.writestr(name, data)
    return path


def opf(manifest: str, meta: str = "") -> str:
    return (f'<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>T</dc:title>{meta}</metadata><manifest>{manifest}</manifest></package>')


def test_epub2_cover_via_meta_name(tmp_path):
    book = epub(tmp_path / "b.epub", opf('<item id="img1" href="Images/front.jpg" media-type="image/jpeg"/>',
                                         '<meta name="cover" content="img1"/>'),
                {"OEBPS/Images/front.jpg": image(tmp_path)})
    thumb = book_cover(book, tmp_path)
    assert thumb == tmp_path / "thumb.jpg" and thumb.is_file() and codec(thumb) == "mjpeg"


def test_epub3_cover_image_property_and_encoded_href(tmp_path):
    book = epub(tmp_path / "b.epub", opf(
        '<item id="x" properties="cover-image" href="img/my%20cover.png" media-type="image/png"/>'),
        {"OEBPS/img/my cover.png": image(tmp_path, "c.png")})
    assert book_cover(book, tmp_path).is_file()


def test_epub_cover_guessed_from_name_when_not_declared(tmp_path):
    book = epub(tmp_path / "b.epub", opf('<item id="cover-img" href="cover.jpg" media-type="image/jpeg"/>'),
                {"OEBPS/cover.jpg": image(tmp_path)})
    assert book_cover(book, tmp_path).is_file()


def test_epub_without_cover_returns_none(tmp_path):
    book = epub(tmp_path / "b.epub", opf('<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'),
                {"OEBPS/ch1.xhtml": b"<html/>"})
    assert book_cover(book, tmp_path) is None and not (tmp_path / "thumb.jpg").exists()


def test_epub_href_cannot_leave_the_archive(tmp_path):
    book = epub(tmp_path / "b.epub", opf(
        '<item id="c" properties="cover-image" href="../../../etc/passwd.jpg" media-type="image/jpeg"/>'))
    assert book_cover(book, tmp_path) is None


def test_corrupt_cover_is_ignored_not_an_error(tmp_path):
    book = epub(tmp_path / "b.epub", opf('<item id="c" properties="cover-image" href="c.jpg" media-type="image/jpeg"/>'),
                {"OEBPS/c.jpg": b"this is not a jpeg"})
    assert book_cover(book, tmp_path) is None
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["b.epub"]  # no leftovers


def test_oversized_cover_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(covers, "MAX_COVER_BYTES", 10)
    book = epub(tmp_path / "b.epub", opf('<item id="c" properties="cover-image" href="c.jpg" media-type="image/jpeg"/>'),
                {"OEBPS/c.jpg": image(tmp_path)})
    assert book_cover(book, tmp_path) is None


def test_cbz_uses_the_first_page_in_natural_order(tmp_path):
    first = image(tmp_path, "one.jpg", "32x64")  # portrait: 600 wide means 1200 high
    other = image(tmp_path, "two.jpg", "96x96")  # square: 600x600
    path = tmp_path / "c.cbz"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("page 10.jpg", other)
        z.writestr("page 2.jpg", other)
        z.writestr("page 1.jpg", first)
        z.writestr("notes.txt", "x")
    thumb = book_cover(path, tmp_path)
    height = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=height", "-of", "csv=p=0", str(thumb)],
                            capture_output=True, text=True).stdout.strip()
    assert height == "1200"  # the portrait page 1 was used, not page 10 or page 2


@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="poppler is not installed")
def test_pdf_first_page_becomes_the_cover(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(200, 300)
    pdf = tmp_path / "a.pdf"
    with open(pdf, "wb") as handle:
        writer.write(handle)
    thumb = book_cover(pdf, tmp_path)
    assert thumb == tmp_path / "thumb.jpg" and codec(thumb) == "mjpeg"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_pdf_without_poppler_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(covers.shutil, "which", lambda name: None)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert book_cover(pdf, tmp_path) is None


def test_mobi_has_no_cover(tmp_path):
    mobi = tmp_path / "a.mobi"
    mobi.write_bytes(b"\0" * 60 + b"BOOKMOBI")
    assert book_cover(mobi, tmp_path) is None


# --- integration: ingest, review, filing, undo -----------------------------------------------------

def test_book_cover_flows_through_ingest_filing_and_undo(cfg, conn, tmp_path):
    book = epub(tmp_path / "b.epub", opf('<item id="c" properties="cover-image" href="c.jpg" media-type="image/jpeg"/>'),
                {"OEBPS/c.jpg": image(tmp_path)})
    item = queue_upload(cfg, conn, book)
    assert item.thumb and item.thumb.is_file()
    plan = build_plan(cfg, conn, [(item, Classification(type="book", title="A Book", author="Au Thor"))])
    assert plan.ok, plan.errors
    apply_plan(cfg, conn, plan)
    folder = cfg.books_dir / "Au Thor" / "A Book"
    assert (folder / "A Book.epub").is_file() and (folder / "cover.jpg").is_file()
    undo_filing(cfg, conn, item.item_id)
    assert item.thumb.is_file() and item.path.is_file() and list(cfg.books_dir.iterdir()) == []


def test_book_without_cover_still_files(cfg, conn, tmp_path):
    book = epub(tmp_path / "b.epub", opf('<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'))
    item = queue_upload(cfg, conn, book)
    assert item.thumb is None
    plan = build_plan(cfg, conn, [(item, Classification(type="book", title="A Book", author="Au Thor"))])
    apply_plan(cfg, conn, plan)
    assert sorted(p.name for p in (cfg.books_dir / "Au Thor" / "A Book").iterdir()) == ["A Book.epub"]


def test_audiobook_cover_name_is_unchanged(cfg, conn, tmp_path):
    from conftest import make_audio
    path = make_audio(tmp_path / "b.m4a").rename(tmp_path / "b.m4b")
    item = queue_upload(cfg, conn, path)
    plan = build_plan(cfg, conn, [(item, Classification(type="audiobook", title="T", author="A"))])
    apply_plan(cfg, conn, plan)
    assert (cfg.audiobooks_dir / "A" / "T" / "T.m4b").is_file()
