"""Small text and time helpers shared by the panels."""

from __future__ import annotations

import time
import unicodedata
from datetime import datetime

_DROP = {"Mn", "Me", "Cf", "Cc", "Cs", "Co", "Cn"}


def clean(s: object, limit: int = 600) -> str:
    """One tidy line of single-width text from arbitrary board content.

    Feed bodies are markdown written by agents: newlines, **bold**, emoji.
    A cell grid cannot survive a double-width or zero-width character, so
    anything that is not exactly one column wide is dropped or replaced.
    """
    if s is None:
        return ""
    out = []
    for ch in str(s)[:limit]:
        if ch in "\n\r\t":
            out.append(" ")
            continue
        if ch in "*`":
            continue
        o = ord(ch)
        if o < 32 or o == 127 or unicodedata.category(ch) in _DROP:
            continue
        if o >= 0x1F000 or unicodedata.east_asian_width(ch) in ("W", "F"):
            out.append("·")
            continue
        out.append(ch)
    return " ".join("".join(out).split())


def fit(s: str, w: int) -> str:
    """Truncate to w columns with an ellipsis."""
    if w <= 0:
        return ""
    if len(s) <= w:
        return s
    if w == 1:
        return "…"
    return s[: w - 1].rstrip() + "…"


def fit_path(s: str, w: int) -> str:
    """Truncate a path to w columns keeping its end, where the name that matters is."""
    if w <= 0:
        return ""
    if len(s) <= w:
        return s
    if w == 1:
        return "…"
    tail = s[-(w - 1):]
    cut = tail.find("/")
    return "…" + (tail[cut:] if 0 <= cut < len(tail) - 1 and cut < (w - 1) // 2 else tail)


def parse_ts(s: object) -> float | None:
    """ISO-8601 timestamp from the board → epoch seconds."""
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def countdown(secs: float) -> str:
    """49:12, or 1:02:33 past the hour. Never negative."""
    s = max(0, int(secs))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def ago(secs: float) -> str:
    """Compact age: 12s, 4m, 2h 05m, 3d."""
    s = max(0, int(secs))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 86400}d"


def clock(epoch: float | None, seconds: bool = False) -> str:
    """Local wall time, 12-hour: 1:52 PM."""
    if epoch is None:
        return "—"
    t = time.localtime(epoch)
    hour = t.tm_hour % 12 or 12
    suffix = "AM" if t.tm_hour < 12 else "PM"
    if seconds:
        return f"{hour}:{t.tm_min:02d}:{t.tm_sec:02d} {suffix}"
    return f"{hour}:{t.tm_min:02d} {suffix}"
