import subprocess
import zipfile
from pathlib import Path

import pytest

from conftest import make_audio
from uploadarr.bundles import ZipRejected, build_album, parse_track_name, quality_label


def audio(tmp_path, name, **tags) -> bytes:
    (tmp_path / "gen").mkdir(exist_ok=True)
    return make_audio(tmp_path / "gen" / name, tags=tags).read_bytes()


def jpg(tmp_path) -> bytes:
    path = tmp_path / "gen" / "c.jpg"
    path.parent.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=1",
                    "-frames:v", "1", str(path)], check=True)
    return path.read_bytes()


def build(cfg, tmp_path, files: dict[str, bytes]):
    tmp_path.mkdir(exist_ok=True)
    zip_path = tmp_path / "in.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    staging = tmp_path / "stage"
    staging.mkdir()
    return build_album(cfg, zip_path, staging) + (staging, zip_path)


def rows(info):
    return [(t.disc, t.track, t.title) for t in info.tracks]


def test_jellyfin_layout_without_tags(cfg, tmp_path):
    files = {"Some Artist/Great Album/01 - Song One.mp3": audio(tmp_path, "a.mp3"),
             "Some Artist/Great Album/02 - Song Two.mp3": audio(tmp_path, "b.mp3"),
             "Some Artist/Great Album/cover.jpg": jpg(tmp_path)}
    info, thumb, total, duration, staging, zip_path = build(cfg, tmp_path, files)
    assert (info.album_artist, info.album, info.year) == ("Some Artist", "Great Album", None)
    assert rows(info) == [(None, 1, "Song One"), (None, 2, "Song Two")]
    assert info.art == "Some Artist/Great Album/cover.jpg" and thumb == staging / "album" / info.art
    assert duration > 3 and total > 0 and not zip_path.exists()


def test_tags_beat_folder_and_filename_names(cfg, tmp_path):
    files = {"Wrong/Folder/09 - Wrong Name.mp3": audio(
        tmp_path, "a.mp3", title="Right Title", artist="Track Artist", album="Tagged Album",
        album_artist="Tagged Artist", track="3/12", disc="1/2", date="2019-05-01")}
    info, *_ = build(cfg, tmp_path, files)
    assert (info.album_artist, info.album, info.year) == ("Tagged Artist", "Tagged Album", 2019)
    assert rows(info) == [(1, 3, "Right Title")] and info.tracks[0].artist == "Track Artist"


def test_itunes_layout_with_compilation_and_disc_prefix(cfg, tmp_path):
    files = {"iTunes/Music/Compilations/Hits/1-01 One.m4a": audio(tmp_path, "a.m4a"),
             "iTunes/Music/Compilations/Hits/2-01 Two.m4a": audio(tmp_path, "b.m4a")}
    info, *_ = build(cfg, tmp_path, files)
    assert (info.album_artist, info.album) == ("Various Artists", "Hits")
    assert rows(info) == [(1, 1, "One"), (2, 1, "Two")]


def test_itunes_unknown_artist_and_album_stay_blank(cfg, tmp_path):
    info, *_ = build(cfg, tmp_path, {"Unknown Artist/Unknown Album/01 Foo.m4a": audio(tmp_path, "a.m4a")})
    assert (info.album_artist, info.album) == ("", "")


def test_wmp_layout_prefers_large_art_and_ignores_small_and_junk(cfg, tmp_path):
    files = {"Artist/Album/01 Song.wma": audio(tmp_path, "a.wma"),
             "Artist/Album/AlbumArt_{ABC-123}_Large.jpg": jpg(tmp_path),
             "Artist/Album/AlbumArt_{ABC-123}_Small.jpg": b"small",
             "Artist/Album/AlbumArtSmall.jpg": b"small", "Artist/Album/desktop.ini": b"x"}
    info, thumb, *_ = build(cfg, tmp_path, files)
    assert info.art == "Artist/Album/AlbumArt_{ABC-123}_Large.jpg"
    assert rows(info) == [(None, 1, "Song")] and info.tracks[0].quality == "WMA"
    assert (info.album_artist, info.album) == ("Artist", "Album")


def test_lidarr_layout_with_year_quality_and_medium_folders(cfg, tmp_path):
    files = {"Some Album (2018)/CD 01/Some Artist - Some Album - 01 - First Song MP3-128.mp3": audio(tmp_path, "a.mp3"),
             "Some Album (2018)/CD 02/Some Artist - Some Album - 01 - Second Song MP3-128.mp3": audio(tmp_path, "b.mp3")}
    info, *_ = build(cfg, tmp_path, files)
    assert (info.album_artist, info.album, info.year, info.medium) == ("Some Artist", "Some Album", 2018, "CD")
    assert rows(info) == [(1, 1, "First Song"), (2, 1, "Second Song")]


def test_disc_folders_and_vinyl_medium(cfg, tmp_path):
    files = {"Artist/Album/Vinyl 01/01 A.mp3": audio(tmp_path, "a.mp3"), "Artist/Album/Vinyl 02/01 B.mp3": audio(tmp_path, "b.mp3")}
    info, *_ = build(cfg, tmp_path, files)
    assert rows(info) == [(1, 1, "A"), (2, 1, "B")] and info.medium == "Vinyl"


def test_embedded_art_is_extracted_when_no_image_file(cfg, tmp_path):
    cover = tmp_path / "gen"
    cover.mkdir(exist_ok=True)
    (cover / "c.jpg").write_bytes(jpg(tmp_path))
    tagged = cover / "t.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=2", "-i", str(cover / "c.jpg"),
                    "-map", "0:a", "-map", "1:v", "-c:a", "libmp3lame", "-c:v", "copy", "-id3v2_version", "3", str(tagged)],
                   check=True)
    info, thumb, _, _, staging, _ = build(cfg, tmp_path, {"A/B/01 x.mp3": tagged.read_bytes()})
    assert info.art is None and info.embedded_art is True and thumb == staging / "thumb.jpg" and thumb.is_file()


def test_corrupt_cover_rejects_the_zip(cfg, tmp_path):
    files = {"A/B/01 x.mp3": audio(tmp_path, "a.mp3"), "A/B/cover.jpg": b"not an image at all"}
    with pytest.raises(ZipRejected, match="cover"):
        build(cfg, tmp_path, files)
    assert not (tmp_path / "stage" / "album").exists()


def test_one_bad_track_rejects_everything_and_names_it(cfg, tmp_path):
    files = {"A/B/01 Good.mp3": audio(tmp_path, "a.mp3"), "A/B/02 Bad.mp3": b"definitely not audio"}
    with pytest.raises(ZipRejected, match=r"02 Bad\.mp3"):
        build(cfg, tmp_path, files)
    assert not (tmp_path / "stage" / "album").exists()


def test_two_albums_rejected_by_tags_and_by_folders(cfg, tmp_path):
    tagged = {"x/1.mp3": audio(tmp_path, "a.mp3", album="One"), "x/2.mp3": audio(tmp_path, "b.mp3", album="Two")}
    with pytest.raises(ZipRejected, match="more than one album"):
        build(cfg, tmp_path, tagged)
    folders = {"A/One/01 x.mp3": audio(tmp_path, "c.mp3"), "A/Two/01 y.mp3": audio(tmp_path, "d.mp3")}
    with pytest.raises(ZipRejected, match="more than one album"):
        build(cfg, tmp_path / "second", folders)


def test_no_audio_rejected(cfg, tmp_path):
    with pytest.raises(ZipRejected, match="no audio"):
        build(cfg, tmp_path, {"A/B/cover.jpg": jpg(tmp_path)})


def test_audio_that_is_really_video_rejected(cfg, tmp_path):
    from conftest import make_video
    clip = make_video(tmp_path / "v.mp4").read_bytes()
    with pytest.raises(ZipRejected, match="not an audio"):
        build(cfg, tmp_path, {"A/B/01 clip.m4a": clip})


@pytest.mark.parametrize("stem,expected", [
    ("01 - Song", (None, 1, "Song")), ("01 Song", (None, 1, "Song")), ("1-01 Song", (1, 1, "Song")),
    ("2-10 - Song", (2, 10, "Song")), ("Song", (None, None, "Song")), ("01.Song", (None, 1, "Song")),
    ("Some Artist - Some Album - 07 - Title Here FLAC", (None, 7, "Title Here")),
    ("A - B - 03 - Title MP3-320", (None, 3, "Title")), ("Jay-Z", (None, None, "Jay-Z")),
    ("1999", (None, None, "1999"))])
def test_parse_track_name(stem, expected):
    assert parse_track_name(stem) == expected


@pytest.mark.parametrize("ext,codec,rate,expected", [
    (".flac", "flac", None, "FLAC"), (".m4a", "alac", None, "ALAC"), (".wav", "pcm_s16le", 1411000, "WAV"),
    (".opus", "opus", 96000, "Opus"), (".ogg", "vorbis", 160000, "OGG"), (".wma", "wmav2", 128000, "WMA"),
    (".mp3", "mp3", 320000, "MP3-320"), (".mp3", "mp3", 319000, "MP3-320"), (".mp3", "mp3", 245000, "MP3-VBR"),
    (".mp3", "mp3", None, "MP3-VBR"), (".m4a", "aac", 256000, "AAC-256"), (".m4a", "aac", None, "AAC")])
def test_quality_label(ext, codec, rate, expected):
    assert quality_label(ext, codec, rate) == expected
