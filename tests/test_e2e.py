from conftest import make_audio, make_video
from uploadarr import create_app
from uploadarr.config import Config

ADMIN = {"Remote-User": "root", "Remote-Groups": "users,admins"}
USER = {"Remote-User": "alice", "Remote-Groups": "users"}


def test_upload_review_file_and_undo(cfg, tmp_path):
    secured = Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})
    client = create_app(secured).test_client()
    video = make_video(tmp_path / "film.mp4").read_bytes()

    bad = client.post("/upload", query_string={"name": "broken.mp4"}, data=b"junk", headers=USER)
    assert bad.status_code == 422 and "not a valid media file" in bad.get_json()["error"]

    good = client.post("/upload", query_string={"name": "My Film (2018).mp4"}, data=video, headers=USER)
    iid = good.get_json()["id"]
    assert "Waiting for review" in client.get("/mine", headers=USER).get_data(as_text=True)

    queue = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert "My Film (2018).mp4" in queue and 'value="My Film"' in queue

    filed = client.post(f"/item/{iid}/file", headers=ADMIN, data={"type": "movie", "title": "My Film", "year": "2018"})
    assert b"Filed 1 upload" in filed.data
    folder = secured.movies_dir / "My Film (2018)"
    assert (folder / "My Film (2018).mp4").is_file() and (folder / "My Film (2018).nfo").is_file()
    assert list(secured.staging_dir.iterdir()) == []
    assert "Filed" in client.get("/mine", headers=USER).get_data(as_text=True)

    client.post(f"/filed/{iid}/undo", headers=ADMIN)
    assert list(secured.movies_dir.iterdir()) == []
    assert iid in client.get("/queue", headers=ADMIN).get_data(as_text=True)


def test_music_flow_with_suggested_tags(cfg, tmp_path):
    client = create_app(cfg).test_client()
    audio = make_audio(tmp_path / "s.mp3", tags={"title": "Song", "artist": "Band", "album": "LP"}).read_bytes()
    iid = client.post("/upload", query_string={"name": "s.mp3"}, data=audio).get_json()["id"]
    page = client.get("/queue").get_data(as_text=True)
    assert 'value="Band"' in page and 'value="LP"' in page and 'value="Song"' in page
    client.post(f"/item/{iid}/file", data={"type": "music", "title": "Song", "artist": "Band", "album": "LP"})
    assert len(list((cfg.music_dir / "Band" / "LP").glob("Band - LP - Song MP3-*.mp3"))) == 1
