"""Generic starter path locks for newly registered projects (stdlib-only).

A fresh project gets a small, conservative set of hard path locks so that
agents never edit credentials, security policy, or infrastructure without an
Owner unlock. Nothing here names a person, a machine, or a private project:
private zones are yours to add, from a file that never enters the repo.

Sources, in order (duplicates by pattern are dropped, first one wins):

  1. ``NYXUS_BOARD_LOCKED_PATHS`` environment variable: entries separated by
     newlines or semicolons;
  2. ``${XDG_CONFIG_HOME:-~/.config}/nyxus-board/locked-paths.list`` (or the
     path in ``NYXUS_BOARD_LOCKED_PATHS_FILE``): one entry per line, ``#``
     comments and blank lines ignored;
  3. the built-in ``GENERIC_DEFAULT_LOCKS`` below (skip them by setting
     ``NYXUS_BOARD_NO_BUILTIN_LOCKS=1``).

Entry format (sources 1 and 2)::

    [ZONE] pattern [# description]

``ZONE`` is optional (uppercase letters, digits, ``-`` or ``_``); without it
the entry is filed under ``PROTECTED``. ``SYSTEM`` entries always require a
flagship model tier, as everywhere else on the board.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_ZONE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")  # same rule as the engine
_ENV_SPLIT_RE = re.compile(r"[;\n]+")


@dataclass(frozen=True)
class DefaultLock:
    zone: str
    pattern: str
    description: str = ""
    requires_flagship: bool = False

    def as_params(self) -> dict[str, object]:
        return {
            "zone": self.zone,
            "pattern": self.pattern,
            "description": self.description,
            "requires_flagship": bool(self.requires_flagship or self.zone == "SYSTEM"),
        }


GENERIC_DEFAULT_LOCKS: tuple[DefaultLock, ...] = (
    DefaultLock("SECRETS", "secrets/**", "Secret material (keys, tokens, credentials)"),
    DefaultLock("SECRETS", "**/.env", "Environment files that usually hold credentials"),
    DefaultLock("SECRETS", "**/.env.*", "Per-environment credential files"),
    DefaultLock("SECRETS", "**/*.pem", "PEM certificates and private keys"),
    DefaultLock("SECRETS", "**/*.key", "Private key files"),
    DefaultLock("SECURITY", "security/**", "Security policy and hardening configuration"),
    DefaultLock("INFRA", "infra/**", "Infrastructure-as-code and deployment config", True),
    DefaultLock("PROTECTED", "protected/**", "Anything the Owner marks as hands-off"),
)


def locked_paths_file() -> Path:
    """Where the user's private locked-path list lives (it may not exist)."""
    override = os.environ.get("NYXUS_BOARD_LOCKED_PATHS_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    cfg = os.environ.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    return Path(cfg).expanduser() / "nyxus-board" / "locked-paths.list"


def parse_lock_line(raw: str) -> DefaultLock | None:
    """Parse one ``[ZONE] pattern [# description]`` entry; None for blanks/comments."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    description = ""
    if " #" in line:
        line, description = line.split(" #", 1)
        line, description = line.strip(), description.strip()
    parts = line.split(None, 1)
    if len(parts) == 2 and _ZONE_RE.fullmatch(parts[0]):
        zone, pattern = parts[0], parts[1].strip()
    else:
        zone, pattern = "PROTECTED", line
    if not pattern:
        return None
    return DefaultLock(zone, pattern, description, zone == "SYSTEM")


def _user_entries() -> list[DefaultLock]:
    out: list[DefaultLock] = []
    env_val = os.environ.get("NYXUS_BOARD_LOCKED_PATHS", "")
    for part in _ENV_SPLIT_RE.split(env_val) if env_val else ():
        entry = parse_lock_line(part)
        if entry is not None:
            out.append(entry)
    try:
        text = locked_paths_file().read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        entry = parse_lock_line(line)
        if entry is not None:
            out.append(entry)
    return out


def default_project_locks(*, include_builtin: bool | None = None) -> list[DefaultLock]:
    """Starter locks for a new project: user entries first, then the generic ones."""
    if include_builtin is None:
        flag = os.environ.get("NYXUS_BOARD_NO_BUILTIN_LOCKS", "").strip().lower()
        include_builtin = flag not in {"1", "true", "yes", "on"}
    seen: set[str] = set()
    result: list[DefaultLock] = []
    for entry in [*_user_entries(), *(GENERIC_DEFAULT_LOCKS if include_builtin else ())]:
        if entry.pattern in seen:
            continue
        seen.add(entry.pattern)
        result.append(entry)
    return result
