"""Path-lock engine, glob matching, deletion guard, and ticket boundary checks."""

from __future__ import annotations

import os
import posixpath
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from .errors import ValidationError


def normalize_path(raw: str, *, repo_path: str | None = None) -> str:
    """Normalize a repo-relative or absolute/tilde path into POSIX form."""
    text = raw.strip().replace("\\", "/")
    if not text:
        raise ValidationError("Path cannot be empty.")

    if text.startswith("~"):
        expanded = str(Path(text).expanduser())
        return posixpath.normpath(expanded.replace("\\", "/"))

    if text.startswith("/"):
        norm_abs = posixpath.normpath(text)
        if repo_path:
            repo_abs = posixpath.normpath(str(Path(repo_path).expanduser().resolve()).replace("\\", "/"))
            if norm_abs == repo_abs:
                return "."
            if norm_abs.startswith(repo_abs + "/"):
                return norm_abs[len(repo_abs) + 1 :]
        return norm_abs

    norm = posixpath.normpath(text)
    if norm == ".":
        return "."
    if norm.startswith("../") or norm == "..":
        if repo_path:
            joined = posixpath.normpath(
                posixpath.join(str(Path(repo_path).expanduser().resolve()).replace("\\", "/"), norm)
            )
            return joined
        raise ValidationError(f"Path traversal outside repository is not allowed: {raw!r}")
    # normpath has already dropped any "./" prefix. Never lstrip("./") here: that
    # strips every leading "." too, turning ".env" into "env" and ".github/x" into
    # "github/x", so dotfile locks (**/.env, .ssh/**) and dot-dir write globs
    # (.github/workflows/**) silently stopped matching.
    return norm


def normalize_pattern(pattern: str) -> str:
    text = pattern.strip().replace("\\", "/")
    if not text:
        raise ValidationError("Pattern cannot be empty.")
    if text.startswith("~"):
        home = str(Path.home()).replace("\\", "/").rstrip("/")
        if text == "~":
            return home
        if text.startswith("~/"):
            return home + text[1:]
    if text.startswith("./"):
        text = text[2:]
    return text.rstrip("/") if text not in {"/", "**"} else text


@lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern with full `**` directory wildcard support."""
    i = 0
    n = len(pattern)
    parts: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # Handle /**/, **/, /**, or bare **
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in {"!", "^"}:
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(re.escape(ch))
                i += 1
            else:
                stuff = pattern[i + 1 : j].replace("\\", "\\\\")
                if stuff and stuff[0] == "!":
                    stuff = "^" + stuff[1:]
                parts.append(f"[{stuff}]")
                i = j + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def glob_match(path: str, pattern: str, *, repo_path: str | None = None) -> bool:
    """Match a path against a glob pattern, supporting relative and absolute forms."""
    norm_pat = normalize_pattern(pattern)
    norm_path = normalize_path(path, repo_path=repo_path)

    candidates = {norm_path}
    if repo_path and not norm_path.startswith("/"):
        repo_abs = posixpath.normpath(str(Path(repo_path).expanduser().resolve()).replace("\\", "/"))
        candidates.add(posixpath.join(repo_abs, norm_path))
    elif norm_path.startswith("/") and repo_path:
        repo_abs = posixpath.normpath(str(Path(repo_path).expanduser().resolve()).replace("\\", "/"))
        if norm_path.startswith(repo_abs + "/"):
            candidates.add(norm_path[len(repo_abs) + 1 :])

    regex = _compile_glob(norm_pat)
    for cand in candidates:
        if regex.match(cand):
            return True
        # Also treat a directory prefix pattern without glob chars as matching descendants
        if not any(c in norm_pat for c in "*?[") and (
            cand == norm_pat or cand.startswith(norm_pat + "/")
        ):
            return True
    return False


def path_allowed_by_globs(
    path: str,
    allowed_globs: list[str],
    *,
    repo_path: str | None = None,
) -> bool:
    return any(glob_match(path, pat, repo_path=repo_path) for pat in allowed_globs)


def token_covers_path_or_zone(
    target_patterns: list[str],
    *,
    path: str,
    zone: str | None = None,
    repo_path: str | None = None,
) -> bool:
    for pat in target_patterns:
        cleaned = pat.strip()
        if not cleaned:
            continue
        if zone and cleaned.upper() == f"ZONE:{zone.upper()}":
            return True
        if glob_match(path, cleaned, repo_path=repo_path):
            return True
    return False


def evaluate_locks_and_deletions(
    *,
    paths: list[str],
    deleted_paths: list[str],
    locks: list[dict[str, Any]],
    unlock_tokens: list[dict[str, Any]],
    repo_path: str | None = None,
    caller_tier: str | None = None,
    allowed_write_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate paths and deletions against active locks, write boundaries, and owner unlock tokens."""
    violations: list[dict[str, Any]] = []
    matched_locks: list[dict[str, Any]] = []
    used_tokens: set[str] = set()

    all_paths = list(dict.fromkeys(list(paths) + list(deleted_paths)))

    # 1. Ticket write-boundary enforcement (if checking inside a builder ticket)
    if allowed_write_globs is not None:
        for p in all_paths:
            if not path_allowed_by_globs(p, allowed_write_globs, repo_path=repo_path):
                violations.append(
                    {
                        "type": "WRITE_BOUNDARY",
                        "path": p,
                        "message": f"Path {p!r} is outside ticket allowed_write_globs {allowed_write_globs}.",
                    }
                )

    # 2. Active path locks (DESIGN / SECRETS / PERSONAL / SYSTEM / custom)
    path_tokens = [
        t for t in unlock_tokens if t["action_type"] in {"unlock_path", "approve_system"}
    ]
    for p in all_paths:
        for lock in locks:
            if not lock.get("active", 1):
                continue
            if not glob_match(p, lock["pattern"], repo_path=repo_path):
                continue

            matched_locks.append(
                {
                    "path": p,
                    "lock_id": lock["id"],
                    "zone": lock["zone"],
                    "pattern": lock["pattern"],
                    "requires_flagship": bool(lock.get("requires_flagship")),
                    "specialist_tag": lock.get("specialist_tag"),
                }
            )

            requires_flagship = bool(lock.get("requires_flagship"))
            if requires_flagship and caller_tier is not None and caller_tier != "flagship":
                violations.append(
                    {
                        "type": "SYSTEM_FLAGSHIP_REQUIRED",
                        "path": p,
                        "lock_id": lock["id"],
                        "zone": lock["zone"],
                        "message": (
                            f"Path {p!r} matches [LOCK: {lock['zone']}] which requires a flagship "
                            f"model tier (got {caller_tier!r})."
                        ),
                    }
                )

            covering_token = None
            for tok in path_tokens:
                if requires_flagship and tok["action_type"] not in {"approve_system", "unlock_path"}:
                    continue
                if token_covers_path_or_zone(
                    tok["target_patterns"], path=p, zone=lock["zone"], repo_path=repo_path
                ):
                    covering_token = tok["token"]
                    break

            if covering_token:
                used_tokens.add(covering_token)
            else:
                violations.append(
                    {
                        "type": "LOCK_VIOLATION",
                        "path": p,
                        "lock_id": lock["id"],
                        "zone": lock["zone"],
                        "pattern": lock["pattern"],
                        "specialist_tag": lock.get("specialist_tag"),
                        "message": (
                            f"Path {p!r} is protected by [LOCK: {lock['zone']}] "
                            f"(pattern={lock['pattern']!r}). Explicit Owner unlock token required."
                        ),
                    }
                )

    # 3. Rule 5: No deletions without explicit per-item Owner approval token
    delete_tokens = [t for t in unlock_tokens if t["action_type"] == "approve_delete"]
    for dp in deleted_paths:
        covering_del_token = None
        for tok in delete_tokens:
            if token_covers_path_or_zone(tok["target_patterns"], path=dp, repo_path=repo_path):
                covering_del_token = tok["token"]
                break
        if covering_del_token:
            used_tokens.add(covering_del_token)
        else:
            violations.append(
                {
                    "type": "DELETION_BLOCKED",
                    "path": dp,
                    "message": (
                        f"Deletion of {dp!r} blocked by Rule 5 (No Deletions Without Explicit Owner OK). "
                        "Obtain an interactive Owner `approve_delete` token or archive instead."
                    ),
                }
            )

    return {
        "allowed": len(violations) == 0,
        "checked_paths": all_paths,
        "deleted_paths": list(deleted_paths),
        "matched_locks": matched_locks,
        "used_unlock_tokens": sorted(used_tokens),
        "violations": violations,
    }


def detect_stderr_suppression(command: str) -> str | None:
    """Detect shell stderr suppression patterns forbidden by Rule 10."""
    patterns = [
        (r"(?:^|[\s;|&(])2\s*>\s*/dev/null\b", "2>/dev/null"),
        (r"(?:^|[\s;|&(])2\s*>&-", "2>&-"),
        (r"(?:&>|>&)\s*/dev/null\b", "&>/dev/null"),
        (r"(?:1?>)\s*/dev/null\s+2\s*>&\s*1", ">/dev/null 2>&1"),
    ]
    for regex, label in patterns:
        if re.search(regex, command):
            return label
    return None
