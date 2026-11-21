"""Environment-driven settings. Dry-run is on unless explicitly disabled."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

GIB = 2**30
MEDIA = "/media"


def _flag(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    staging_dir: Path
    shows_dir: Path
    movies_dir: Path
    videos_dir: Path
    music_dir: Path
    books_dir: Path
    audiobooks_dir: Path
    db_path: Path
    dry_run: bool = True
    auth_disabled: bool = False
    dev_user: str = "dev"
    trusted_proxies: tuple[str, ...] = ()
    user_group: str = "users"
    admin_group: str = "admins"
    trusted_group: str = "trusted"
    max_zip_entries: int = 500
    max_zip_unpacked_bytes: int = 10 * GIB
    max_upload_bytes: int = 20 * GIB
    min_free_bytes: int = 100 * GIB
    discord_webhook_url: str = ""  # new-upload alerts and the stale-queue ping
    discord_added_webhook_url: str = ""  # "filed" alerts; never falls back to the other webhook
    queue_ping_days: int = 7
    music_naming: str = "short"  # short: NN - Title.ext | lidarr: Artist - Album - NN - Title Quality.ext

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ) if env is None else env

        def path(key: str, folder: str) -> Path:
            return Path(env.get(key, f"{MEDIA}/{folder}"))

        naming = env.get("MUSIC_NAMING", "short").strip().lower()
        if naming not in ("short", "lidarr"):
            raise ValueError(f"MUSIC_NAMING must be 'short' or 'lidarr', not {naming!r}")
        proxies = tuple(p.strip() for p in env.get("TRUSTED_PROXIES", "").split(",") if p.strip())
        return cls(
            staging_dir=path("STAGING_DIR", "Uploads_Staging"),
            shows_dir=path("SHOWS_DIR", "Uploads_Shows"),
            movies_dir=path("MOVIES_DIR", "Uploads_Movies"),
            videos_dir=path("VIDEOS_DIR", "Uploads_Videos"),
            music_dir=path("MUSIC_DIR", "Uploads_Music"),
            books_dir=path("BOOKS_DIR", "Uploads_Books"),
            audiobooks_dir=path("AUDIOBOOKS_DIR", "Uploads_Audiobooks"),
            db_path=Path(env.get("DB_PATH", "/data/uploadarr.sqlite3")),
            dry_run=_flag(env.get("DRY_RUN"), True),
            auth_disabled=_flag(env.get("AUTH_DISABLED"), False),
            dev_user=env.get("DEV_USER", "dev"),
            trusted_proxies=proxies,
            user_group=env.get("USER_GROUP", "users"),
            admin_group=env.get("ADMIN_GROUP", "admins"),
            trusted_group=env.get("TRUSTED_GROUP", "trusted"),
            max_zip_entries=int(env.get("MAX_ZIP_ENTRIES", 500)),
            max_zip_unpacked_bytes=int(env.get("MAX_ZIP_UNPACKED_BYTES", 10 * GIB)),
            max_upload_bytes=int(env.get("MAX_UPLOAD_BYTES", 20 * GIB)),
            min_free_bytes=int(env.get("MIN_FREE_BYTES", 100 * GIB)),
            discord_webhook_url=env.get("DISCORD_WEBHOOK_URL", ""),
            discord_added_webhook_url=env.get("DISCORD_ADDED_WEBHOOK_URL", ""),
            queue_ping_days=int(env.get("QUEUE_PING_DAYS", "7")),
            music_naming=naming,
        )
