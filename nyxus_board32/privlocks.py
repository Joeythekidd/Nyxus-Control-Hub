"""Config-driven private path-lock list (stdlib-only).

Private lock words/substrings are supplied by the user — never hardcoded in
the repository — via:

  1. ``NYXUS_BOARD32_LOCKED_WORDS`` environment variable (entries separated by
     commas, colons, or newlines);
  2. ``${XDG_CONFIG_HOME:-$HOME/.config}/nyxus-board-32/locked-words.list``
     (or the path in ``NYXUS_BOARD32_LOCKED_WORDS_FILE`` if set), one
     word/substring per line, ignoring blank lines and ``#`` comments.

When neither is set, ``locked_words()`` returns an empty tuple.
"""

from __future__ import annotations

import os
import re

_SPLIT_RE = re.compile(r"[,:\n]+")


def locked_words_path() -> str:
    """Return the path to the user's private locked-words list file."""
    override = os.environ.get("NYXUS_BOARD32_LOCKED_WORDS_FILE")
    if override:
        return os.path.expanduser(override)
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(cfg, "nyxus-board-32", "locked-words.list")


def locked_words() -> tuple[str, ...]:
    """Load lowercase non-empty locked words from env and config file.

    Preserves order and deduplicates entries. Returns ``()`` when nothing is
    configured.
    """
    words: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        w = raw.strip().lower()
        if w and w not in seen:
            seen.add(w)
            words.append(w)

    env_val = os.environ.get("NYXUS_BOARD32_LOCKED_WORDS", "")
    if env_val:
        for part in _SPLIT_RE.split(env_val):
            add(part)

    path = locked_words_path()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                add(s)
    except OSError:
        pass

    return tuple(words)


def locked_vault_names() -> tuple[str, ...]:
    """Private vault folder names excluded from agent jails (same list)."""
    return locked_words()


def _match_in(text: str, words: tuple[str, ...]) -> str | None:
    if not text or not words:
        return None
    low = str(text).lower()
    for word in words:
        if word in low:
            return word
    return None


def matched_lock_word(text: str) -> str | None:
    """Return the first matching lock word (case-insensitive) or None."""
    return _match_in(text, locked_words())


def is_locked_text(text: str) -> bool:
    """Case-insensitive substring check against the configured lock words."""
    return matched_lock_word(text) is not None


def is_locked_path(path: str, limit: int = 40) -> bool:
    """Check ``path`` and its symlink resolution against configured lock words.

    Stops immediately if ``path`` itself or any symlink target matches a lock
    word, without ``stat``-ing or entering the locked destination.
    """
    if not path:
        return False
    words = locked_words()
    if not words:
        return False
    raw = str(path)
    if _match_in(raw, words) is not None:
        return True

    todo = [c for c in os.path.abspath(raw).split(os.sep) if c][::-1]
    cur, hops = os.sep, 0
    while todo:
        c = todo.pop()
        if c == ".":
            continue
        if c == "..":
            cur = os.path.dirname(cur)
            continue
        nxt = os.path.join(cur, c)
        if _match_in(nxt, words) is not None:
            return True
        try:
            target = os.readlink(nxt)
        except OSError:
            cur = nxt
            continue
        hops += 1
        if _match_in(target, words) is not None:
            return True
        if hops > limit:
            return False
        if target.startswith(os.sep):
            cur = os.sep
        todo.extend([x for x in target.split(os.sep) if x][::-1])

    if _match_in(cur, words) is not None:
        return True
    try:
        real = os.path.realpath(cur)
    except OSError:
        return False
    return _match_in(real, words) is not None
