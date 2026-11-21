import io
import zipfile

from conftest import make_audio
from uploadarr import create_app
from uploadarr.config import Config
from uploadarr.media import ingest_many
from uploadarr.usage import disk_usage


def artist_zip(tmp_path):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for i, (album, n) in enumerate([("One (2001)", 2), ("Two (2005)", 1)]):
            for t in range(1, n + 1):
                z.writestr(f"The Band/{album}/{t:02d} - Song {i}{t}.mp3", make_audio(tmp_path / f"{i}{t}.mp3").read_bytes())
        z.writestr("The Band/artist.jpg", b"not used")
    return out.getvalue()


def test_artist_zip_becomes_one_item_per_album(cfg, conn, tmp_path):
    items = ingest_many(cfg, conn, "tia", "Band.zip", io.BytesIO(artist_zip(tmp_path)), None, allow_zip=True)
    assert sorted((i.album.album, len(i.album.tracks), i.album.year) for i in items) == [("One", 2, 2001), ("Two", 1, 2005)]
    assert all(i.album.album_artist == "The Band" and i.path.is_dir() for i in items)
    assert sorted(p.name for p in cfg.staging_dir.iterdir()) == sorted(i.item_id for i in items)
    assert len({i.item_id for i in items}) == 2


def test_usage_counts_unpacked_files_once(cfg, conn, tmp_path):
    ingest_many(cfg, conn, "tia", "Band.zip", io.BytesIO(artist_zip(tmp_path)), None, allow_zip=True)
    usage = disk_usage(conn)
    assert usage.queued == usage.total > 0 and list(usage.by_user) == ["tia"]


def test_queue_page_shows_usage(cfg, tmp_path):
    secured = Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})
    client = create_app(secured).test_client()
    admin = {"Remote-User": "root", "Remote-Groups": "users,admins"}
    client.post("/upload", query_string={"name": "a.mp3"}, data=make_audio(tmp_path / "a.mp3").read_bytes(),
                headers=admin, content_type="application/octet-stream")
    assert "Disk space used by uploads" in client.get("/queue", headers=admin).get_data(as_text=True)
    assert client.get("/queue", headers={"Remote-User": "u", "Remote-Groups": "users"}).status_code == 403
