"""Suggest a type and metadata for an upload from its tags and filename. Blank means nothing found."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .validate import Probe

EPISODE = re.compile(r"[Ss](\d{1,4})[Ee](\d{1,4})")
YEAR_PAREN = re.compile(r"\((\d{4})\)")
YEAR_TAG = re.compile(r"\b(1[89]\d{2}|2\d{3})\b")
DASH_SPLIT = re.compile(r"\s[-–—]\s")
TRACK = re.compile(r"\d+")


@dataclass
class Suggestion:
    type: str = "video"
    title: str = ""
    year: int | None = None
    show: str = ""
    season: int | None = None
    episode: int | None = None
    artist: str = ""
    album: str = ""
    track: int | None = None
    author: str = ""
    plot: str = ""


def _clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("_", " ")
    if text.count(".") > 1 and " " not in text:
        text = text.replace(".", " ")
    return re.sub(r"\s+", " ", text).strip(" -.")


def _year(value: str | None) -> int | None:
    match = YEAR_TAG.search(value or "")
    return int(match[1]) if match else None


def _track(value: str | None) -> int | None:
    match = TRACK.match((value or "").strip())
    return int(match[0]) if match and int(match[0]) >= 1 else None


def suggest(filename: str, probe: Probe) -> Suggestion:
    path = Path(filename)
    stem, ext = path.stem, path.suffix.lower()
    tags = probe.tags
    s = Suggestion(plot=tags.get("description") or tags.get("comment") or "")
    episode = EPISODE.search(stem)
    paren_year = YEAR_PAREN.search(stem)
    name_title = _clean(YEAR_PAREN.sub("", stem))

    if probe.kind == "book":
        s.type = "book"
        s.title = tags.get("title") or name_title
        s.author = tags.get("author", "")
        s.year = _year(tags.get("date"))
        return s

    if probe.kind == "audio":
        s.type = "audiobook" if ext == ".m4b" else "music"
        s.title = tags.get("title", "")
        artist = tags.get("artist") or tags.get("album_artist") or ""
        if s.type == "audiobook":
            s.author = artist
            s.title = s.title or name_title
        else:
            s.artist = artist
            s.album = tags.get("album", "")
            s.track = _track(tags.get("track"))
            if not s.title:
                parts = DASH_SPLIT.split(_clean(stem), maxsplit=1)
                if len(parts) == 2 and all(p.strip() for p in parts):
                    if not s.artist:
                        s.artist = parts[0].strip()
                    s.title = parts[1].strip() if parts[0].strip().casefold() == s.artist.casefold() else _clean(stem)
                else:
                    s.title = name_title
        s.year = _year(tags.get("date"))
        return s

    # video
    if episode or tags.get("show"):
        s.type = "show"
        s.season = int(episode[1]) if episode else _track(tags.get("season_number"))
        s.episode = int(episode[2]) if episode else _track(tags.get("episode_sort"))
        s.show = tags.get("show") or _clean(stem[:episode.start()]) if episode else tags.get("show", "")
        s.title = tags.get("title") or _clean(stem[episode.end():] if episode else stem)
    else:
        s.type = "movie"
        s.title = tags.get("title") or name_title
    s.year = int(paren_year[1]) if paren_year else _year(tags.get("date"))
    return s
