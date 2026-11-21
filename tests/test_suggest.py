from uploadarr.suggest import suggest
from uploadarr.validate import Probe


def video(**tags):
    return Probe(kind="video", tags=tags)


def audio(**tags):
    return Probe(kind="audio", tags=tags)


def test_show_from_filename():
    s = suggest("Show.Name.S02E05.Some.Title.mkv", video())
    assert (s.type, s.show, s.season, s.episode) == ("show", "Show Name", 2, 5)
    assert s.title == "Some Title"


def test_movie_with_year():
    s = suggest("The Film (2019).mp4", video())
    assert (s.type, s.title, s.year) == ("movie", "The Film", 2019)


def test_untagged_clip_has_no_guessed_year():
    s = suggest("holiday clip.mov", video())
    assert (s.type, s.title, s.year) == ("movie", "holiday clip", None)


def test_audio_tags():
    s = suggest("x.mp3", audio(artist="A", album="B", title="T", track="3/12", date="2020-05-01"))
    assert (s.type, s.artist, s.album, s.title, s.track, s.year) == ("music", "A", "B", "T", 3, 2020)


def test_m4b_is_audiobook():
    s = suggest("Great Book.m4b", audio(artist="Writer", title="Great Book"))
    assert (s.type, s.author, s.title) == ("audiobook", "Writer", "Great Book")


def test_book_tags():
    s = suggest("file.epub", Probe(kind="book", tags={"title": "A Title", "author": "Au Thor", "date": "1999-01-01"}))
    assert (s.type, s.title, s.author, s.year) == ("book", "A Title", "Au Thor", 1999)


def test_tags_beat_filename():
    s = suggest("Whatever (1999).mp3", audio(title="Real Title", artist="Real"))
    assert s.title == "Real Title"


def test_artist_dash_title_filename():
    s = suggest("Artist - Song.mp3", audio())
    assert (s.artist, s.title) == ("Artist", "Song")
    assert suggest("Jay-Z.mp3", audio()).artist == ""


def test_nothing_found_stays_blank():
    s = suggest("x.flac", audio())
    assert (s.artist, s.album, s.author) == ("", "", "")
    assert s.track is None and s.year is None
