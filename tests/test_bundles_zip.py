import stat
import zipfile
from pathlib import Path

import pytest

from uploadarr.bundles import ZipRejected, extract_zip
from uploadarr.config import Config


def make_zip(path: Path, files: dict[str, bytes], compression=zipfile.ZIP_STORED) -> Path:
    with zipfile.ZipFile(path, "w", compression) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


def extract(cfg, tmp_path, files, **kw):
    cfg = Config(**{**cfg.__dict__, **kw})
    zip_path = make_zip(tmp_path / "in.zip", files)
    return extract_zip(cfg, zip_path, tmp_path / "out" / "album"), cfg


def written(tmp_path):
    return sorted(p.relative_to(tmp_path / "out").as_posix() for p in (tmp_path / "out").rglob("*") if p.is_file())


def test_happy_path_keeps_audio_and_images_only(cfg, tmp_path):
    result, _ = extract(cfg, tmp_path, {
        "Artist/Album/01 - One.mp3": b"a", "Artist/Album/02 - Two.flac": b"b", "Artist/Album/cover.jpg": b"c",
        "Artist/Album/Thumbs.db": b"j", "Artist/Album/desktop.ini": b"j", "__MACOSX/Artist/._01.mp3": b"j",
        "Artist/Album/booklet.pdf": b"p", "Artist/Album/notes.txt": b"n", "Artist/Album/.DS_Store": b"j"})
    assert sorted(result.files) == ["Artist/Album/01 - One.mp3", "Artist/Album/02 - Two.flac", "Artist/Album/cover.jpg"]
    assert sorted(result.skipped) == ["booklet.pdf", "notes.txt"]
    assert written(tmp_path) == ["album/" + f for f in sorted(result.files)]


@pytest.mark.parametrize("name", ["../x.mp3", "a/../../x.mp3", "/etc/x.mp3", "C:\\x.mp3", "..\\x.mp3", "a\\..\\..\\x.mp3"])
def test_traversal_names_rejected(cfg, tmp_path, name):
    with pytest.raises(ZipRejected, match="unsafe"):
        extract(cfg, tmp_path, {"ok.mp3": b"a", name: b"b"})
    assert written(tmp_path) == [] and not (tmp_path / "x.mp3").exists()


def test_symlink_rejected(cfg, tmp_path):
    zip_path = tmp_path / "in.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        info = zipfile.ZipInfo("link.mp3")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, "/etc/passwd")
    with pytest.raises(ZipRejected, match="symbolic link"):
        extract_zip(cfg, zip_path, tmp_path / "out" / "album")


def test_encrypted_entry_rejected(cfg, tmp_path):
    zip_path = make_zip(tmp_path / "in.zip", {"a.mp3": b"x"})
    data = bytearray(zip_path.read_bytes())
    data[6] |= 0x01  # local header general-purpose flag: encrypted
    data[data.index(b"PK\x01\x02") + 8] |= 0x01  # central directory copy
    zip_path.write_bytes(bytes(data))
    with pytest.raises(ZipRejected, match="password"):
        extract_zip(cfg, zip_path, tmp_path / "out" / "album")


@pytest.mark.parametrize("name", ["inner.zip", "x/inner.7z", "a.rar", "a.tar.gz", "a.tgz"])
def test_nested_archives_rejected(cfg, tmp_path, name):
    with pytest.raises(ZipRejected, match="archive"):
        extract(cfg, tmp_path, {"a.mp3": b"a", name: b"z"})
    assert written(tmp_path) == []


def test_m4p_rejected_as_drm(cfg, tmp_path):
    with pytest.raises(ZipRejected, match="DRM"):
        extract(cfg, tmp_path, {"a.m4p": b"x"})


def test_entry_count_cap(cfg, tmp_path):
    files = {f"{i}.mp3": b"x" for i in range(4)}
    with pytest.raises(ZipRejected, match="more than 3 files"):
        extract(cfg, tmp_path, files, max_zip_entries=3)
    assert written(tmp_path) == []


def test_declared_size_cap(cfg, tmp_path):
    with pytest.raises(ZipRejected, match="unpack"):
        extract(cfg, tmp_path, {"a.mp3": b"x" * 2000}, max_zip_unpacked_bytes=1000)
    assert written(tmp_path) == []


def test_ratio_bomb_rejected(cfg, tmp_path):
    zip_path = tmp_path / "in.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.wav", b"\0" * (60 * 2**20))
    with pytest.raises(ZipRejected, match="compress"):
        extract_zip(cfg, zip_path, tmp_path / "out" / "album")
    assert written(tmp_path) == []


def test_colliding_names_rejected(cfg, tmp_path):
    with pytest.raises(ZipRejected, match="same name"):
        extract(cfg, tmp_path, {"A/x.mp3": b"1", "a/X.mp3": b"2"})


def test_not_a_zip(cfg, tmp_path):
    bad = tmp_path / "in.zip"
    bad.write_bytes(b"this is not a zip")
    with pytest.raises(ZipRejected, match="not a valid zip"):
        extract_zip(cfg, bad, tmp_path / "out" / "album")


def test_low_disk_rejected(cfg, tmp_path, monkeypatch):
    from collections import namedtuple

    from uploadarr import bundles
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(bundles.shutil, "disk_usage", lambda p: usage(10, 9, 1))
    with pytest.raises(ZipRejected) as err:
        extract(cfg, tmp_path, {"a.mp3": b"x" * 100}, min_free_bytes=1000)
    assert err.value.status == 507
