import zipfile

import pytest
from pypdf import PdfWriter

from conftest import make_audio
from uploadarr.validate import ALLOWED, InvalidMedia, validate_file


def test_valid_video_probe(video):
    probe = validate_file(video)
    assert probe.kind == "video"
    assert probe.duration == pytest.approx(2, abs=0.5)


def test_valid_audio_with_tags(tmp_path):
    path = make_audio(tmp_path / "a.mp3", tags={"title": "Song", "artist": "Band"})
    probe = validate_file(path)
    assert probe.kind == "audio"
    assert probe.tags["title"] == "Song" and probe.tags["artist"] == "Band"


def test_text_named_mp4_rejected(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_text("hello, I am not media")
    with pytest.raises(InvalidMedia, match="not a valid media file"):
        validate_file(path)


def test_truncated_video_rejected(video, tmp_path):
    data = video.read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data[: int(len(data) * 0.6)])
    with pytest.raises(InvalidMedia):
        validate_file(cut)


def test_unknown_extension_rejected(tmp_path):
    path = tmp_path / "a.exe"
    path.write_bytes(b"MZ")
    with pytest.raises(InvalidMedia, match=r"\.mp4"):
        validate_file(path)


def test_zero_bytes_rejected(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(b"")
    with pytest.raises(InvalidMedia, match="empty"):
        validate_file(path)


def _epub(path, mimetype=True):
    with zipfile.ZipFile(path, "w") as z:
        if mimetype:
            z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
    return path


def test_epub_valid_and_broken(tmp_path):
    assert validate_file(_epub(tmp_path / "ok.epub")).kind == "book"
    with pytest.raises(InvalidMedia):
        validate_file(_epub(tmp_path / "bad.epub", mimetype=False))


def test_cbz_needs_image(tmp_path):
    good = tmp_path / "g.cbz"
    with zipfile.ZipFile(good, "w") as z:
        z.writestr("1.jpg", b"x")
    assert validate_file(good).kind == "book"
    bad = tmp_path / "b.cbz"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("readme.txt", "x")
    with pytest.raises(InvalidMedia):
        validate_file(bad)


def test_pdf_valid_and_truncated(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    pdf = tmp_path / "a.pdf"
    with open(pdf, "wb") as handle:
        writer.write(handle)
    assert validate_file(pdf).kind == "book"
    cut = tmp_path / "cut.pdf"
    cut.write_bytes(pdf.read_bytes()[:60])
    with pytest.raises(InvalidMedia):
        validate_file(cut)


def test_mobi_magic(tmp_path):
    ok = tmp_path / "a.mobi"
    ok.write_bytes(b"\0" * 60 + b"BOOKMOBI" + b"\0" * 100)
    assert validate_file(ok).kind == "book"
    bad = tmp_path / "b.mobi"
    bad.write_bytes(b"\0" * 200)
    with pytest.raises(InvalidMedia):
        validate_file(bad)


def test_extension_container_mismatch(tmp_path):
    mp3 = make_audio(tmp_path / "a.mp3")
    renamed = mp3.rename(tmp_path / "a.mkv")
    with pytest.raises(InvalidMedia):
        validate_file(renamed)


def test_allowlist_groups():
    assert ALLOWED[".m4b"] == "audio" and ALLOWED[".epub"] == "book" and ALLOWED[".mkv"] == "video"


def test_wma_validates(tmp_path):
    probe = validate_file(make_audio(tmp_path / "a.wma"))
    assert probe.kind == "audio" and probe.codec.startswith("wma")


def test_m4p_refused_as_drm(tmp_path):
    path = tmp_path / "a.m4p"
    path.write_bytes(b"x" * 100)
    with pytest.raises(InvalidMedia, match="DRM"):
        validate_file(path)


def test_probe_reports_codec_and_bitrate(tmp_path):
    probe = validate_file(make_audio(tmp_path / "a.mp3"))
    assert probe.codec == "mp3" and probe.bit_rate and probe.bit_rate > 0
