"""Problems an accepted upload may have: missing tags, no cover, bad numbering. None of them blocks an upload.

Warnings are probably worth fixing; info items are worth knowing. The thresholds are in one place, below.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .bundles import AlbumInfo
from .validate import Probe

SHORT_AUDIO_SECONDS = 10
SHORT_VIDEO_SECONDS = 5
LOW_RESOLUTION_HEIGHT = 360
LOW_BITRATE = 112_000  # bits per second, for lossy music only
MAX_LISTED = 5
MAX_GAP_CHECK = 200  # a "track 4000" is a typo, not a missing run of tracks

LOSSY = ("mp3", "aac", "vorbis", "wmav1", "wmav2")
GARBLED = re.compile("Ã[\u0080-¿]|â€|Â[ -¿]|�")
PLACEHOLDER = re.compile(r"^(?:track|audio\s*track|untitled|unknown|no title|title)[\s_-]*0*\d*$", re.I)
TOOL_LEFTOVER = re.compile(r"^microsoft word\s*-|\.(?:docx?|pdf|indd|rtf|txt)$", re.I)
YEAR = re.compile(r"(\d{4})")


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    severity: str = "warning"  # warning | info

    def to_json(self) -> dict:
        return {"code": self.code, "message": self.message, "severity": self.severity}

    @classmethod
    def from_json(cls, data: dict) -> "Problem":
        return cls(data["code"], data["message"], data.get("severity", "warning"))


def _names(names: list[str], limit: int = MAX_LISTED) -> str:
    shown = ", ".join(names[:limit])
    return f"{shown} and {len(names) - limit} more" if len(names) > limit else shown


def _ordered(found: list[Problem]) -> list[Problem]:
    return sorted(found, key=lambda p: p.severity != "warning")  # warnings first, otherwise as found


def _tag(tags: dict[str, str], *names: str) -> str:
    for name in names:
        value = (tags.get(name) or "").strip()
        if value:
            return value
    return ""


def _garbled_fields(tags: dict[str, str]) -> list[str]:
    return [key for key, value in tags.items() if GARBLED.search(value)]


def _bad_values(tags: dict[str, str]) -> list[str]:
    bad = []
    track = _tag(tags, "track", "tracknumber")
    if track:
        m = re.match(r"\s*(\d+)", track)
        if not m or int(m[1]) < 1:
            bad.append(f"track number {track!r}")
    date = _tag(tags, "date", "year", "originaldate")
    if date:
        m = YEAR.search(date)
        if not m or not 1800 <= int(m[1]) <= 2999:
            bad.append(f"year {date!r}")
    return bad


# --- single files ------------------------------------------------------------------------------

def check_file(filename: str, probe: Probe, has_thumb: bool) -> list[Problem]:
    ext = Path(filename).suffix.lower()
    if probe.kind == "video":
        return _ordered(_video(probe, has_thumb))
    if probe.kind == "book":
        return _ordered(_book(ext, probe, has_thumb))
    return _ordered(_audiobook(probe) if ext == ".m4b" else _music(probe))


def _music(probe: Probe) -> list[Problem]:
    tags, found = probe.tags, []
    missing = [name for name, value in (("title", _tag(tags, "title")),
                                        ("artist", _tag(tags, "artist", "album_artist", "albumartist")),
                                        ("album", _tag(tags, "album"))) if not value]
    if missing:
        found.append(Problem("missing_tags", f"Missing tags: {', '.join(missing)}."))
    extras = [name for name, value in (("track number", _tag(tags, "track", "tracknumber")),
                                       ("year", _tag(tags, "date", "year", "originaldate"))) if not value]
    if extras:
        found.append(Problem("untagged_extras", f"Not tagged: {', '.join(extras)}.", "info"))
    if not probe.has_cover:
        found.append(Problem("no_cover", "No cover art is embedded in the file."))
    found += _text_problems(tags)
    if probe.duration is not None and probe.duration < SHORT_AUDIO_SECONDS:
        found.append(Problem("too_short", f"Very short ({probe.duration:.0f} s).", "info"))
    if probe.codec in LOSSY or probe.codec.startswith("wma"):
        if probe.bit_rate and probe.bit_rate < LOW_BITRATE:
            found.append(Problem("low_bitrate", f"Low bitrate ({round(probe.bit_rate / 1000)} kbps).", "info"))
    return found


def _text_problems(tags: dict[str, str]) -> list[Problem]:
    found = []
    garbled = _garbled_fields(tags)
    if garbled:
        found.append(Problem("garbled_tags", f"Some tag text looks garbled (wrong text encoding): {', '.join(garbled)}."))
    title = _tag(tags, "title")
    if title and (PLACEHOLDER.match(title) or TOOL_LEFTOVER.search(title)):
        found.append(Problem("placeholder_title", f"The title looks like a placeholder: {title!r}."))
    bad = _bad_values(tags)
    if bad:
        found.append(Problem("bad_values", f"Invalid tag value: {', '.join(bad)}."))
    return found


def _audiobook(probe: Probe) -> list[Problem]:
    tags, found = probe.tags, []
    missing = [name for name, value in (("title", _tag(tags, "title", "album")),
                                        ("author", _tag(tags, "artist", "album_artist", "author"))) if not value]
    if missing:
        found.append(Problem("missing_tags", f"Missing tags: {', '.join(missing)}."))
    if probe.chapters == 0:
        found.append(Problem("no_chapters", "The file has no chapters, so players cannot jump between them."))
    if not probe.has_cover:
        found.append(Problem("no_cover", "No cover art is embedded in the file."))
    return found + _text_problems(tags)


def _video(probe: Probe, has_thumb: bool) -> list[Problem]:
    found = []
    if not probe.has_audio:
        found.append(Problem("no_audio", "The video has no audio track."))
    if not has_thumb:
        found.append(Problem("no_preview", "A preview image could not be made from the video.", "info"))
    if probe.height and probe.height < LOW_RESOLUTION_HEIGHT:
        found.append(Problem("low_resolution", f"Low resolution ({probe.width}x{probe.height}).", "info"))
    if probe.duration is not None and probe.duration < SHORT_VIDEO_SECONDS:
        found.append(Problem("too_short", f"Very short ({probe.duration:.0f} s).", "info"))
    return found


def _book(ext: str, probe: Probe, has_thumb: bool) -> list[Problem]:
    if ext in (".mobi", ".azw3"):
        return []  # no cover extraction and no readable metadata for these, so there is nothing to check
    found = []
    if not has_thumb:
        found.append(Problem("no_cover", "No cover image could be found in the book."))
    if ext == ".cbz":
        return found  # comics rarely carry a title or author
    tags = probe.tags
    missing = [name for name, value in (("title", _tag(tags, "title")), ("author", _tag(tags, "author"))) if not value]
    if missing:
        found.append(Problem("missing_book_tags", f"The file does not say its {', '.join(missing)}."))
    title = _tag(tags, "title")
    if title and (PLACEHOLDER.match(title) or TOOL_LEFTOVER.search(title)):
        found.append(Problem("placeholder_title", f"The title looks like a leftover or placeholder: {title!r}."))
    garbled = _garbled_fields(tags)
    if garbled:
        found.append(Problem("garbled_tags", f"Some text looks garbled (wrong text encoding): {', '.join(garbled)}."))
    return found


# --- albums --------------------------------------------------------------------------------------

def check_album(info: AlbumInfo, probes: dict[str, Probe], has_cover: bool) -> list[Problem]:
    found: list[Problem] = []
    name = lambda t: Path(t.rel).name
    missing = [label for label, value in (("album artist", info.album_artist), ("album title", info.album)) if not value]
    if missing:
        found.append(Problem("missing_album_fields",
                             f"Could not work out the {', '.join(missing)} from the tags or folder names."))
    if not has_cover:
        found.append(Problem("no_cover", "No cover image was found in the zip or in the tracks' tags."))

    numbered = [t for t in info.tracks if t.track is not None]
    unnumbered = [name(t) for t in info.tracks if t.track is None]
    if unnumbered:
        found.append(Problem("missing_track_numbers", f"Tracks without a track number: {_names(unnumbered)}."))
    counts = Counter((t.disc or 1, t.track) for t in numbered)
    dupes = [f"disc {d} track {n}" for (d, n), c in sorted(counts.items()) if c > 1]
    if dupes:
        found.append(Problem("duplicate_tracks", f"Track number used more than once: {_names(dupes)}."))
    discs = sorted({t.disc or 1 for t in numbered})
    gaps = []
    for disc in discs:
        have = {t.track for t in numbered if (t.disc or 1) == disc}
        top = max(have)
        holes = [n for n in range(1, top + 1) if n not in have] if top <= MAX_GAP_CHECK else []
        if holes:
            label = f"Disc {disc} is missing" if len(discs) > 1 else "Missing"
            gaps.append(f"{label} {', '.join(map(str, holes))}")
    if gaps:
        found.append(Problem("track_gaps", "Track numbering has gaps. " + "; ".join(gaps) + "."))

    garbled = [name(t) for t in info.tracks if _garbled_fields(probes[t.rel].tags)]
    if garbled:
        found.append(Problem("garbled_tags", f"Tag text looks garbled (wrong text encoding) in: {_names(garbled)}."))
    placeholders = [name(t) for t in info.tracks if PLACEHOLDER.match(_tag(probes[t.rel].tags, "title"))]
    if placeholders:
        found.append(Problem("placeholder_title", f"Placeholder titles in the tags of: {_names(placeholders)}."))

    if info.skipped:
        found.append(Problem("skipped_files", f"{len(info.skipped)} file(s) were not imported (only audio and images "
                                              f"are): {_names(info.skipped)}.", "info"))
    if info.year is None:
        found.append(Problem("no_year", "No year was found.", "info"))
    qualities = sorted({t.quality for t in info.tracks if t.quality})
    if len(qualities) > 1:
        found.append(Problem("mixed_quality", f"The tracks are a mix of formats or qualities: {', '.join(qualities)}.", "info"))
    untitled = [t for t in info.tracks if not _tag(probes[t.rel].tags, "title")]
    if untitled:
        found.append(Problem("untitled_tracks", f"{len(untitled)} track(s) have no title tag; the titles came from "
                                                "the filenames.", "info"))
    short = [name(t) for t in info.tracks if (probes[t.rel].duration or SHORT_AUDIO_SECONDS) < SHORT_AUDIO_SECONDS]
    if short:
        found.append(Problem("too_short", f"Very short tracks: {_names(short)}.", "info"))
    low = [name(t) for t in info.tracks if probes[t.rel].codec in LOSSY and probes[t.rel].bit_rate
           and probes[t.rel].bit_rate < LOW_BITRATE]
    if low:
        found.append(Problem("low_bitrate", f"Low bitrate in: {_names(low)}.", "info"))
    return _ordered(found)
