import hashlib
import io
import zipfile

import pytest

from conftest import make_audio
from uploadarr import create_app
from uploadarr.config import Config
from uploadarr.media import UploadRejected, get_item, ingest, list_items, reject


def album_zip(tmp_path, files=None) -> bytes:
    gen = tmp_path / "gen"
    gen.mkdir(exist_ok=True)
    files = files or {"Artist/Album (2020)/01 - One.mp3": make_audio(gen / "a.mp3").read_bytes(),
                      "Artist/Album (2020)/02 - Two.mp3": make_audio(gen / "b.mp3").read_bytes()}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def staged(cfg):
    return [p for p in cfg.staging_dir.rglob("*") if p.is_file()]


def test_trusted_zip_becomes_one_album_item(cfg, conn, tmp_path):
    data = album_zip(tmp_path)
    item = ingest(cfg, conn, "alice", "Album.zip", io.BytesIO(data), len(data), allow_zip=True)
    assert item.kind == "album" and item.state == "queued"
    assert item.path.name == "album" and item.path.is_dir()
    assert item.sha256 == hashlib.sha256(data).hexdigest()
    assert [t.title for t in item.album.tracks] == ["One", "Two"]
    assert (item.album.album_artist, item.album.album, item.album.year) == ("Artist", "Album", 2020)
    assert item.suggestion.type == "music" and item.title == "Album"
    assert not (item.path.parent / "Album.zip").exists()
    assert get_item(conn, item.item_id).album.tracks[1].track == 2


def test_untrusted_zip_refused_before_the_body_is_read(cfg, conn):
    class Boom(io.BytesIO):
        def read(self, *a):
            raise AssertionError("body must not be read")

    with pytest.raises(UploadRejected) as err:
        ingest(cfg, conn, "bob", "Album.zip", Boom(), None, allow_zip=False)
    assert err.value.status == 403 and "trusted" in str(err.value)
    assert list(cfg.staging_dir.iterdir()) == []


def test_bad_track_in_zip_leaves_nothing(cfg, conn, tmp_path):
    data = album_zip(tmp_path, {"A/B/01 Good.mp3": make_audio(tmp_path / "g.mp3").read_bytes(),
                                "A/B/02 Bad.mp3": b"not audio"})
    with pytest.raises(UploadRejected, match=r"02 Bad\.mp3"):
        ingest(cfg, conn, "alice", "x.zip", io.BytesIO(data), len(data), allow_zip=True)
    assert list(cfg.staging_dir.iterdir()) == []
    assert conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0] == 0
    assert conn.execute("SELECT action FROM events").fetchone()["action"] == "upload-rejected"


def test_not_a_zip_rejected(cfg, conn):
    with pytest.raises(UploadRejected, match="not a valid zip"):
        ingest(cfg, conn, "alice", "x.zip", io.BytesIO(b"nope"), 4, allow_zip=True)
    assert list(cfg.staging_dir.iterdir()) == []


def test_hostile_zip_rejected_with_status(cfg, conn, tmp_path):
    data = album_zip(tmp_path, {"../evil.mp3": b"x"})
    with pytest.raises(UploadRejected, match="unsafe") as err:
        ingest(cfg, conn, "alice", "x.zip", io.BytesIO(data), len(data), allow_zip=True)
    assert err.value.status == 422 and list(cfg.staging_dir.iterdir()) == []


def test_reject_album_removes_the_tree(cfg, conn, tmp_path):
    data = album_zip(tmp_path)
    item = ingest(cfg, conn, "alice", "Album.zip", io.BytesIO(data), len(data), allow_zip=True)
    reject(cfg, conn, item.item_id, "dupe")
    assert staged(cfg) == [] and list_items(conn, "queued") == []


@pytest.fixture
def secured(cfg):
    return Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})


def headers(user, groups):
    return {"Remote-User": user, "Remote-Groups": groups}


def test_route_zip_for_trusted_and_not_for_plain_users(secured, tmp_path):
    client = create_app(secured).test_client()
    data = album_zip(tmp_path)
    plain = client.post("/upload", query_string={"name": "A.zip"}, data=data, headers=headers("bob", "users"))
    assert plain.status_code == 403 and "trusted" in plain.get_json()["error"]
    ok = client.post("/upload", query_string={"name": "A.zip"}, data=data, headers=headers("tia", "users,trusted"))
    assert ok.status_code == 201
    mine = client.get("/mine", headers=headers("tia", "users,trusted")).get_data(as_text=True)
    assert "A.zip" in mine and "album, 2 tracks" in mine
    admin = client.post("/upload", query_string={"name": "B.zip"}, data=data, headers=headers("root", "users,admins"))
    assert admin.status_code == 201


def test_upload_page_mentions_zip_only_for_trusted(secured):
    client = create_app(secured).test_client()
    assert b"limited to trusted accounts" in client.get("/upload", headers=headers("bob", "users")).data
    assert b".zip</code> holding one music album" in client.get("/upload", headers=headers("tia", "users,trusted")).data
