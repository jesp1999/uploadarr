"""How much disk space uploads really take: what is on disk now, not what was sent.

A zip expands, so it is measured after extraction. Space is counted in allocated blocks, and a file with two
names (a hard link) is counted once, so a filed item is not charged to both staging and the library.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Usage:
    total: int = 0
    queued: int = 0
    filed: int = 0
    by_user: dict[str, int] = field(default_factory=dict)


def _disk_size(path: Path, seen: set[tuple[int, int]]) -> int:
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            st = current.lstat()
            if current.is_dir() and not current.is_symlink():
                stack.extend(current.iterdir())
                continue
        except OSError:
            continue
        key = (st.st_dev, st.st_ino)
        if key in seen:
            continue
        seen.add(key)
        total += st.st_blocks * 512
    return total


def disk_usage(conn) -> Usage:
    usage, seen = Usage(), set()
    queued = conn.execute("SELECT uploader, path FROM uploads WHERE state = 'queued'").fetchall()
    filed = conn.execute("SELECT u.uploader, f.dest_path FROM filings f JOIN uploads u ON u.item_id = f.item_id").fetchall()
    for row, state in [(r, "queued") for r in queued] + [(r, "filed") for r in filed]:
        target = Path(row[1]).parent if state == "queued" else Path(row[1])
        size = _disk_size(target, seen)
        setattr(usage, state, getattr(usage, state) + size)
        usage.total += size
        usage.by_user[row[0]] = usage.by_user.get(row[0], 0) + size
    usage.by_user = dict(sorted(usage.by_user.items(), key=lambda kv: -kv[1]))
    return usage


def human(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
