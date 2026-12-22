"""nyxus-wake — how a waiting agent hears the board without burning tokens.

    nyxus-wake wait  --project P --lane fable|opus|verifier|head|any [--me AGENT_ID] [--timeout 420]
    nyxus-wake inbox --project P [--me AGENT_ID] [--lane L] [--since SEQ]
    nyxus-wake hook  --project P [--me AGENT_ID] [--lane L]      (Claude Code hook: adds unread wake-ups as context)
    nyxus-wake emit  --project P --to head|all|lane:NAME|agent:ID --title TEXT [--body TEXT]

`wait` is a drop-in companion to nyx-board-wait: it returns the same
TICKET_READY / ALL_DONE / WAIT_AGAIN answers, and one more, WAKE, the
moment the cockpit's alert watcher writes a wake event for this lane or
agent (the Owner wrote to you; a build entered Stage 1; Stage 1 passed and
the Head's review is next; the Head lease is about to lapse). Waiting costs
one file stat every quarter second, and one read-only board query only when
the board's database has actually changed.

Everything here reads. `emit` appends a line to a local spool file; it
does not touch the board.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from .board import BoardError, db_stamp, query
from .notify import emit_wake, read_wake, wake_matches, wake_path
from .projects import state_dir

TERMINAL = {"LANDED", "SUPERSEDED"}


def _ticket_lane(t: dict) -> str:
    if t.get("role") == "verifier":
        return "verifier"
    return str(t.get("lane") or t.get("specialist_tag") or "opus")


def _matches(t: dict, lane: str, me: str) -> bool:
    if t.get("status") != "ISSUED":
        return False
    if t.get("assigned_agent_id") and me and t["assigned_agent_id"] != me:
        return False
    if lane == "any":
        return True
    if lane == "verifier":
        return t.get("role") == "verifier"
    return t.get("role") == "builder" and _ticket_lane(t) == lane


def _cursor_path(project: str, me: str, lane: str) -> str:
    name = f"{project}-{me or lane or 'any'}".replace("/", "_")
    base = os.path.join(state_dir(), "wake-cursors")
    try:
        os.makedirs(base, mode=0o700, exist_ok=True)
        if os.access(base, os.W_OK):
            return os.path.join(base, name)
    except OSError:
        pass
    return os.path.join("/tmp", f"nyxus-wake-cursor-{name}")     # inside a jail: private to the session


def _read_cursor(path: str) -> int:
    try:
        with open(path) as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def _write_cursor(path: str, seq: int) -> None:
    try:
        with open(path, "w") as f:
            f.write(str(seq))
    except OSError:
        pass


def _unread(project: str, me: str, lane: str, since: int) -> list[dict]:
    return [e for e in read_wake(project, since) if wake_matches(e, me, lane, head=lane == "head")]


def wait(args) -> int:
    lane, me, project = args.lane, args.me or "", args.project
    deadline = time.monotonic() + max(1.0, args.timeout)
    since = args.since if args.since is not None else time.time_ns()
    spool, spool_m, stamp, checked = wake_path(project), None, object(), 0.0
    remaining = None
    while True:
        try:
            m = os.stat(spool).st_mtime_ns
        except OSError:
            m = 0
        if m != spool_m:
            spool_m = m
            events = _unread(project, me, lane, since)
            if events:
                print(json.dumps({"status": "WAKE", "lane": lane, "events": events[-8:], "cursor": events[-1]["seq"],
                                  "note": "Something on the board needs you. Read the feed, then act."}, indent=2))
                return 0
        cur = db_stamp()
        now = time.monotonic()
        if lane != "head" and (cur != stamp or now - checked > 30) and now - checked >= min(args.interval, 2.0):
            stamp, checked = cur, now
            try:
                tickets = query("ticket", "list", project=project, args=("--status", "ISSUED")) or []
                matching = [t for t in tickets if isinstance(t, dict) and _matches(t, lane, me)]
                if matching:
                    matching.sort(key=lambda t: (-int(t.get("cycle_number") or 1), str(t.get("id") or "")))
                    feed = query("feed", project=project, args=("--limit", "6")) or []
                    print(json.dumps({"status": "TICKET_READY", "lane": lane, "recommended_ticket": matching[0],
                                      "all_matching_tickets": [t["id"] for t in matching],
                                      "recent_messages": feed[-4:], "cursor": since}, indent=2))
                    return 0
                tasks = [t for t in (query("task", "list", project=project) or []) if isinstance(t, dict)]
                rem = [t for t in tasks if t.get("state") not in TERMINAL and (
                    lane in ("verifier", "any") or str(t.get("lane") or t.get("specialist_tag") or "opus") == lane)]
                remaining = len(rem)
                if tasks and not rem:
                    print(json.dumps({"status": "ALL_DONE", "lane": lane}, indent=2))
                    return 0
            except BoardError as e:
                remaining = None
                print(f"nyxus-wake: {e}", file=sys.stderr)
        if time.monotonic() >= deadline:
            print(json.dumps({"status": "WAIT_AGAIN", "lane": lane, "remaining_lane_tasks": remaining, "cursor": since,
                              "note": "Nothing for you yet. Call nyxus-wake wait again."}, indent=2))
            return 0
        time.sleep(0.25)


def inbox(args) -> int:
    path = _cursor_path(args.project, args.me or "", args.lane or "")
    since = args.since if args.since is not None else _read_cursor(path)
    events = _unread(args.project, args.me or "", args.lane or "", since)
    print(json.dumps({"unread": len(events), "events": events[-20:]}, indent=2))
    if events and args.mark:
        _write_cursor(path, events[-1]["seq"])
    return 0


def hook(args) -> int:
    """A Claude Code hook: unread wake-ups become additionalContext. Silent when there are none."""
    event = "PostToolUse"
    try:
        raw = json.load(sys.stdin)
        event = str(raw.get("hook_event_name") or event)
    except Exception:
        pass
    me = args.me or os.environ.get("NYXUS_AGENT_ID") or ""
    lane = args.lane or os.environ.get("NYXUS_AGENT_ROLE") or ""
    project = args.project or os.environ.get("NYXUS_AGENT_BOARD_PROJECT") or ""
    if not project:
        return 0
    path = _cursor_path(project, me, lane)
    since = _read_cursor(path)
    if not since:                      # first call of a session: start from now, history is not news
        _write_cursor(path, time.time_ns())
        return 0
    events = _unread(project, me, lane, since)
    if not events:
        return 0
    _write_cursor(path, events[-1]["seq"])
    lines = [f"[nyxus-board wake-up] {len(events)} new for you on project {project}:"]
    for e in events[-6:]:
        lines.append(f"- {e.get('title')}" + (f": {e.get('body')}" if e.get("body") else ""))
    lines.append("Read the board feed (nyx-board feed --project %s) before continuing." % project)
    text = "\n".join(lines)[:1800]
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
    return 0


def emit(args) -> int:
    ev = emit_wake(args.project, args.to, "manual", args.title, args.body or "", level="warn")
    print(json.dumps(ev))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nyxus-wake", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("wait")
    w.add_argument("--project", default=None, help="default: the project autoproject picks (see --help of nyxus-board-32)")
    w.add_argument("--lane", required=True)
    w.add_argument("--me", default="")
    w.add_argument("--interval", type=float, default=5.0)
    w.add_argument("--timeout", type=float, default=420.0)
    w.add_argument("--since", type=int)
    for name in ("inbox", "hook"):
        s = sub.add_parser(name)
        s.add_argument("--project", default="" if name == "hook" else None)
        s.add_argument("--me", default="")
        s.add_argument("--lane", default="")
        s.add_argument("--since", type=int)
        s.add_argument("--mark", action="store_true")
    e = sub.add_parser("emit")
    e.add_argument("--project", required=True)
    e.add_argument("--to", required=True)
    e.add_argument("--title", required=True)
    e.add_argument("--body", default="")
    args = ap.parse_args(argv)
    if args.cmd in ("wait", "inbox"):
        # The hook stays opt-in (it runs on every tool call); wait and inbox
        # pick the same project the Cockpit would.
        from .autoproject import resolve
        pick = resolve(args.project)
        if not pick.project:
            print(f"nyxus-wake: no project: {pick.note} (or pass --project)", file=sys.stderr)
            return 2
        args.project = pick.project
    return {"wait": wait, "inbox": inbox, "hook": hook, "emit": emit}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
