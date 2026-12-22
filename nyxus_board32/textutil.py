"""Small text and time helpers shared by the panels."""

from __future__ import annotations

import time
import unicodedata
from datetime import datetime
from functools import lru_cache

_DROP = {"Mn", "Me", "Cf", "Cc", "Cs", "Co", "Cn"}
_ZWJ = "\u200d"


@lru_cache(maxsize=4096)
def cell_width(ch: str) -> int:
    """Columns a terminal gives one character: 0, 1 or 2."""
    o = ord(ch)
    if 0x20 <= o < 0x7F:
        return 1
    # Private-use glyphs (Nerd Font icons) are one column in the grid.
    if unicodedata.category(ch) in _DROP - {"Co"}:
        return 0
    if 0x1160 <= o <= 0x11FF or 0xD7B0 <= o <= 0xD7FF:
        return 0    # Hangul vowels and finals join the syllable before them
    if unicodedata.east_asian_width(ch) in ("W", "F") or 0x1F1E6 <= o <= 0x1F1FF or o in (0x2E3A, 0x2E3B):
        return 2    # CJK, emoji, flag letters, the two- and three-em dash
    return 1


@lru_cache(maxsize=4096)
def glyph(ch: str) -> str:
    """What a one-column cell may print for ch: ch itself, or a stand-in.

    The board counts one cell per character. A character the terminal draws
    two columns wide (or none) would push the rest of its row sideways and
    tear the borders, whatever panel it came from.
    """
    if len(ch) != 1:
        ch = ch[:1] or " "
    w = cell_width(ch)
    return ch if w == 1 else "·" if w else " "


def clean(s: object, limit: int = 600) -> str:
    """One tidy line of single-width text from arbitrary board content.

    Feed bodies are markdown written by agents: newlines, **bold**, emoji.
    A cell grid cannot survive a double-width or zero-width character, so
    anything that is not exactly one column wide is dropped or replaced.
    An emoji built from several characters becomes one dot, not a row of them.
    """
    if s is None:
        return ""
    out = []
    joined = flag = False
    for ch in unicodedata.normalize("NFC", str(s)[:limit]):
        after_zwj, joined = joined, ch == _ZWJ
        second_flag, flag = flag, not flag and 0x1F1E6 <= ord(ch) <= 0x1F1FF
        if ch in "\n\r\t":
            out.append(" ")
            continue
        if ch in "*`":
            continue
        o = ord(ch)
        if unicodedata.category(ch) in _DROP or cell_width(ch) == 0:
            continue
        if o >= 0x1F000 or cell_width(ch) == 2:
            if not (0x1F3FB <= o <= 0x1F3FF or (second_flag and 0x1F1E6 <= o <= 0x1F1FF)
                    or (after_zwj and out and out[-1] == "·")):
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
