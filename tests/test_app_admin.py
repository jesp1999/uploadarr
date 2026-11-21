import pytest

from conftest import make_audio, make_video
from uploadarr import create_app
from uploadarr.config import Config
from uploadarr.db import connect
from uploadarr.media import get_item


@pytest.fixture
def secured(cfg):
    return Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})


ADMIN = {"Remote-User": "root", "Remote-Groups": "users,admins"}
USER = {"Remote-User": "alice", "Remote-Groups": "users"}


def put(client, user, name, data):
    resp = client.post("/upload", query_string={"name": name}, data=data, headers=user,
                       content_type="application/octet-stream")
    assert resp.status_code == 201, resp.get_data(as_text=True)
    return resp.get_json()["id"]


def test_queue_prefills_suggestions(secured, tmp_path):
    client = create_app(secured).test_client()
    put(client, USER, "The Film (2019).mp4", make_video(tmp_path / "x.mp4").read_bytes())
    page = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert 'value="movie" checked' in page and 'value="The Film"' in page and 'value="2019"' in page


def test_blank_fields_when_nothing_found(secured, tmp_path):
    client = create_app(secured).test_client()
    put(client, USER, "x.flac", make_audio(tmp_path / "x.flac").read_bytes())
    page = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert 'value="music" checked' in page
    assert 'name="artist" value=""' in page and 'name="album" value=""' in page


def test_type_switch_returns_matching_fields(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    html = client.get(f"/item/{iid}/fields?type=show", headers=ADMIN).get_data(as_text=True)
    assert 'name="show"' in html and 'name="author"' not in html


def test_preview_writes_nothing(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    resp = client.post(f"/item/{iid}/preview", headers=ADMIN, data={"type": "movie", "title": "T", "year": "2020"})
    assert b"Uploads_Movies" in resp.data and b"T (2020)" in resp.data
    assert list(secured.movies_dir.iterdir()) == []


def test_file_in_dry_run_writes_nothing(secured, tmp_path):
    dry = Config(**{**secured.__dict__, "dry_run": True})
    client = create_app(dry).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data={"type": "movie", "title": "T", "year": "2020"})
    assert b"Dry run" in resp.data and list(dry.movies_dir.iterdir()) == []


def test_file_then_undo(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data={"type": "movie", "title": "T", "year": "2020"})
    assert b"Filed 1 upload" in resp.data and (secured.movies_dir / "T (2020)" / "T (2020).mp4").is_file()
    assert iid not in client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert "T (2020)" in client.get("/filed", headers=ADMIN).get_data(as_text=True)
    assert "Filed" in client.get("/mine", headers=USER).get_data(as_text=True)
    client.post(f"/filed/{iid}/undo", headers=ADMIN)
    assert iid in client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert list(secured.movies_dir.iterdir()) == []


def test_reject_needs_reason_and_tells_uploader(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    empty = client.post(f"/item/{iid}/reject", headers=ADMIN, data={"reason": ""})
    assert empty.status_code == 200 and b"Give a reason" in empty.data and b"Nothing was rejected" in empty.data
    assert get_item(connect(secured.db_path), iid).state == "queued"
    done = client.post(f"/item/{iid}/reject", headers=ADMIN, data={"reason": "duplicate"})
    assert done.status_code == 200 and done.headers["HX-Retarget"] == f"#card-{iid}"
    assert done.headers["HX-Reswap"] == "outerHTML" and b"Rejected and deleted" in done.data
    assert "duplicate" in client.get("/mine", headers=USER).get_data(as_text=True)
    assert get_item(connect(secured.db_path), iid).state == "rejected"


def test_reject_in_dry_run_says_why_instead_of_failing_silently(secured, tmp_path):
    dry = Config(**{**secured.__dict__, "dry_run": True})
    client = create_app(dry).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    resp = client.post(f"/item/{iid}/reject", headers=ADMIN, data={"reason": "no"})
    assert resp.status_code == 200 and b"Dry-run mode is on" in resp.data and b"DRY_RUN=0" in resp.data
    assert "HX-Retarget" not in resp.headers  # the message goes in the card's result box; the card stays
    assert get_item(connect(dry.db_path), iid).state == "queued"


def test_reject_button_targets_the_result_box_so_refusals_are_visible(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    page = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert f'hx-post="/item/{iid}/reject"' in page
    reject_button = page[page.index(f'hx-post="/item/{iid}/reject"'):][:300]
    assert f'hx-target="#result-{iid}"' in reject_button and "outerHTML" not in reject_button


@pytest.mark.parametrize("method,path", [
    ("get", "/queue"), ("get", "/filed"), ("get", "/item/x/fields"), ("get", "/thumb/x"),
    ("post", "/item/x/preview"), ("post", "/item/x/file"), ("post", "/item/x/reject"), ("post", "/filed/x/undo")])
def test_users_get_403_on_admin_routes(secured, method, path):
    client = create_app(secured).test_client()
    assert getattr(client, method)(path, headers=USER).status_code == 403


def test_hostile_form_values_stay_inside_roots(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, USER, "x.mp4", make_video(tmp_path / "x.mp4").read_bytes())
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data={
        "type": "video", "title": "x", "name": "../../evil", "folder": "../../../etc"})
    assert b"alert" in resp.data or b"Filed" in resp.data
    outside = [p for p in tmp_path.rglob("*") if "evil" in p.name and secured.videos_dir not in p.parents]
    assert outside == []


def test_radios_disabled_for_types_a_file_cannot_be(secured, tmp_path):
    import re
    import zipfile
    client = create_app(secured).test_client()
    epub = tmp_path / "b.epub"
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
    put(client, USER, "b.epub", epub.read_bytes())
    page = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    radios = dict(re.findall(r'<input type="radio" name="type" value="(\w+)"([^>]*)', page))
    assert "disabled" not in radios["book"]
    assert all("disabled" in radios[t] for t in ("show", "movie", "video", "music", "audiobook"))


def test_server_refuses_a_disallowed_type_and_ignores_it_in_fields(secured, tmp_path):
    import zipfile
    client = create_app(secured).test_client()
    epub = tmp_path / "b.epub"
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
    iid = put(client, USER, "b.epub", epub.read_bytes())
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data={"type": "movie", "title": "T", "year": "2020"})
    assert b"cannot be filed as a movie" in resp.data and list(secured.movies_dir.iterdir()) == []
    assert 'name="author"' in client.get(f"/item/{iid}/fields?type=movie", headers=ADMIN).get_data(as_text=True)


# --- album bundles -----------------------------------------------------------------------------

TRUSTED = {"Remote-User": "tia", "Remote-Groups": "users,trusted"}


def album_zip(tmp_path):
    import io
    import zipfile
    gen = tmp_path / "gen"
    gen.mkdir(exist_ok=True)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Artist/Album (2020)/01 - One.mp3", make_audio(gen / "a.mp3").read_bytes())
        z.writestr("Artist/Album (2020)/02 - Two.mp3", make_audio(gen / "b.mp3").read_bytes())
    return out.getvalue()


def album_form(**override):
    form = {"type": "music", "artist": "Artist", "album": "Album", "year": "2020", "medium": "CD", "track_count": "2",
            "rel-0": "Artist/Album (2020)/01 - One.mp3", "disc-0": "", "track-0": "1", "title-0": "One", "tartist-0": "",
            "rel-1": "Artist/Album (2020)/02 - Two.mp3", "disc-1": "", "track-1": "2", "title-1": "Two", "tartist-1": ""}
    form.update(override)
    return form


def test_queue_shows_album_card_with_track_table(secured, tmp_path):
    client = create_app(secured).test_client()
    put(client, TRUSTED, "Album.zip", album_zip(tmp_path))
    page = client.get("/queue", headers=ADMIN).get_data(as_text=True)
    assert "album, 2 tracks" in page and 'name="track_count" value="2"' in page
    assert 'name="artist" value="Artist"' in page and 'name="album" value="Album"' in page
    import re
    assert 'name="title-0" value="One"' in page and re.search(r'name="track-1"[^>]*value="2"', page)
    radios = dict(re.findall(r'<input type="radio" name="type" value="(\w+)"([^>]*)', page))
    assert "disabled" not in radios["music"]
    assert all("disabled" in radios[t] for t in ("show", "movie", "video", "audiobook", "book"))


def test_album_preview_then_file_then_undo(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, TRUSTED, "Album.zip", album_zip(tmp_path))
    preview = client.post(f"/item/{iid}/preview", headers=ADMIN, data=album_form())
    assert b"01 - One.mp3" in preview.data and b"Album (2020)" in preview.data and list(secured.music_dir.iterdir()) == []
    filed = client.post(f"/item/{iid}/file", headers=ADMIN, data=album_form())
    assert b"Filed 1 upload" in filed.data
    names = sorted(p.name for p in (secured.music_dir / "Artist" / "Album (2020)").iterdir())
    assert names == ["01 - One.mp3", "02 - Two.mp3"]
    assert "Filed" in client.get("/mine", headers=TRUSTED).get_data(as_text=True)
    client.post(f"/filed/{iid}/undo", headers=ADMIN)
    assert list(secured.music_dir.iterdir()) == []
    assert "album, 2 tracks" in client.get("/queue", headers=ADMIN).get_data(as_text=True)


def test_album_form_errors_name_the_track_and_write_nothing(secured, tmp_path):
    client = create_app(secured).test_client()
    iid = put(client, TRUSTED, "Album.zip", album_zip(tmp_path))
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data=album_form(**{"track-1": ""}))
    assert b"02 - Two.mp3" in resp.data and b"track number" in resp.data
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data=album_form(**{"rel-0": "../../etc/passwd"}))
    assert b"Unknown track" in resp.data
    assert list(secured.music_dir.iterdir()) == []


def test_album_dry_run_writes_nothing(secured, tmp_path):
    dry = Config(**{**secured.__dict__, "dry_run": True})
    client = create_app(dry).test_client()
    iid = put(client, TRUSTED, "Album.zip", album_zip(tmp_path))
    resp = client.post(f"/item/{iid}/file", headers=ADMIN, data=album_form())
    assert b"Dry run" in resp.data and list(dry.music_dir.iterdir()) == []
