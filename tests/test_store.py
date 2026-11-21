import hashlib
import io
import shutil
from collections import namedtuple

import pytest

from uploadarr import media
from uploadarr.media import UploadRejected, get_item, ingest, list_items, reject, safe_filename


def upload(cfg, conn, path, user="alice", name=None):
    data = path.read_bytes()
    return ingest(cfg, conn, user, name or path.name, io.BytesIO(data), len(data))


def staged(cfg):
    return [p for p in cfg.staging_dir.rglob("*") if p.is_file()]


def test_valid_upload_is_staged_and_queued(cfg, conn, video):
    item = upload(cfg, conn, video)
    assert item.state == "queued" and item.uploader == "alice"
    assert item.path.parent.parent == cfg.staging_dir and item.path.name == "sample.mp4"
    assert item.sha256 == hashlib.sha256(video.read_bytes()).hexdigest()
    assert item.kind == "video" and item.suggestion.type == "movie"
    assert get_item(conn, item.item_id).item_id == item.item_id


@pytest.mark.parametrize("name", ["../../etc/x.mp4", "a/b.mp4", "..mp4", "a\x00b.mp4", "...", "x/../../y.mp4"])
def test_hostile_filenames_stay_inside_staging(cfg, conn, video, name):
    try:
        item = upload(cfg, conn, video, name=name)
    except UploadRejected:
        assert staged(cfg) == []
        return
    assert cfg.staging_dir in item.path.resolve().parents
    assert "/" not in item.path.name and "\x00" not in item.path.name


def test_safe_filename_rules():
    assert safe_filename("a/b\\c.mp4") == "b-c.mp4" or safe_filename("a/b\\c.mp4").endswith("c.mp4")
    with pytest.raises(UploadRejected):
        safe_filename("...")
    assert len(safe_filename("x" * 400 + ".mp4").encode()) <= 150
    assert safe_filename("x" * 400 + ".mp4").endswith(".mp4")


def test_invalid_leaves_nothing(cfg, conn, tmp_path):
    bad = tmp_path / "a.mp4"
    bad.write_text("not media")
    with pytest.raises(UploadRejected, match="not a valid media file"):
        upload(cfg, conn, bad)
    assert staged(cfg) == [] and list(cfg.staging_dir.iterdir()) == []
    assert conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0] == 0
    assert conn.execute("SELECT action FROM events").fetchone()["action"] == "upload-rejected"


def test_over_cap_stream(cfg, conn, video):
    small = cfg.__class__(**{**cfg.__dict__, "max_upload_bytes": 1024})
    with pytest.raises(UploadRejected) as err:
        ingest(small, conn, "alice", "a.mp4", io.BytesIO(video.read_bytes()), None)
    assert err.value.status == 413
    assert staged(small) == [] and list(small.staging_dir.iterdir()) == []


def test_content_length_over_cap_rejected_before_reading(cfg, conn):
    small = cfg.__class__(**{**cfg.__dict__, "max_upload_bytes": 10})

    class Boom(io.BytesIO):
        def read(self, *a):
            raise AssertionError("body must not be read")

    with pytest.raises(UploadRejected) as err:
        ingest(small, conn, "alice", "a.mp4", Boom(), 11)
    assert err.value.status == 413


def test_low_disk_rejected(cfg, conn, video, monkeypatch):
    strict = cfg.__class__(**{**cfg.__dict__, "min_free_bytes": 100})
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(media.shutil, "disk_usage", lambda p: usage(1000, 950, 50))
    with pytest.raises(UploadRejected) as err:
        upload(strict, conn, video)
    assert err.value.status == 507 and staged(strict) == []


def test_same_name_two_users(cfg, conn, video):
    a = upload(cfg, conn, video, user="alice")
    b = upload(cfg, conn, video, user="bob")
    assert a.path != b.path and a.path.exists() and b.path.exists()


def test_list_items_scoped_by_uploader(cfg, conn, video):
    upload(cfg, conn, video, user="alice")
    upload(cfg, conn, video, user="bob")
    assert len(list_items(conn, "queued")) == 2
    assert [i.uploader for i in list_items(conn, "queued", uploader="bob")] == ["bob"]


def test_reject_removes_file_and_sets_reason(cfg, conn, video):
    item = upload(cfg, conn, video)
    reject(cfg, conn, item.item_id, "wrong library")
    assert not item.path.exists() and not item.path.parent.exists()
    row = get_item(conn, item.item_id)
    assert row.state == "rejected" and row.reason == "wrong library"
    assert list_items(conn, "queued") == []


def test_aborted_stream_leaves_nothing(cfg, conn, video):
    class Dropped(io.BytesIO):
        calls = 0

        def read(self, n=-1):
            Dropped.calls += 1
            if Dropped.calls > 1:
                raise ConnectionResetError("client went away")
            return super().read(1024)

    with pytest.raises(ConnectionResetError):
        ingest(cfg, conn, "alice", "a.mp4", Dropped(video.read_bytes()), None)
    assert list(cfg.staging_dir.iterdir()) == []
    assert conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0] == 0
