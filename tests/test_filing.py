import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from conftest import make_audio, make_video, queue_upload
from uploadarr import filing
from uploadarr.filing import Classification, FilingError, apply_plan, build_plan, undo_filing
from uploadarr.media import get_item


def file_one(cfg, conn, item, **kw):
    plan = build_plan(cfg, conn, [(item, Classification(**kw))])
    assert plan.ok, plan.errors
    apply_plan(cfg, conn, plan)
    return plan


def lib_files(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_movie_layout_nfo_and_poster(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    file_one(cfg, conn, item, type="movie", title="Sample Film", year=2020)
    root = cfg.movies_dir / "Sample Film (2020)"
    assert (root / "Sample Film (2020).mp4").is_file()
    nfo = (root / "Sample Film (2020).nfo").read_text()
    assert "<title>Sample Film</title>" in nfo and "<year>2020</year>" in nfo
    assert nfo.rstrip().endswith("</movie>") and "<lockdata>true</lockdata>" in nfo
    assert "<plot" not in nfo and "<director" not in nfo
    assert (root / "poster.jpg").is_file()


def test_filing_removes_staged_copy_and_marks_filed(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    file_one(cfg, conn, item, type="movie", title="Sample Film", year=2020)
    assert not item.path.exists() and not item.path.parent.exists()
    assert get_item(conn, item.item_id).state == "filed"
    assert conn.execute("SELECT COUNT(*) FROM filings").fetchone()[0] == 1


def test_show_layout_and_next_episode(cfg, conn, tmp_path):
    a = queue_upload(cfg, conn, make_video(tmp_path / "a.mp4"))
    b = queue_upload(cfg, conn, make_video(tmp_path / "b.mp4"))
    file_one(cfg, conn, a, type="show", title="Pilot", show="My Show", season=1, episode=1, show_year=2019)
    file_one(cfg, conn, b, type="show", title="Second", show="My Show", season=1)
    folder = cfg.shows_dir / "My Show (2019)"
    assert (folder / "Season 01" / "My Show - S01E01 - Pilot.mp4").is_file()
    assert (folder / "Season 01" / "My Show - S01E02 - Second.mp4").is_file()
    assert (folder / "tvshow.nfo").is_file() and (folder / "poster.jpg").is_file()


def test_video_layout_with_folder(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    file_one(cfg, conn, item, type="video", title="Clip", name="Holiday Clip", folder="Family/2020")
    assert (cfg.videos_dir / "Family" / "2020" / "Holiday Clip" / "Holiday Clip.mp4").is_file()


def test_music_is_retagged_with_edited_fields(cfg, conn, tmp_path):
    item = queue_upload(cfg, conn, make_audio(tmp_path / "s.mp3", tags={"title": "Old", "artist": "Old"}))
    file_one(cfg, conn, item, type="music", title="New Title", artist="The Band", album="The Album", track=3)
    dest = cfg.music_dir / "The Band" / "The Album" / "03 - New Title.mp3"
    assert dest.is_file()
    tags = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(dest)],
        capture_output=True, text=True, check=True).stdout)["format"]["tags"]
    assert tags["title"] == "New Title" and tags["artist"] == "The Band" and tags["album"] == "The Album"


def test_audiobook_layout_and_metadata(cfg, conn, tmp_path):
    path = make_audio(tmp_path / "book.m4a")
    path = path.rename(tmp_path / "book.m4b")
    item = queue_upload(cfg, conn, path)
    file_one(cfg, conn, item, type="audiobook", title="Great Book", author="A. Writer", year=2001)
    folder = cfg.audiobooks_dir / "A. Writer" / "Great Book"
    assert (folder / "Great Book.m4b").is_file()
    meta = json.loads((folder / "metadata.json").read_text())
    assert meta["title"] == "Great Book" and meta["authors"] == ["A. Writer"]


def test_book_layout(cfg, conn, tmp_path):
    path = tmp_path / "x.epub"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
    item = queue_upload(cfg, conn, path)
    file_one(cfg, conn, item, type="book", title="A Book", author="Au Thor")
    assert (cfg.books_dir / "Au Thor" / "A Book" / "A Book.epub").is_file()


def test_missing_required_fields_refused(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    for kw in ({"type": "show", "title": "t", "show": None}, {"type": "movie", "title": "t"},
               {"type": "music", "title": "t", "artist": "A"}, {"type": "book", "title": "t"}):
        plan = build_plan(cfg, conn, [(item, Classification(**kw))])
        assert not plan.ok


def test_existing_destination_refused(cfg, conn, tmp_path):
    a = queue_upload(cfg, conn, make_video(tmp_path / "a.mp4"))
    b = queue_upload(cfg, conn, make_video(tmp_path / "b.mp4"))
    file_one(cfg, conn, a, type="movie", title="Same", year=2020)
    plan = build_plan(cfg, conn, [(b, Classification(type="movie", title="Same", year=2020))])
    assert not plan.ok and "already exists" in " ".join(plan.errors).lower()


def test_two_items_same_path_refused(cfg, conn, tmp_path):
    a = queue_upload(cfg, conn, make_video(tmp_path / "a.mp4"))
    b = queue_upload(cfg, conn, make_video(tmp_path / "b.mp4"))
    cls = Classification(type="show", title="Same", show="S", season=1, episode=1, show_year=2020)
    plan = build_plan(cfg, conn, [(a, cls), (b, Classification(**cls.__dict__))])
    assert not plan.ok


def test_batch_with_one_invalid_entry_writes_nothing(cfg, conn, tmp_path):
    a = queue_upload(cfg, conn, make_video(tmp_path / "a.mp4"))
    b = queue_upload(cfg, conn, make_video(tmp_path / "b.mp4"))
    plan = build_plan(cfg, conn, [(a, Classification(type="movie", title="Ok", year=2020)),
                                  (b, Classification(type="movie", title="Bad"))])
    assert not plan.ok
    with pytest.raises(FilingError):
        apply_plan(cfg, conn, plan)
    assert lib_files(cfg.movies_dir) == [] and a.path.exists()


def test_database_failure_keeps_staged_file_and_creates_nothing(cfg, conn, video, monkeypatch):
    item = queue_upload(cfg, conn, video)
    plan = build_plan(cfg, conn, [(item, Classification(type="movie", title="Boom", year=2020))])

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(filing, "log_event", boom)
    with pytest.raises(RuntimeError):
        apply_plan(cfg, conn, plan)
    assert item.path.exists() and lib_files(cfg.movies_dir) == []
    assert get_item(conn, item.item_id).state == "queued"


def test_undo_restores_staging_and_cleans_up(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    file_one(cfg, conn, item, type="movie", title="Sample Film", year=2020)
    assert undo_filing(cfg, conn, item.item_id) == []
    assert item.path.is_file() and item.thumb and item.thumb.is_file()
    assert lib_files(cfg.movies_dir) == [] and list(cfg.movies_dir.iterdir()) == []
    assert get_item(conn, item.item_id).state == "queued"
    assert conn.execute("SELECT COUNT(*) FROM filings").fetchone()[0] == 0


def test_undo_keeps_preexisting_show_folder(cfg, conn, video):
    existing = cfg.shows_dir / "Old Show (2010)"
    (existing / "Season 01").mkdir(parents=True)
    (existing / "tvshow.nfo").write_text("<tvshow/>")
    item = queue_upload(cfg, conn, video)
    file_one(cfg, conn, item, type="show", title="New", show="Old Show", season=1, episode=1)
    undo_filing(cfg, conn, item.item_id)
    assert (existing / "tvshow.nfo").read_text() == "<tvshow/>"
    assert not list((existing / "Season 01").iterdir())


def test_undo_leaves_files_changed_since_filing(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    file_one(cfg, conn, item, type="movie", title="Sample Film", year=2020)
    nfo = cfg.movies_dir / "Sample Film (2020)" / "Sample Film (2020).nfo"
    nfo.write_text("edited by hand")
    kept = undo_filing(cfg, conn, item.item_id)
    assert nfo.exists() and any("changed since filing" in k for k in kept)


def test_undo_unknown_item(cfg, conn):
    with pytest.raises(FilingError):
        undo_filing(cfg, conn, "nope")


def test_unsafe_names_cannot_escape_roots(cfg, conn, video):
    item = queue_upload(cfg, conn, video)
    plan = build_plan(cfg, conn, [(item, Classification(
        type="video", title="x", name="../../evil", folder="../../../etc"))])
    apply_plan(cfg, conn, plan) if plan.ok else None
    for path in cfg.videos_dir.parent.rglob("*"):
        assert str(path).startswith(str(cfg.videos_dir.parent))
    assert not os.path.exists(cfg.videos_dir.parent.parent / "evil")


def test_type_must_fit_the_file_kind(cfg, conn, tmp_path):
    epub = tmp_path / "x.epub"
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container/>")
    book = queue_upload(cfg, conn, epub)
    clip = queue_upload(cfg, conn, make_video(tmp_path / "v.mp4"))
    song = queue_upload(cfg, conn, make_audio(tmp_path / "s.mp3"))
    bad = [(book, "movie"), (book, "music"), (clip, "book"), (clip, "music"), (clip, "audiobook"),
           (song, "movie"), (song, "show"), (song, "video"), (song, "book")]
    for item, kind in bad:
        plan = build_plan(cfg, conn, [(item, Classification(
            type=kind, title="t", year=2020, show="s", artist="a", album="b", author="a", name="t"))])
        assert not plan.ok and "cannot be filed as" in plan.errors[0], (item.path.name, kind)
    assert filing.allowed_types("book") == ("book",)
    assert filing.allowed_types("audio") == ("music", "audiobook")


# --- single music files ---------------------------------------------------------------------------

def music(cfg, conn, tmp_path, name="s.mp3", **tags):
    return queue_upload(cfg, conn, make_audio(tmp_path / name, tags=tags))


def test_single_music_short_naming_with_year_folder(cfg, conn, tmp_path):
    item = music(cfg, conn, tmp_path)
    file_one(cfg, conn, item, type="music", title="Song", artist="Band", album="LP", year=2019, track=4)
    assert lib_files(cfg.music_dir) == ["Band/LP (2019)/04 - Song.mp3"]


def test_single_music_without_track_or_year(cfg, conn, tmp_path):
    item = music(cfg, conn, tmp_path)
    file_one(cfg, conn, item, type="music", title="Song", artist="Band", album="LP")
    assert lib_files(cfg.music_dir) == ["Band/LP/Song.mp3"]


def test_single_music_year_comes_from_the_tags_when_not_given(cfg, conn, tmp_path):
    item = music(cfg, conn, tmp_path, date="2015-06-01")
    file_one(cfg, conn, item, type="music", title="Song", artist="Band", album="LP", track=1)
    assert lib_files(cfg.music_dir) == ["Band/LP (2015)/01 - Song.mp3"]


def test_single_music_joins_an_existing_album_folder_whatever_its_year(cfg, conn, tmp_path):
    (cfg.music_dir / "band" / "lp (2018)").mkdir(parents=True)
    item = music(cfg, conn, tmp_path)
    file_one(cfg, conn, item, type="music", title="Song", artist="Band", album="LP", year=2020, track=2)
    assert lib_files(cfg.music_dir) == ["band/lp (2018)/02 - Song.mp3"]


def test_flac_keeps_its_extension(cfg, conn, tmp_path):
    item = music(cfg, conn, tmp_path, name="s.flac")
    file_one(cfg, conn, item, type="music", title="Song", artist="Band", album="LP", track=1)
    assert lib_files(cfg.music_dir) == ["Band/LP/01 - Song.flac"]


def test_lidarr_naming_for_single_music_when_asked(cfg, conn, tmp_path):
    from uploadarr.config import Config
    lidarr = Config(**{**cfg.__dict__, "music_naming": "lidarr"})
    item = music(lidarr, conn, tmp_path, name="s.flac")
    file_one(lidarr, conn, item, type="music", title="Song", artist="Band", album="LP", year=2019, track=4)
    assert lib_files(lidarr.music_dir) == ["Band/LP (2019)/Band - LP - 04 - Song FLAC.flac"]


def test_lidarr_names_stay_within_filename_limits(cfg, conn, tmp_path):
    from uploadarr.config import Config
    lidarr = Config(**{**cfg.__dict__, "music_naming": "lidarr"})
    item = music(lidarr, conn, tmp_path)
    file_one(lidarr, conn, item, type="music", title="x" * 500, artist="B" * 140, album="A" * 140, track=1)
    assert all(len(p.name.encode()) <= 255 for p in lidarr.music_dir.rglob("*") if p.is_file())


def test_short_names_stay_within_filename_limits(cfg, conn, tmp_path):
    item = music(cfg, conn, tmp_path)
    file_one(cfg, conn, item, type="music", title="x" * 500, artist="B" * 140, album="A" * 140, track=1)
    assert all(len(p.name.encode()) <= 255 for p in cfg.music_dir.rglob("*") if p.is_file())
