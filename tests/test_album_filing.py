import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from conftest import make_audio
from uploadarr import filing
from uploadarr.config import Config
from uploadarr.filing import Classification, FilingError, TrackEdit, apply_plan, build_plan, undo_filing
from uploadarr.media import get_item, ingest


def jpg(tmp_path) -> bytes:
    path = tmp_path / "gen" / "c.jpg"
    path.parent.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=1",
                    "-frames:v", "1", str(path)], check=True)
    return path.read_bytes()


def queued_album(cfg, conn, tmp_path, layout="one"):
    gen = tmp_path / "gen"
    gen.mkdir(exist_ok=True)
    track = lambda n: make_audio(gen / n).read_bytes()
    files = {"one": {"Artist/Album/01 - One.mp3": track("a.mp3"), "Artist/Album/02 - Two.mp3": track("b.mp3"),
                     "Artist/Album/cover.jpg": jpg(tmp_path)},
             "discs": {"Artist/Album/Disc 1/01 A.mp3": track("a.mp3"), "Artist/Album/Disc 2/01 B.mp3": track("b.mp3"),
                       "Artist/Album/cover.jpg": jpg(tmp_path)}}[layout]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return ingest(cfg, conn, "alice", "x.zip", io.BytesIO(out.getvalue()), len(out.getvalue()), allow_zip=True)


def cls_for(item, **kw):
    base = dict(type="music", artist="Artist", album="Album", year=2020,
                tracks=[TrackEdit(t.rel, t.disc, t.track, t.title) for t in item.album.tracks])
    return Classification(**{**base, **kw})


def file_album(cfg, conn, item, **kw):
    plan = build_plan(cfg, conn, [(item, cls_for(item, **kw))])
    assert plan.ok, plan.errors
    apply_plan(cfg, conn, plan)
    return plan


def tree(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_single_disc_short_layout_is_the_default(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    file_album(cfg, conn, item)
    assert tree(cfg.music_dir) == ["Artist/Album (2020)/01 - One.mp3", "Artist/Album (2020)/02 - Two.mp3",
                                   "Artist/Album (2020)/cover.jpg"]


def test_lidarr_naming_is_available_as_a_setting(cfg, conn, tmp_path):
    lidarr = Config(**{**cfg.__dict__, "music_naming": "lidarr"})
    item = queued_album(lidarr, conn, tmp_path)
    file_album(lidarr, conn, item)
    q = [t.quality for t in item.album.tracks]
    assert tree(lidarr.music_dir) == sorted([
        f"Artist/Album (2020)/Artist - Album - 01 - One {q[0]}.mp3",
        f"Artist/Album (2020)/Artist - Album - 02 - Two {q[1]}.mp3", "Artist/Album (2020)/cover.jpg"])
    assert q[0].startswith("MP3-")


def test_short_names_leave_room_for_long_titles(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    long_title = "A very long song title " * 12
    edits = [TrackEdit(item.album.tracks[0].rel, None, 1, long_title), TrackEdit(item.album.tracks[1].rel, None, 2, "Two")]
    file_album(cfg, conn, item, tracks=edits, artist="B" * 140, album="A" * 140)
    names = [p.name for p in cfg.music_dir.rglob("*.mp3")]
    assert all(len(n.encode()) <= 255 for n in names)
    long_one = next(n for n in names if n.startswith("01 - "))
    assert long_one.startswith("01 - A very long song title") and "BBBB" not in long_one and "AAAA" not in long_one


def test_filed_album_is_marked_filed_and_staging_removed(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    file_album(cfg, conn, item)
    assert get_item(conn, item.item_id).state == "filed" and list(cfg.staging_dir.iterdir()) == []
    assert conn.execute("SELECT type, dest_path FROM filings").fetchone()["type"] == "music"


def test_two_discs_get_medium_folders(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path, "discs")
    file_album(cfg, conn, item)
    assert tree(cfg.music_dir) == ["Artist/Album (2020)/CD 01/01 - A.mp3", "Artist/Album (2020)/CD 02/01 - B.mp3",
                                   "Artist/Album (2020)/cover.jpg"]


def test_medium_format_can_be_overridden(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path, "discs")
    file_album(cfg, conn, item, medium="Vinyl")
    assert any("/Vinyl 01/" in n for n in tree(cfg.music_dir))


def test_no_year_means_no_parentheses(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    file_album(cfg, conn, item, year=None)
    assert all(n.startswith("Artist/Album/") for n in tree(cfg.music_dir))


def test_tags_are_written_with_the_confirmed_values(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path, "discs")
    edits = [TrackEdit(t.rel, t.disc, t.track, f"Edited {i}", "Guest") for i, t in enumerate(item.album.tracks)]
    file_album(cfg, conn, item, tracks=edits, album="Edited Album", artist="Edited Artist")
    dest = next(p for p in cfg.music_dir.rglob("*.mp3"))
    tags = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_format", "-of", "json", str(dest)],
                                     capture_output=True, text=True, check=True).stdout)["format"]["tags"]
    assert tags["title"].startswith("Edited ") and tags["artist"] == "Guest"
    assert tags["album"] == "Edited Album" and tags["album_artist"] == "Edited Artist" and tags["disc"] in ("1", "2")


@pytest.mark.parametrize("change,expected", [
    ({"artist": ""}, "artist is required"), ({"album": " "}, "title is required"), ({"tracks": []}, "no tracks"),
    ({"year": 1700}, "between 1800"),
])
def test_album_level_errors(cfg, conn, tmp_path, change, expected):
    item = queued_album(cfg, conn, tmp_path)
    plan = build_plan(cfg, conn, [(item, cls_for(item, **change))])
    assert not plan.ok and expected in plan.errors[0]


def test_track_level_errors_name_the_track(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    good = [TrackEdit(t.rel, t.disc, t.track, t.title) for t in item.album.tracks]
    cases = {
        "a title is required": [TrackEdit(good[0].rel, None, 1, " "), good[1]],
        "track number": [TrackEdit(good[0].rel, None, None, "x"), good[1]],
        "used twice": [TrackEdit(good[0].rel, None, 1, "x"), TrackEdit(good[1].rel, None, 1, "y")],
        "Unknown track": [TrackEdit("nope.mp3", None, 1, "x"), good[1]],
        "disc number": [TrackEdit(good[0].rel, 0, 1, "x"), good[1]],
    }
    for expected, edits in cases.items():
        plan = build_plan(cfg, conn, [(item, cls_for(item, tracks=edits))])
        assert not plan.ok and expected in plan.errors[0], expected
    assert "01 - One.mp3" in build_plan(cfg, conn, [(item, cls_for(item, tracks=cases["a title is required"]))]).errors[0]
    assert list(cfg.music_dir.iterdir()) == []


def test_existing_album_folder_refused(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    (cfg.music_dir / "artist" / "album (2020)").mkdir(parents=True)
    plan = build_plan(cfg, conn, [(item, cls_for(item))])
    assert not plan.ok and "already exists" in plan.errors[0]


def test_failure_midway_leaves_nothing_and_keeps_staging(cfg, conn, tmp_path, monkeypatch):
    item = queued_album(cfg, conn, tmp_path)
    plan = build_plan(cfg, conn, [(item, cls_for(item))])
    real, calls = filing._retag_audio, []

    def flaky(op):
        calls.append(op)
        if len(calls) == 2:
            raise FilingError("ffmpeg blew up")
        return real(op)

    monkeypatch.setattr(filing, "_retag_audio", flaky)
    with pytest.raises(FilingError):
        apply_plan(cfg, conn, plan)
    assert tree(cfg.music_dir) == [] and list(cfg.music_dir.iterdir()) == []
    assert (item.path / "Artist/Album/01 - One.mp3").is_file() and get_item(conn, item.item_id).state == "queued"


def test_undo_restores_every_track_and_the_cover(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    before = tree(item.path)
    file_album(cfg, conn, item)
    assert undo_filing(cfg, conn, item.item_id) == []
    assert tree(item.path) == before and item.thumb.is_file()
    assert list(cfg.music_dir.iterdir()) == []
    back = get_item(conn, item.item_id)
    assert back.state == "queued" and len(back.album.tracks) == 2


def test_album_may_only_be_filed_as_music(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    for kind in ("movie", "show", "book", "audiobook", "video"):
        plan = build_plan(cfg, conn, [(item, Classification(type=kind, title="t", year=2020, show="s", author="a"))])
        assert not plan.ok and "cannot be filed as" in plan.errors[0]


def test_unsafe_and_long_titles_stay_safe(cfg, conn, tmp_path):
    item = queued_album(cfg, conn, tmp_path)
    edits = [TrackEdit(item.album.tracks[0].rel, None, 1, "A/B: C?" + "x" * 400),
             TrackEdit(item.album.tracks[1].rel, None, 2, "../../evil")]
    file_album(cfg, conn, item, tracks=edits)
    names = [p.name for p in cfg.music_dir.rglob("*") if p.is_file()]
    assert all(len(n.encode()) <= 255 for n in names) and not any("/" in n for n in names)
    assert not (cfg.music_dir.parent / "evil").exists()
