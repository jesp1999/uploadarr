import subprocess
from pathlib import Path

import pytest

from uploadarr.config import Config
from uploadarr.db import connect


@pytest.fixture
def cfg(tmp_path):
    roots = {name: tmp_path / folder for name, folder in {
        "staging_dir": "Uploads_Staging", "shows_dir": "Uploads_Shows", "movies_dir": "Uploads_Movies",
        "videos_dir": "Uploads_Videos", "music_dir": "Uploads_Music", "books_dir": "Uploads_Books",
        "audiobooks_dir": "Uploads_Audiobooks"}.items()}
    for path in roots.values():
        path.mkdir()
    return Config(db_path=tmp_path / "data" / "uploadarr.sqlite3", dry_run=False, auth_disabled=True,
                  min_free_bytes=0, **roots)


@pytest.fixture
def conn(cfg):
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    c = connect(cfg.db_path)
    yield c
    c.close()


def _run(cmd):
    subprocess.run(cmd, check=True, capture_output=True)


def make_video(path: Path, seconds: int = 2) -> Path:
    _run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=10:duration={seconds}",
          "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-shortest",
          "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)])
    return path


def make_audio(path: Path, seconds: int = 2, tags: dict | None = None) -> Path:
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    for key, value in (tags or {}).items():
        cmd += ["-metadata", f"{key}={value}"]
    _run(cmd + [str(path)])
    return path


@pytest.fixture
def video(tmp_path):
    return make_video(tmp_path / "sample.mp4")


def queue_upload(cfg, conn, path: Path, user: str = "alice", name: str | None = None):
    """Run a real file through ingestion and return its QueueItem."""
    import io

    from uploadarr.media import ingest
    data = Path(path).read_bytes()
    return ingest(cfg, conn, user, name or Path(path).name, io.BytesIO(data), len(data))
