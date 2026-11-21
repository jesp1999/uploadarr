import io
import subprocess
import zipfile

import pytest

from conftest import make_audio, make_video, queue_upload
from uploadarr import create_app, media, notify
from uploadarr.config import Config
from uploadarr.media import get_item, ingest

ADMIN = {"Remote-User": "root", "Remote-Groups": "users,admins"}
USER = {"Remote-User": "alice", "Remote-Groups": "users"}
TRUSTED = {"Remote-User": "tia", "Remote-Groups": "users,trusted"}


@pytest.fixture
def secured(cfg):
    return Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def tagged_mp3_with_cover(tmp_path):
    gen = tmp_path / "gen"
    gen.mkdir(exist_ok=True)
    ff("-f", "lavfi", "-i", "testsrc=size=64x64:rate=1", "-frames:v", "1", str(gen / "c.jpg"))
    ff("-f", "lavfi", "-i", "sine=duration=20", "-i", str(gen / "c.jpg"), "-map", "0:a", "-map", "1:v", "-c:a",
       "libmp3lame", "-b:a", "320k", "-c:v", "copy", "-id3v2_version", "3",
       "-metadata", "title=Song", "-metadata", "artist=Band", "-metadata", "album=LP", "-metadata", "track=3",
       "-metadata", "date=2020", str(gen / "t.mp3"))
    return gen / "t.mp3"


def put(client, who, name, data):
    return client.post("/upload", query_string={"name": name}, data=data, headers=who,
                       content_type="application/octet-stream")


def codes(item):
    return [p.code for p in item.problems]


def test_untagged_music_is_accepted_with_problems(cfg, conn, tmp_path):
    item = queue_upload(cfg, conn, make_audio(tmp_path / "a.mp3"))
    assert item.state == "queued" and {"missing_tags", "no_cover"} <= set(codes(item))
    assert get_item(conn, item.item_id).problems == item.problems  # stored, not recomputed


def test_a_clean_upload_has_no_problems(cfg, conn, tmp_path):
    item = queue_upload(cfg, conn, tagged_mp3_with_cover(tmp_path))
    assert item.problems == []


def test_route_returns_problems_and_the_pages_show_them(secured, tmp_path):
    client = create_app(secured).test_client()
    resp = put(client, USER, "a.mp3", make_audio(tmp_path / "a.mp3").read_bytes())
    body = resp.get_json()
    assert resp.status_code == 201 and body["ok"] is True
    assert any("Missing tags" in p["message"] and p["severity"] == "warning" for p in body["problems"])
    mine = client.get("/mine", headers=USER).get_data(as_text=True)
    assert "Missing tags: title, artist, album." in mine and "No cover art is embedded" in mine
    queue = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert "problems found at upload" in queue and "Missing tags: title, artist, album." in queue


def test_clean_upload_shows_no_problem_list(secured, tmp_path):
    client = create_app(secured).test_client()
    resp = put(client, USER, "t.mp3", tagged_mp3_with_cover(tmp_path).read_bytes())
    assert resp.get_json()["problems"] == []
    assert 'class="problems"' not in client.get("/mine", headers=USER).get_data(as_text=True)


def test_other_users_problems_are_not_shown_to_you(secured, tmp_path):
    client = create_app(secured).test_client()
    put(client, USER, "a.mp3", make_audio(tmp_path / "a.mp3").read_bytes())
    assert "Missing tags" not in client.get("/mine", headers={"Remote-User": "bob", "Remote-Groups": "users"}).get_data(as_text=True)


def test_video_without_audio(cfg, conn, tmp_path):
    silent = tmp_path / "v.mp4"
    ff("-f", "lavfi", "-i", "testsrc=size=640x480:rate=10:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(silent))
    assert "no_audio" in codes(queue_upload(cfg, conn, silent))


def test_audiobook_chapters(cfg, conn, tmp_path):
    gen = tmp_path / "gen"
    gen.mkdir(exist_ok=True)
    (gen / "meta.txt").write_text(";FFMETADATA1\ntitle=Book\nartist=Au\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=One\n"
                                  "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=2000\ntitle=Two\n")
    ff("-f", "lavfi", "-i", "sine=duration=2", "-i", str(gen / "meta.txt"), "-map_metadata", "1", "-map_chapters", "1",
       "-c:a", "aac", str(gen / "with.m4a"))
    with_chapters = (gen / "with.m4a").rename(gen / "with.m4b")
    bare = make_audio(gen / "bare.m4a", tags={"title": "Book", "artist": "Au"}).rename(gen / "bare.m4b")
    assert "no_chapters" not in codes(queue_upload(cfg, conn, with_chapters))
    assert "no_chapters" in codes(queue_upload(cfg, conn, bare))


def test_opus_tags_on_the_stream_are_read(cfg, conn, tmp_path):
    try:
        path = make_audio(tmp_path / "a.opus", tags={"title": "Song", "artist": "Band", "album": "LP"})
    except subprocess.CalledProcessError:
        pytest.skip("no opus encoder")
    item = queue_upload(cfg, conn, path)
    assert "missing_tags" not in codes(item) and item.suggestion.artist == "Band"


def test_book_without_cover_or_metadata(cfg, conn, tmp_path):
    book = tmp_path / "b.epub"
    with zipfile.ZipFile(book, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
    assert set(codes(queue_upload(cfg, conn, book))) == {"no_cover", "missing_book_tags"}


def album_zip(tmp_path, with_cover=False):
    gen = tmp_path / "gen"
    gen.mkdir(exist_ok=True)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("A/B/One.mp3", make_audio(gen / "a.mp3").read_bytes())
        z.writestr("A/B/Two.mp3", make_audio(gen / "b.mp3").read_bytes())
        z.writestr("A/B/booklet.pdf", b"pdf")
    return out.getvalue()


def test_album_problems_are_reported_and_never_block(secured, tmp_path):
    client = create_app(secured).test_client()
    resp = put(client, TRUSTED, "Album.zip", album_zip(tmp_path))
    assert resp.status_code == 201
    got = {p["message"] for p in resp.get_json()["problems"]}
    assert any("without a track number" in m for m in got) and any("No cover" in m for m in got)
    assert any("booklet.pdf" in m for m in got)
    mine = client.get("/mine", headers=TRUSTED).get_data(as_text=True)
    assert "Tracks without a track number" in mine


def test_a_bug_in_the_checks_never_costs_an_upload(cfg, conn, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("checker bug")

    monkeypatch.setattr(media, "check_file", boom)
    item = queue_upload(cfg, conn, make_audio(tmp_path / "a.mp3"))
    assert item.state == "queued" and item.problems == []


def test_rows_from_before_the_report_still_load(cfg, conn, tmp_path):
    item = queue_upload(cfg, conn, make_audio(tmp_path / "a.mp3"))
    import json
    probe = json.loads(conn.execute("SELECT probe FROM uploads").fetchone()["probe"])
    probe.pop("problems")
    with conn:
        conn.execute("UPDATE uploads SET probe = ?", (json.dumps(probe),))
    assert get_item(conn, item.item_id).problems == []


def test_discord_alert_mentions_the_problems(cfg, conn, tmp_path):
    on = Config(**{**cfg.__dict__, "discord_webhook_url": "https://hook"})
    item = queue_upload(on, conn, make_audio(tmp_path / "a.mp3"))
    sent = []
    notify.notify_upload(on, item, post=lambda url, text: sent.append(text))
    assert "problem(s) found" in sent[0] and "Missing tags: title, artist, album" in sent[0]
    clean = queue_upload(on, conn, tagged_mp3_with_cover(tmp_path))
    notify.notify_upload(on, clean, post=lambda url, text: sent.append(text))
    assert "problem" not in sent[1]
