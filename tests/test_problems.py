import pytest

from uploadarr.bundles import AlbumInfo, Track
from uploadarr.problems import Problem, check_album, check_file
from uploadarr.validate import Probe

GOOD = {"title": "Song", "artist": "Band", "album": "LP", "track": "3/12", "date": "2020-05-01"}


def audio(tags=None, **kw):
    base = dict(kind="audio", duration=200.0, codec="mp3", bit_rate=320000, has_cover=True, has_audio=True)
    return Probe(tags=dict(GOOD if tags is None else tags), **{**base, **kw})


def codes(problems):
    return [p.code for p in problems]


def by_code(problems, code):
    return next(p for p in problems if p.code == code)


# --- single files ------------------------------------------------------------------------------

def test_a_clean_music_file_has_no_problems():
    assert check_file("a.mp3", audio(), has_thumb=True) == []


def test_untagged_music_without_a_cover():
    found = check_file("a.mp3", audio(tags={}, has_cover=False), has_thumb=False)
    assert codes(found) == ["missing_tags", "no_cover", "untagged_extras"]
    assert "title, artist, album" in by_code(found, "missing_tags").message
    assert [p.severity for p in found] == ["warning", "warning", "info"]  # warnings come first


def test_only_track_and_year_missing_is_just_a_note():
    found = check_file("a.mp3", audio(tags={"title": "S", "artist": "B", "album": "A"}), has_thumb=True)
    assert codes(found) == ["untagged_extras"] and found[0].severity == "info"
    assert "track number, year" in found[0].message


@pytest.mark.parametrize("text", ["CafÃ©", "Donâ€™t", "bad�text"])
def test_garbled_tags(text):
    found = check_file("a.mp3", audio(tags={**GOOD, "title": text}), has_thumb=True)
    assert codes(found) == ["garbled_tags"] and "title" in found[0].message


@pytest.mark.parametrize("title", ["Track 01", "untitled", "Unknown", "AudioTrack 7", "Track01"])
def test_placeholder_titles(title):
    assert codes(check_file("a.mp3", audio(tags={**GOOD, "title": title}), has_thumb=True)) == ["placeholder_title"]


def test_a_title_that_is_not_a_placeholder_passes():
    assert check_file("a.mp3", audio(tags={**GOOD, "title": "Track Star"}), has_thumb=True) == []


@pytest.mark.parametrize("tags", [{"track": "abc"}, {"date": "n/a"}, {"date": "1066"}, {"track": "0"}])
def test_invalid_track_or_year_values(tags):
    assert codes(check_file("a.mp3", audio(tags={**GOOD, **tags}), has_thumb=True)) == ["bad_values"]


def test_short_and_low_bitrate_are_notes():
    found = check_file("a.mp3", audio(duration=3.0, bit_rate=96000), has_thumb=True)
    assert codes(found) == ["low_bitrate", "too_short"] or sorted(codes(found)) == ["low_bitrate", "too_short"]
    assert {p.severity for p in found} == {"info"}


def test_lossless_and_opus_are_not_flagged_for_bitrate():
    assert check_file("a.flac", audio(codec="flac", bit_rate=64000), has_thumb=True) == []
    assert check_file("a.opus", audio(codec="opus", bit_rate=96000), has_thumb=True) == []


def test_audiobook_needs_chapters_author_and_cover():
    bare = check_file("b.m4b", audio(tags={"title": "T"}, codec="aac", bit_rate=64000, chapters=0, has_cover=False),
                      has_thumb=False)
    assert sorted(codes(bare)) == ["missing_tags", "no_chapters", "no_cover"]
    assert "author" in by_code(bare, "missing_tags").message
    ok = check_file("b.m4b", audio(tags={"title": "T", "artist": "A"}, codec="aac", bit_rate=64000, chapters=9),
                    has_thumb=True)
    assert ok == []


def test_video_checks():
    clip = Probe(kind="video", duration=60.0, has_audio=True, width=1920, height=1080)
    assert check_file("v.mp4", clip, has_thumb=True) == []
    silent = Probe(kind="video", duration=60.0, has_audio=False, width=1920, height=1080)
    assert codes(check_file("v.mp4", silent, has_thumb=True)) == ["no_audio"]
    small = Probe(kind="video", duration=2.0, has_audio=True, width=320, height=240)
    assert sorted(codes(check_file("v.mp4", small, has_thumb=False))) == ["low_resolution", "no_preview", "too_short"]


def test_book_checks():
    tagged = Probe(kind="book", tags={"title": "A Book", "author": "Au Thor"})
    assert check_file("a.epub", tagged, has_thumb=True) == []
    assert codes(check_file("a.epub", tagged, has_thumb=False)) == ["no_cover"]
    assert codes(check_file("a.epub", Probe(kind="book", tags={}), has_thumb=True)) == ["missing_book_tags"]
    assert "title, author" in check_file("a.pdf", Probe(kind="book", tags={}), has_thumb=True)[0].message
    leftover = Probe(kind="book", tags={"title": "Microsoft Word - doc1.docx", "author": "A"})
    assert codes(check_file("a.pdf", leftover, has_thumb=True)) == ["placeholder_title"]
    assert codes(check_file("a.epub", Probe(kind="book", tags={"title": "Untitled", "author": "A"}), True)) == ["placeholder_title"]


def test_comics_and_mobi_are_not_nagged_about_tags_or_covers():
    assert check_file("c.cbz", Probe(kind="book", tags={}), has_thumb=True) == []
    assert check_file("m.mobi", Probe(kind="book", tags={}), has_thumb=False) == []


def test_problem_json_round_trip():
    p = Problem("no_cover", "No cover.", "warning")
    assert Problem.from_json(p.to_json()) == p


# --- albums --------------------------------------------------------------------------------------

def track(rel, n, disc=None, title="T", quality="MP3-320", artist=""):
    return Track(rel=rel, ext=".mp3", size=1, duration=200.0, disc=disc, track=n, title=title, artist=artist,
                 quality=quality)


def album(tracks, **kw):
    base = dict(album_artist="Artist", album="Album", year=2020, art="cover.jpg", skipped=[])
    return AlbumInfo(tracks=tracks, **{**base, **kw})


def probes_for(tracks, **kw):
    return {t.rel: audio(**kw) for t in tracks}


def album_problems(tracks, info_kw=None, probe_kw=None, has_cover=True):
    tracks = list(tracks)
    return check_album(album(tracks, **(info_kw or {})), probes_for(tracks, **(probe_kw or {})), has_cover)


def test_a_clean_album_has_no_problems():
    assert album_problems([track("1.mp3", 1), track("2.mp3", 2), track("3.mp3", 3)]) == []


def test_album_level_gaps_in_the_tags():
    found = album_problems([track("1.mp3", 1)], info_kw={"album_artist": "", "album": "", "year": None, "art": None},
                           has_cover=False)
    assert sorted(codes(found)) == ["missing_album_fields", "no_cover", "no_year"]
    assert "album artist, album title" in by_code(found, "missing_album_fields").message


def test_embedded_art_counts_as_a_cover():
    assert album_problems([track("1.mp3", 1)], info_kw={"art": None}, has_cover=True) == []


def test_missing_duplicate_and_gapped_track_numbers_are_named():
    found = album_problems([track("a.mp3", None), track("b.mp3", 2), track("c.mp3", 2), track("d.mp3", 5)])
    assert sorted(codes(found)) == ["duplicate_tracks", "missing_track_numbers", "track_gaps"]
    assert "a.mp3" in by_code(found, "missing_track_numbers").message
    assert "track 2" in by_code(found, "duplicate_tracks").message
    gaps = by_code(found, "track_gaps").message
    assert "1" in gaps and "3, 4" in gaps


def test_gaps_are_checked_per_disc():
    found = album_problems([track("1.mp3", 1, 1), track("2.mp3", 2, 1), track("3.mp3", 1, 2), track("4.mp3", 3, 2)])
    gaps = by_code(found, "track_gaps").message
    assert "Disc 2" in gaps and "Disc 1" not in gaps


def test_skipped_files_mixed_quality_and_untitled_tracks_are_notes():
    tracks = [track("1.mp3", 1, quality="FLAC"), track("2.mp3", 2, quality="MP3-320")]
    found = check_album(album(tracks, skipped=["booklet.pdf", "notes.txt"]),
                        {t.rel: audio(tags={"artist": "B", "album": "A"}) for t in tracks}, True)
    assert sorted(codes(found)) == ["mixed_quality", "skipped_files", "untitled_tracks"]
    assert {p.severity for p in found} == {"info"}
    assert "booklet.pdf" in by_code(found, "skipped_files").message


def test_garbled_and_placeholder_tags_name_the_file():
    tracks = [track("1.mp3", 1), track("2.mp3", 2)]
    probes = {"1.mp3": audio(tags={**GOOD, "title": "CafÃ©"}), "2.mp3": audio(tags={**GOOD, "title": "Track 02"})}
    found = check_album(album(tracks), probes, True)
    assert sorted(codes(found)) == ["garbled_tags", "placeholder_title"]
    assert "1.mp3" in by_code(found, "garbled_tags").message


def test_short_and_low_bitrate_tracks_are_notes():
    found = album_problems([track("1.mp3", 1)], probe_kw={"duration": 2.0, "bit_rate": 64000})
    assert sorted(codes(found)) == ["low_bitrate", "too_short"]


def test_long_lists_are_cut_at_five():
    tracks = [track(f"{i}.mp3", None) for i in range(9)]
    message = by_code(album_problems(tracks), "missing_track_numbers").message
    assert "and 4 more" in message and "8.mp3" not in message
