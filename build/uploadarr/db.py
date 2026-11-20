"""SQLite state: the upload queue, and what was filed where so a filing can be undone."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    item_id TEXT PRIMARY KEY,
    uploader TEXT NOT NULL,
    original_name TEXT NOT NULL,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    duration REAL,
    probe TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'filed', 'rejected')),
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS uploads_state ON uploads(state, uploader);
CREATE TABLE IF NOT EXISTS shows (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    folder TEXT NOT NULL UNIQUE,
    premiered TEXT,
    created_by_app INTEGER NOT NULL,
    manifest TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS filings (
    item_id TEXT PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('show', 'movie', 'video', 'music', 'audiobook', 'book')),
    source_path TEXT NOT NULL,
    dest_path TEXT NOT NULL,
    show_id INTEGER REFERENCES shows(id),
    season INTEGER,
    episode INTEGER,
    metadata TEXT NOT NULL,
    manifest TEXT NOT NULL,
    filed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS filings_show ON filings(show_id, season, episode);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    item_id TEXT,
    action TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def log_event(conn: sqlite3.Connection, item_id: str | None, action: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO events (at, item_id, action, detail) VALUES (?, ?, ?, ?)",
        (now_iso(), item_id, action, json.dumps(detail, ensure_ascii=False)),
    )
