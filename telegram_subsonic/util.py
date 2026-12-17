from __future__ import annotations

import re
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_range(header: str | None, size: int):
    """Parse one HTTP byte range.

    Returns (start, end) inclusive, or None for an invalid/unsatisfiable
    range. No header means the whole file.
    """
    if size <= 0:
        return None
    if not header:
        return 0, size - 1
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):  # bytes=-N : last N bytes
        n = int(m.group(2))
        if n <= 0:
            return None
        return max(0, size - n), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


_BAD_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')


def safe_filename(name: str, fallback: str = "track") -> str:
    """Make a Telegram file name safe to put in a download header/path."""
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _BAD_FILENAME.sub("_", name).strip(" .")
    if name in ("", ".", ".."):
        name = fallback
    # Keep names comfortably below filesystem/header limits.
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 10:
            name = stem[: 180 - len(ext) - 1].rstrip(" .") + "." + ext
        else:
            name = name[:180].rstrip(" .")
    return name or fallback


def like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
