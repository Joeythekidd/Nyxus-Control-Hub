"""Time utilities: UTC ISO-8601 storage and 12-hour AM/PM display formatting."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .errors import ValidationError

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$", re.IGNORECASE)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def add_seconds_iso(start: datetime | str, seconds: int) -> str:
    base = parse_iso(start) if isinstance(start, str) else start
    return (base + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_local_12h(value: str | datetime | None) -> str:
    """Format a timestamp in local time using 12-hour AM/PM format (Rule 12)."""
    if value is None:
        return "—"
    dt = parse_iso(value) if isinstance(value, str) else value
    local_dt = dt.astimezone()
    hour = local_dt.hour % 12 or 12
    ampm = "AM" if local_dt.hour < 12 else "PM"
    tz_label = local_dt.tzname() or ""
    tz_suffix = f" {tz_label}" if tz_label else ""
    return f"{local_dt.strftime('%b')} {local_dt.day}, {local_dt.year} {hour}:{local_dt.strftime('%M:%S')} {ampm}{tz_suffix}"


def format_remaining(expires_at: str | None, *, now: datetime | None = None) -> str:
    """Human-friendly remaining TTL string."""
    if not expires_at:
        return "—"
    current = now or utc_now()
    delta = int((parse_iso(expires_at) - current).total_seconds())
    if delta <= 0:
        return "EXPIRED"
    mins, secs = divmod(delta, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def parse_duration_seconds(raw: str | int) -> int:
    """Parse durations like '20m', '1h', '90s', '1200' into positive integer seconds."""
    if isinstance(raw, int):
        if raw <= 0:
            raise ValidationError("Duration must be a positive integer.")
        return raw
    match = _DURATION_RE.match(str(raw))
    if not match:
        raise ValidationError(
            f"Invalid duration {raw!r}. Use seconds (e.g. '1200') or suffix s/m/h/d (e.g. '20m')."
        )
    amount = int(match.group(1))
    unit = match.group(2).lower() or "s"
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    total = amount * mult
    if total <= 0:
        raise ValidationError("Duration must be greater than zero.")
    return total
