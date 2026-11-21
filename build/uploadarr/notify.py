"""Discord messages: a new-upload alert, a filed alert, and a ping when uploads wait too long.

Nothing here files anything, and a Discord failure never affects an upload or a filing.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .config import Config
from .db import connect, log_event, now_iso

if TYPE_CHECKING:
    from .filing import Entry, Plan
    from .media import QueueItem

log = logging.getLogger(__name__)
RENOTIFY_AFTER = timedelta(hours=24)
CHECK_EVERY_SECONDS = 3600
USER_AGENT = "uploadarr"

LIBRARY_NAMES = {"show": "Uploads Shows", "movie": "Uploads Movies", "video": "Uploads Videos",
                 "music": "Uploads Music", "audiobook": "Uploads Audiobooks", "book": "Uploads Books"}
COLORS = {"show": 0x3B82F6, "movie": 0xE5A00D, "video": 0x8B5CF6, "music": 0x22C55E,
          "audiobook": 0xEC4899, "book": 0x14B8A6}
DESCRIPTION_MAX = 350
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # Discord's upload limit
EMBEDS_PER_MESSAGE = 10  # Discord's limit, and each embed can carry one image


def spawn(fn: Callable, *args) -> threading.Thread:
    """Run an alert off the request thread, so a slow Discord never holds up a page."""
    thread = threading.Thread(target=fn, args=args, daemon=True)
    thread.start()
    return thread


def _post(url: str, content: str) -> None:
    request = urllib.request.Request(
        url, data=json.dumps({"content": content}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=15):
        pass


# --- new upload ----------------------------------------------------------------------------------

def notify_upload(cfg: Config, item: "QueueItem", post: Callable[[str, str], None] | None = None) -> bool:
    """Tell the admins an upload is waiting. Never raises. Returns True when sent."""
    if not cfg.discord_webhook_url:
        return False
    post = post or _post
    try:
        what = (f"album, {len(item.album.tracks)} tracks" if item.album else f"looks like {item.suggestion.type}")
        name = item.original_name if item.album else item.path.name
        text = f"New upload from {item.uploader}: {name} ({item.size / 1048576:.1f} MB, {what}). Review it in the queue."
        if item.problems:
            shown = "; ".join(p.message.rstrip(".") for p in item.problems[:3])
            more = f" (and {len(item.problems) - 3} more)" if len(item.problems) > 3 else ""
            text += f" {len(item.problems)} problem(s) found: {shown}{more}."
        post(cfg.discord_webhook_url, text)
        return True
    except Exception:
        log.exception("Discord upload alert failed")
        return False


# --- stale queue ---------------------------------------------------------------------------------

def check_queue(cfg: Config, conn: sqlite3.Connection, now: datetime | None = None,
                post: Callable[[str, str], None] | None = None) -> bool:
    """Ping at most once per RENOTIFY_AFTER. Returns True when a ping was sent."""
    if not cfg.discord_webhook_url:
        return False
    post = post or _post
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=cfg.queue_ping_days)).isoformat(timespec="seconds")
    pending = conn.execute("SELECT COUNT(*) FROM uploads WHERE state = 'queued'").fetchone()[0]
    aged = conn.execute("SELECT COUNT(*) FROM uploads WHERE state = 'queued' AND created_at <= ?",
                        (cutoff,)).fetchone()[0]
    if not aged:
        return False
    row = conn.execute("SELECT value FROM kv WHERE key = 'last_ping'").fetchone()
    if row and now - datetime.fromisoformat(row["value"]) < RENOTIFY_AFTER:
        return False
    post(cfg.discord_webhook_url,
         f"Uploadarr: {aged} of {pending} queued uploads have waited more than {cfg.queue_ping_days} days.")
    with conn:
        conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('last_ping', ?)",
                     (now.isoformat(timespec="seconds"),))
        log_event(conn, None, "ping", {"aged": aged, "pending": pending})
    return True


def start_worker(cfg: Config) -> threading.Thread:
    def loop() -> None:
        while True:
            try:
                conn = connect(cfg.db_path)
                try:
                    check_queue(cfg, conn)
                finally:
                    conn.close()
            except Exception:
                log.exception("Queue age check failed")
            time.sleep(CHECK_EVERY_SECONDS)

    thread = threading.Thread(target=loop, name="queue-ping", daemon=True)
    thread.start()
    return thread


# --- "added" alerts, laid out like Seerr's: title, description, fields, image, timestamp -----------

def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _episode_code(entry: "Entry") -> str:
    return f"S{entry.season:02d}E{entry.episode:02d}"


def _library_thumb(entry: "Entry") -> Path | None:
    """The poster or thumbnail as filed. The staged copy is already gone by the time alerts go out."""
    for op in entry.ops:
        if op.role == "thumbnail":
            return op.dst
    return None


def _embed(kind: str, title: str, description: str, entry: "Entry", now: datetime) -> dict:
    fields = [("Uploader", entry.item.uploader), ("Library", LIBRARY_NAMES[kind])]
    return {
        "title": _clip(title, 250),
        "description": _clip(description, DESCRIPTION_MAX) if description else "",
        "color": COLORS[kind],
        "fields": [{"name": name, "value": _clip(value, 200), "inline": True} for name, value in fields if value],
        "timestamp": now.isoformat(timespec="seconds"),
    }


def added_embeds(plan: "Plan", now: datetime | None = None) -> list[tuple[dict, Path | None]]:
    """One embed per filed upload, or one per show when a batch files several episodes of it."""
    now = now or datetime.now(timezone.utc)
    out: list[tuple[dict, Path | None]] = []
    episodes: dict[str, list["Entry"]] = {}
    for entry in plan.entries:
        if entry.cls.type == "show":
            episodes.setdefault(entry.show.name.casefold(), []).append(entry)
    done: set[str] = set()
    for entry in plan.entries:
        item, cls = entry.item, entry.cls
        plot = cls.plot or item.plot
        if cls.type == "show":
            key = entry.show.name.casefold()
            group = episodes[key]
            if len(group) > 1:
                if key in done:
                    continue
                done.add(key)
                lines = [f"{_episode_code(e)} · {e.cls.title}" for e in group]
                shown = lines[:8] + ([f"…and {len(lines) - 8} more"] if len(lines) > 8 else [])
                embed = _embed("show", f"Episodes Added: {entry.show.name} ({len(group)})", "\n".join(shown), entry, now)
                embed["description"] = "\n".join(shown)  # keep the line breaks _clip would flatten
                out.append((embed, _library_thumb(entry)))
                continue
            embed = _embed("show", f"Episode Added: {entry.show.name} {_episode_code(entry)} - {cls.title}",
                           plot, entry, now)
        elif cls.type == "movie":
            embed = _embed("movie", f"Movie Added: {cls.title} ({cls.year})", plot, entry, now)
        elif cls.type == "music" and item.kind == "album":
            embed = _embed("music", f"Album Added: {cls.artist} - {cls.album} ({len(cls.tracks)} tracks)", "", entry, now)
        elif cls.type == "music":
            embed = _embed("music", f"Music Added: {cls.artist} - {cls.title}", "", entry, now)
        elif cls.type == "audiobook":
            embed = _embed("audiobook", f"Audiobook Added: {cls.title} by {cls.author}", plot, entry, now)
        elif cls.type == "book":
            embed = _embed("book", f"Book Added: {cls.title} by {cls.author}", plot, entry, now)
        else:
            embed = _embed("video", f"Video Added: {cls.name or cls.title}", plot, entry, now)
        out.append((embed, _library_thumb(entry)))
    return out


def _post_message(url: str, embeds: list[dict], images: list[tuple[str, bytes]]) -> None:
    """POST embeds, uploading images as attachments that the embeds reference by name."""
    payload = json.dumps({"embeds": embeds}).encode("utf-8")
    boundary = uuid.uuid4().hex
    body = bytearray()

    def part(headers: str, data: bytes) -> None:
        body.extend(f"--{boundary}\r\n{headers}\r\n\r\n".encode() + data + b"\r\n")

    part('Content-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json', payload)
    for index, (name, data) in enumerate(images):
        part(f'Content-Disposition: form-data; name="files[{index}]"; filename="{name}"\r\n'
             "Content-Type: application/octet-stream", data)
    body.extend(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        url, data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=15):
        pass


def notify_added(cfg: Config, plan: "Plan",
                 post: Callable[[str, list[dict], list[tuple[str, bytes]]], None] | None = None,
                 now: datetime | None = None) -> bool:
    """Send an alert for what a plan just filed. Never raises. Returns True when everything was sent."""
    if not cfg.discord_added_webhook_url:
        return False
    post = post or _post_message
    try:
        built = added_embeds(plan, now)
        for start in range(0, len(built), EMBEDS_PER_MESSAGE):
            embeds, images = [], []
            for embed, thumb in built[start:start + EMBEDS_PER_MESSAGE]:
                data = None
                if thumb:
                    try:
                        if thumb.stat().st_size <= MAX_IMAGE_BYTES:
                            data = thumb.read_bytes()
                    except OSError:
                        pass
                if data:
                    name = f"image{len(images)}{thumb.suffix.lower()}"
                    images.append((name, data))
                    embed["image"] = {"url": f"attachment://{name}"}
                embeds.append(embed)
            post(cfg.discord_added_webhook_url, embeds, images)
        return True
    except Exception:
        log.exception("Discord added-alert failed")
        return False
