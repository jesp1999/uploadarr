from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import make_audio, make_video, queue_upload
from uploadarr import notify
from uploadarr.config import Config
from uploadarr.filing import Classification, apply_plan, build_plan


def hooked(cfg, **kw):
    return Config(**{**cfg.__dict__, **kw})


def file_all(cfg, conn, pairs):
    plan = build_plan(cfg, conn, pairs)
    assert plan.ok, plan.errors
    apply_plan(cfg, conn, plan)
    return plan


def age(conn, item_id, days):
    stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with conn:
        conn.execute("UPDATE uploads SET created_at = ? WHERE item_id = ?", (stamp, item_id))


def test_queue_ping_only_for_aged_items_and_once_a_day(cfg, conn, video):
    cfg = hooked(cfg, discord_webhook_url="https://hook")
    item = queue_upload(cfg, conn, video)
    sent = []
    post = lambda url, text: sent.append((url, text))
    assert notify.check_queue(cfg, conn, post=post) is False  # fresh
    age(conn, item.item_id, 8)
    assert notify.check_queue(cfg, conn, post=post) is True
    assert "1 of 1" in sent[0][1] and "7 days" in sent[0][1]
    assert notify.check_queue(cfg, conn, post=post) is False  # within 24 hours
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    assert notify.check_queue(cfg, conn, now=later, post=post) is True


def test_queue_ping_off_without_webhook(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    age(conn, item.item_id, 30)
    assert notify.check_queue(cfg, conn, post=lambda *a: 1 / 0) is False


def test_new_upload_message(cfg, conn, video):
    cfg = hooked(cfg, discord_webhook_url="https://hook")
    item = queue_upload(cfg, conn, video, user="alice")
    sent = []
    assert notify.notify_upload(cfg, item, post=lambda url, text: sent.append((url, text))) is True
    assert sent[0][0] == "https://hook"
    assert "alice" in sent[0][1] and "sample.mp4" in sent[0][1] and "movie" in sent[0][1]


def test_new_upload_off_or_failing_never_raises(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    assert notify.notify_upload(cfg, item, post=lambda *a: 1 / 0) is False
    on = hooked(cfg, discord_webhook_url="https://hook")
    assert notify.notify_upload(on, item, post=lambda *a: 1 / 0) is False


def test_added_embeds_for_each_type(cfg, conn, tmp_path):
    a = queue_upload(cfg, conn, make_video(tmp_path / "a.mp4"), user="alice")
    b = queue_upload(cfg, conn, make_audio(tmp_path / "b.mp3"), user="bob")
    plan = file_all(cfg, conn, [
        (a, Classification(type="movie", title="Film", year=2020)),
        (b, Classification(type="music", title="Song", artist="Band", album="LP"))])
    embeds = notify.added_embeds(plan)
    titles = [e["title"] for e, _ in embeds]
    assert titles == ["Movie Added: Film (2020)", "Music Added: Band - Song"]
    fields = {f["name"]: f["value"] for f in embeds[0][0]["fields"]}
    assert fields["Uploader"] == "alice" and fields["Library"] == "Uploads Movies"
    thumb = embeds[0][1]
    assert thumb is not None and Path(thumb).is_file() and cfg.movies_dir in Path(thumb).parents


def test_added_embeds_group_episodes_of_one_show(cfg, conn, tmp_path):
    items = [queue_upload(cfg, conn, make_video(tmp_path / f"{n}.mp4")) for n in "abc"]
    plan = file_all(cfg, conn, [
        (items[i], Classification(type="show", title=f"Ep {i + 1}", show="Series", season=1, episode=i + 1,
                                  show_year=2021)) for i in range(3)])
    embeds = notify.added_embeds(plan)
    assert [e["title"] for e, _ in embeds] == ["Episodes Added: Series (3)"]
    assert "S01E02" in embeds[0][0]["description"]


def test_single_episode_title(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    plan = file_all(cfg, conn, [(item, Classification(type="show", title="Pilot", show="Series", season=1,
                                                      episode=1, show_year=2021))])
    assert notify.added_embeds(plan)[0][0]["title"] == "Episode Added: Series S01E01 - Pilot"


def test_notify_added_posts_once_and_never_raises(cfg, conn, video):
    on = hooked(cfg, discord_added_webhook_url="https://added")
    item = queue_upload(on, conn, video)
    plan = file_all(on, conn, [(item, Classification(type="movie", title="Film", year=2020))])
    calls = []
    assert notify.notify_added(on, plan, post=lambda url, embeds, images: calls.append((url, embeds, images))) is True
    url, embeds, images = calls[0]
    assert url == "https://added" and embeds[0]["image"]["url"].startswith("attachment://") and len(images) == 1
    assert notify.notify_added(on, plan, post=lambda *a: 1 / 0) is False
    assert notify.notify_added(cfg, plan, post=lambda *a: 1 / 0) is False  # webhook unset


def test_upload_route_fires_alert(cfg, video, monkeypatch):
    from uploadarr import create_app
    on = hooked(cfg, discord_webhook_url="https://hook")
    monkeypatch.setattr(notify, "spawn", lambda fn, *a: fn(*a))
    sent = []
    monkeypatch.setattr(notify, "_post", lambda url, text: sent.append(text))
    resp = create_app(on, start_background=False).test_client().post(
        "/upload", query_string={"name": "sample.mp4"}, data=video.read_bytes())
    assert resp.status_code == 201 and len(sent) == 1 and "sample.mp4" in sent[0]


def test_album_alerts(cfg, conn, tmp_path):
    import io
    import zipfile
    from conftest import make_audio
    from uploadarr.filing import TrackEdit
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Artist/Album (2020)/01 - One.mp3", make_audio(tmp_path / "a.mp3").read_bytes())
        z.writestr("Artist/Album (2020)/02 - Two.mp3", make_audio(tmp_path / "b.mp3").read_bytes())
    from uploadarr.media import ingest
    on = hooked(cfg, discord_webhook_url="https://hook", discord_added_webhook_url="https://added")
    item = ingest(on, conn, "tia", "Album.zip", io.BytesIO(out.getvalue()), len(out.getvalue()), allow_zip=True)
    sent = []
    notify.notify_upload(on, item, post=lambda url, text: sent.append(text))
    assert "tia" in sent[0] and "Album.zip" in sent[0] and "album, 2 tracks" in sent[0]
    cls = Classification(type="music", artist="Artist", album="Album", year=2020,
                         tracks=[TrackEdit(t.rel, t.disc, t.track, t.title) for t in item.album.tracks])
    plan = file_all(on, conn, [(item, cls)])
    embed, thumb = notify.added_embeds(plan)[0]
    assert embed["title"] == "Album Added: Artist - Album (2 tracks)"
    assert {f["name"]: f["value"] for f in embed["fields"]}["Library"] == "Uploads Music"
