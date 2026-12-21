"""Configurable model-tier ladder (fast < mid < flagship) and specialist isolation."""

from __future__ import annotations

import fnmatch
import re
import sqlite3
from typing import Any

from .errors import ValidationError

TIER_RANK: dict[str, int] = {
    "fast": 1,
    "mid": 2,
    "flagship": 3,
}

ORDERED_TIERS: tuple[str, ...] = ("fast", "mid", "flagship")
_GLOB_CHARS = set("*?[")


def validate_tier(tier: str) -> str:
    cleaned = tier.strip().lower()
    if cleaned not in TIER_RANK:
        raise ValidationError(
            f"Invalid tier {tier!r}. Allowed tiers are: fast, mid, flagship "
            "(note: 'head' is a signed-in role, and 'specialist' is a separate lock tag)."
        )
    return cleaned


def tier_rank(tier: str) -> int:
    return TIER_RANK[validate_tier(tier)]


def next_tier_up(tier: str) -> str | None:
    """Return the next stronger tier on the ladder, or None if already flagship."""
    rank = tier_rank(tier)
    if rank == 1:
        return "mid"
    if rank == 2:
        return "flagship"
    return None


def max_tier(a: str | None, b: str | None) -> str:
    candidates = [validate_tier(t) for t in (a, b) if t]
    if not candidates:
        return "mid"
    return max(candidates, key=tier_rank)


def normalize_specialist_tag(tag: str | None) -> str | None:
    if tag is None:
        return None
    cleaned = tag.strip().lower()
    if not cleaned:
        return None
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", cleaned):
        raise ValidationError(
            f"Invalid specialist_tag {tag!r}. Use 1-32 lowercase alphanumeric, '-' or '_' characters."
        )
    return cleaned


# ---------------------------------------------------------------------------
# Lanes (Queue Deck)
# ---------------------------------------------------------------------------

# Every task without a specialist tag builds in this lane unless it names another.
DEFAULT_LANE = "opus"
# Lanes that name a role, not a group of builders. A task can never be filed under them.
ROLE_LANES: frozenset[str] = frozenset({"verifier", "head"})
# `any` is the wait helper's wildcard, never a real lane.
WILDCARD_LANE = "any"
_LANE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def normalize_lane(lane: str | None, *, allow_role: bool = False, allow_wildcard: bool = False) -> str | None:
    """Clean a lane name (lowercase, 1-32 of a-z 0-9 - _). None/blank means "not given"."""
    if lane is None:
        return None
    cleaned = str(lane).strip().lower()
    if not cleaned:
        return None
    if not _LANE_RE.fullmatch(cleaned):
        raise ValidationError(
            f"Invalid lane {lane!r}. Use 1-32 lowercase alphanumeric, '-' or '_' characters."
        )
    if cleaned == WILDCARD_LANE and not allow_wildcard:
        raise ValidationError("'any' is the wait wildcard, not a lane.")
    if cleaned in ROLE_LANES and not allow_role:
        raise ValidationError(
            f"{cleaned!r} is a role lane (Stage 1 verifiers / the Head), not a builder lane a task can be filed under."
        )
    return cleaned


def derive_lane(specialist_tag: str | None, required_tier: str | None = None) -> str:
    """The lane of a task that names none: its specialist tag, else the generic `opus` lane.

    This is the mapping nyx-board-wait has always used (`fable` = tasks tagged
    fable, `opus` = tasks with no specialist tag, whatever their tier).
    """
    if specialist_tag:
        return str(specialist_tag).strip().lower()
    return DEFAULT_LANE


def _pattern_matches_model(model_lower: str, pattern_lower: str) -> bool:
    if pattern_lower.startswith("exact:"):
        return model_lower == pattern_lower[6:]
    if any(ch in pattern_lower for ch in _GLOB_CHARS):
        return fnmatch.fnmatchcase(model_lower, pattern_lower)
    return re.search(rf"(?<![a-z0-9]){re.escape(pattern_lower)}(?![a-z0-9])", model_lower) is not None


def resolve_model_tier(conn: sqlite3.Connection, model: str) -> dict[str, Any]:
    """Resolve a model identifier against board.db's configurable model_tiers table."""
    cleaned = model.strip()
    if not cleaned:
        raise ValidationError("Model name cannot be empty.")
    model_lower = cleaned.lower()

    rows = conn.execute(
        "SELECT pattern, tier, priority, notes FROM model_tiers ORDER BY priority DESC, length(pattern) DESC, id ASC"
    ).fetchall()
    for row in rows:
        if _pattern_matches_model(model_lower, row["pattern"].lower()):
            return {
                "model": cleaned,
                "tier": row["tier"],
                "rank": TIER_RANK[row["tier"]],
                "matched_pattern": row["pattern"],
                "notes": row["notes"],
            }

    raise ValidationError(
        f"Unrecognized model {cleaned!r}: no mapping in board.db model_tiers. "
        "Register it with `nyx-board models set <pattern> <fast|mid|flagship>`.",
        code="UNKNOWN_MODEL_TIER",
        details={"model": cleaned},
    )
