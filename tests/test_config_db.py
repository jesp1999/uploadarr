import sqlite3
from pathlib import Path

import pytest

from uploadarr.config import Config
from uploadarr.db import connect


def test_from_env_defaults():
    cfg = Config.from_env({})
    assert cfg.dry_run is True
    assert cfg.max_upload_bytes == 20 * 2**30
    assert cfg.min_free_bytes == 100 * 2**30
    assert cfg.shows_dir == Path("/media/Uploads_Shows")
    assert cfg.staging_dir == Path("/media/Uploads_Staging")
    assert cfg.audiobooks_dir == Path("/media/Uploads_Audiobooks")


def test_from_env_overrides():
    cfg = Config.from_env({"DRY_RUN": "0", "TRUSTED_PROXIES": "192.0.2.5/32,10.0.0.0/8"})
    assert cfg.dry_run is False
    assert cfg.trusted_proxies == ("192.0.2.5/32", "10.0.0.0/8")


def test_connect_creates_schema(tmp_path):
    conn = connect(tmp_path / "t.sqlite3")
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"uploads", "filings", "shows", "events", "kv"} <= names
    row = ("i", "book", "s", "d", None, None, None, "{}", "{}", "now")
    sql = ("INSERT INTO filings (item_id, type, source_path, dest_path, show_id, season, episode,"
           " metadata, manifest, filed_at) VALUES (?,?,?,?,?,?,?,?,?,?)")
    conn.execute(sql, row)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("j", "podcast", *row[2:]))


def test_zip_defaults_and_overrides():
    cfg = Config.from_env({})
    assert (cfg.trusted_group, cfg.max_zip_entries, cfg.max_zip_unpacked_bytes) == ("trusted", 500, 10 * 2**30)
    cfg = Config.from_env({"TRUSTED_GROUP": "uploaders", "MAX_ZIP_ENTRIES": "9", "MAX_ZIP_UNPACKED_BYTES": "1000"})
    assert (cfg.trusted_group, cfg.max_zip_entries, cfg.max_zip_unpacked_bytes) == ("uploaders", 9, 1000)


def test_music_naming_setting():
    assert Config.from_env({}).music_naming == "short"
    assert Config.from_env({"MUSIC_NAMING": "Lidarr"}).music_naming == "lidarr"
    with pytest.raises(ValueError, match="MUSIC_NAMING"):
        Config.from_env({"MUSIC_NAMING": "weird"})
