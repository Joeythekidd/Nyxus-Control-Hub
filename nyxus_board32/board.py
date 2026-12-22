"""Read-only view of the live Nyxus Control Board.

The board is read by running `nyx-board --json <query>` in a background
thread, and only ever the queries in READ_ONLY below. There is no code path
in this module that claims, posts, heartbeats or otherwise writes: no
--agent-id is ever passed (that is what renews a Head lease), and
--no-autostart keeps a stopped daemon stopped. board.db is never opened;
only its modification time is looked at, to know when to ask again.

The one place the cockpit writes to the board is actions.py, and only when
the Owner confirms something.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time

from .textutil import clean, parse_ts

# The complete set of board queries this dashboard may run.
READ_ONLY = {
    ("boot",),
    ("task", "list"),
    ("ticket", "list"),
    ("feed",),
    ("alerts", "list"),
    ("owner", "tokens"),
    ("project", "list"),
    ("root-script", "list"),
    ("events",),
    ("daemon", "status"),
    ("queue", "show"),
}

FAMILIES = ("opus", "fable", "sonnet")
MIN_GAP = 2.0       # never ask more often than this, however busy the board is
IDLE_EVERY = 20.0   # with no change seen on disk, ask anyway this often
BLIND_EVERY = 5.0   # when the database file cannot be watched: plain polling
SLOW_EVERY = 60.0   # the project list
TIMEOUT = 10.0
_SEV_RANK = {"critical": 0, "warn": 1, "info": 2}
_MENTION = re.compile(r"(?<![\w@])@([A-Za-z][\w.-]{1,40})")


class BoardError(Exception):
    pass


def cli_path() -> str | None:
    """The board's command: the one named, else the one on PATH, else the one that came with this hub
    (a fresh clone, or a service whose PATH does not have ~/.local/bin)."""
    named = os.environ.get("NYXUS_BOARD32_CLI") or shutil.which("nyx-board")
    bundled = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "engine", "bin", "nyx-board")
    return named or (bundled if os.access(bundled, os.X_OK) else None)


def db_files() -> list[str]:
    """Where the board keeps its database: watched for changes, never opened."""
    db = os.environ.get("NYX_BOARD_DB")
    if not db:
        home = os.environ.get("NYX_BOARD_HOME") or os.path.join(os.path.expanduser("~"), ".nyxus", "control")
        db = os.path.join(home, "board.db")
    return [db, db + "-wal"]


def db_stamp() -> tuple | None:
    """A value that changes whenever the board is written to; None if it cannot be seen."""
    out = []
    for p in db_files():
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return None if out[0] is None else tuple(out)


def query(*verb: str, project: str | None = None, args: tuple = (), cli: str | None = None) -> object:
    """One read-only board query. Raises BoardError."""
    if verb not in READ_ONLY:
        raise BoardError(f"refusing non-read-only board call: {' '.join(verb)}")
    cli = cli or cli_path()
    if not cli:
        raise BoardError("nyx-board CLI not found on PATH")
    cmd = [cli, "--no-autostart", "--json", *verb]
    if project:
        cmd += ["--project", project]
    cmd += list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise BoardError(f"nyx-board {' '.join(verb)} timed out") from None
    except OSError as e:
        raise BoardError(f"cannot run nyx-board: {e}") from None
    if p.returncode != 0:
        detail = clean(p.stderr or p.stdout, 200) or f"exit {p.returncode}"
        raise BoardError(f"nyx-board {' '.join(verb)}: {detail}")
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise BoardError(f"nyx-board {' '.join(verb)} returned non-JSON") from None


def family(t: dict) -> str:
    for key in ("specialist_tag", "assigned_model", "allowed_model", "assigned_agent_id"):
        s = str(t.get(key) or "").lower()
        for fam in ("fable", "opus", "sonnet", "codex", "gemini", "grok", "agy"):
            if fam in s:
                return fam
    if str(t.get("role") or "") == "verifier":
        return "sonnet"
    return "other"


def lane_of(t: dict) -> str:
    """The lane a ticket or task belongs to, the way nyx-board-wait names them."""
    if str(t.get("role") or "") == "verifier":
        return "verifier"
    lane = str(t.get("lane") or "").strip().lower()
    if lane:
        return lane
    fam = family(t)
    if fam != "other":
        return fam
    return "opus" if not t.get("specialist_tag") else str(t.get("specialist_tag"))


def _lite(t: dict, titles: dict) -> dict:
    return {
        "id": t.get("id") or "?",
        "task": t.get("task_id") or "",
        "title": titles.get(t.get("task_id"), ""),
        "role": t.get("role") or "",
        "status": t.get("status") or "",
        "agent": t.get("assigned_agent_id") or "unclaimed",
        "model": t.get("assigned_model") or t.get("allowed_model") or "",
        "tier": t.get("assigned_tier") or t.get("required_tier") or "",
        "family": family(t),
        "lane": lane_of(t),
        "worktree": t.get("worktree_path") or "",
        "branch": t.get("branch_name") or "",
        "heartbeat": parse_ts(t.get("last_heartbeat_at")),
        "expires": parse_ts(t.get("expires_at")),
        "created": parse_ts(t.get("created_at")),
        "updated": parse_ts(t.get("updated_at")) or parse_ts(t.get("created_at")),
    }


def mentions(body: str) -> list[str]:
    return [m.lower() for m in _MENTION.findall(body or "")]


def empty_snapshot(project: str, registered: bool, note: str = "") -> dict:
    return {
        "ok": registered is False, "error": None if not registered else "connecting…", "fetched": None,
        "version": 0, "project_id": project, "project": project or "no project yet", "machine": "",
        "registered": registered,
        "note": note, "head": None, "counts": {}, "sync": {}, "lanes": [], "others_active": 0, "feed": [],
        "tokens": [], "alerts": {"total": 0, "by_sev": {}, "top": []}, "agents": [], "tasks": [],
        "root_scripts": [], "projects": [], "raw": {}, "queue": None,
    }


class Board(threading.Thread):
    """Polls the board and publishes an immutable snapshot dict."""

    def __init__(self, project: str, cli: str | None = None, note: str = ""):
        super().__init__(name="board-poller", daemon=True)
        self.project = project
        # No project chosen (an empty board, or the daemon was down at start):
        # show the note, and adopt the best project once the board lists one.
        self.auto = not project
        self.registered = bool(project)
        self.cli = cli or cli_path()
        self.snap: dict = empty_snapshot(project, self.registered, note)
        self.projects: list = []          # every registered project (raw rows)
        self.projects_ok = False
        self.daemon_info: dict = {}
        self.busy: dict[str, int] = {}    # project id → agents at work
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._slow_at = 0.0
        self._gen = 0
        self._has_queue: bool | None = None

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh(self) -> None:
        """Poll now instead of waiting for a change."""
        self._slow_at = 0.0
        self._wake.set()

    def set_project(self, project: str, registered: bool = True, note: str = "") -> None:
        """Point every panel at another project. The old data is dropped at once."""
        self.auto = False           # someone chose: never second-guess it
        if project == self.project and registered == self.registered:
            return
        self._gen += 1
        self.project, self.registered = project, registered
        snap = empty_snapshot(project, registered, note)
        snap["version"] = self.snap.get("version", 0) + 1
        snap["projects"] = self.snap.get("projects") or []
        if not registered:
            snap["fetched"] = time.time()
        self.snap = snap
        self._wake.set()

    # ── querying ─────────────────────────────────────────────────────
    def _query(self, *verb: str, project: str | None = None, args: tuple = ()) -> object:
        return query(*verb, project=project, args=args, cli=self.cli)

    def run(self) -> None:
        last_stamp = None
        last_poll = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            # Waiting for a first project (auto): ask for the list every round,
            # so a repo registered a moment ago shows up at once.
            if now - self._slow_at >= SLOW_EVERY or not self.projects_ok or self.auto:
                self._slow_at = now
                try:
                    self._poll_projects()
                except Exception:      # a shape we did not expect: never die
                    self.projects_ok = False
                self._adopt()
            gen = self._gen
            project, registered = self.project, self.registered
            try:
                snap = self._poll(project) if registered else self._unregistered(project)
            except BoardError as e:
                # Keep the last good data on screen; just mark it stale.
                snap = dict(self.snap, ok=False, error=str(e))
            except Exception as e:  # a shape we did not expect: never die
                snap = dict(self.snap, ok=False, error=f"{type(e).__name__}: {e}")
            if gen == self._gen:    # the project was not switched while we were asking
                snap["version"] = self.snap.get("version", 0) + 1
                snap["projects"] = self.projects
                self.snap = snap
            last_poll = time.monotonic()
            last_stamp = db_stamp()
            # Sleep until the board is written to (checked twice a second,
            # one stat each), someone asks, or the idle interval runs out.
            while not self._stop.is_set():
                if self._wake.wait(0.5):
                    self._wake.clear()
                    break
                waited = time.monotonic() - last_poll
                stamp = db_stamp()
                if stamp is None:
                    if waited >= BLIND_EVERY:
                        break
                elif (stamp != last_stamp and waited >= MIN_GAP) or waited >= IDLE_EVERY:
                    break

    def _unregistered(self, project: str) -> dict:
        """The snapshot for a project the board does not have (LOCAL, locked, or none chosen yet)."""
        note = self.snap.get("note") or ""
        if self.auto:
            # Nothing chosen yet: say why, and keep saying the right thing as the board comes and goes.
            from .autoproject import OFFLINE_NOTE, ONBOARD_NOTE
            note = ONBOARD_NOTE if self.projects_ok else OFFLINE_NOTE
        snap = dict(empty_snapshot(project, False, note), fetched=time.time())
        if self.auto and not self.projects_ok:
            snap.update(ok=False, error="nyx-board is not reachable")
        return snap

    def _adopt(self) -> None:
        """Started with no project: take the one autoproject would pick, once there is one."""
        if not (self.auto and self.projects_ok and self.projects):
            return
        from .autoproject import choose, where_am_i
        pick = choose(self.projects, where_am_i())
        if pick.project:
            self.set_project(pick.project, registered=True)

    def _poll_projects(self) -> None:
        try:
            rows = self._query("project", "list")
            self.projects = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            self.projects_ok = True
        except BoardError:
            self.projects_ok = False
        try:
            info = self._query("daemon", "status")
            self.daemon_info = info if isinstance(info, dict) else {}
        except BoardError:
            self.daemon_info = {"running": False}
        busy = {}
        for r in self.projects:
            busy[str(r.get("id"))] = 1 if r.get("active_head") else 0
        try:
            for t in self._query("ticket", "list", args=("--status", "ACTIVE")) or []:
                if isinstance(t, dict):
                    busy[str(t.get("project_id"))] = busy.get(str(t.get("project_id")), 0) + 1
        except BoardError:
            pass
        self.busy = busy

    def _poll(self, project: str) -> dict:
        now = time.time()
        boot = self._query("boot", project=project)
        tickets = self._query("ticket", "list", project=project)
        tasks = self._query("task", "list", project=project)
        feed = self._query("feed", project=project, args=("--limit", "120"))
        tokens = self._query("owner", "tokens", project=project)
        events = self._query("events", project=project, args=("--limit", "80"))
        roots = self._query("root-script", "list", project=project)
        queue = None
        if self._has_queue is not False:
            # The Queue Deck engine (dependencies, lanes, auto-dispatch) is an
            # optional extension of the board. Without it the deck is derived
            # from tasks and tickets alone.
            try:
                queue = self._query("queue", "show", project=project)
                self._has_queue = True
            except BoardError:
                self._has_queue = False
        return self._digest(project, boot, tickets, tasks, feed, tokens, events, roots, queue, now)

    # ── shaping ──────────────────────────────────────────────────────
    def _digest(self, project, boot, tickets, tasks, feed, tokens, events, roots, queue, now) -> dict:
        proj = boot.get("project") or {}
        tasks = [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
        tickets = [t for t in tickets if isinstance(t, dict)] if isinstance(tickets, list) else []
        titles = {t.get("id"): clean(t.get("title"), 200) for t in tasks}

        head = None
        h = boot.get("active_head")
        if h:
            head = {
                "agent": h.get("agent_id") or "?",
                "model": h.get("model") or "?",
                "tier": h.get("model_tier") or "",
                "lease": h.get("id") or "",
                "status": h.get("status") or "",
                "ttl": float(h.get("ttl_seconds") or 3600),
                "claimed": parse_ts(h.get("claimed_at")),
                "heartbeat": parse_ts(h.get("last_heartbeat_at")),
                "expires": parse_ts(h.get("expires_at")),
            }

        lanes = {fam: {"family": fam, "active": [], "last": None} for fam in FAMILIES}
        others = 0
        live = [t for t in tickets if t.get("status") in ("ACTIVE", "ISSUED")]
        agents: list[dict] = []
        for t in live:
            lt = _lite(t, titles)
            fam = lt["family"]
            if fam in lanes:
                lanes[fam]["active"].append(lt)
            else:
                others += 1
            agents.append(lt)
        live_ids = {t.get("id") for t in live}
        for t in tickets:
            if t.get("id") in live_ids:
                continue
            fam = family(t)
            if fam not in lanes:
                continue
            lt = _lite(t, titles)
            cur = lanes[fam]["last"]
            if cur is None or (lt["updated"] or 0) > (cur["updated"] or 0):
                lanes[fam]["last"] = lt
        agents.sort(key=lambda a: (a["status"] != "ACTIVE", a["agent"]))

        msgs = []
        for m in feed if isinstance(feed, list) else []:
            if not isinstance(m, dict):
                continue
            body = str(m.get("body") or "")
            msgs.append({
                "id": m.get("id"),
                "ts": parse_ts(m.get("created_at")),
                "role": m.get("author_role") or "",
                "author": m.get("author_id") or "",
                "task": m.get("task_id") or "",
                "channel": m.get("channel") or "",
                "body": clean(body, 500),
                "full": clean(body, 6000),
                "mentions": mentions(body),
            })
        msgs.sort(key=lambda m: m["id"] or 0, reverse=True)

        # Unlock tokens are bearer secrets. Only what they unlock and when
        # they lapse is kept; the token string never leaves this function.
        toks = []
        for t in tokens if isinstance(tokens, list) else []:
            if not isinstance(t, dict):
                continue
            exp = parse_ts(t.get("expires_at"))
            if t.get("revoked_at") or (exp is not None and exp <= now):
                continue
            toks.append({
                "targets": clean(", ".join(t.get("target_patterns") or []) or "—", 80),
                "action": clean(t.get("action_type") or "", 40),
                "reason": clean(t.get("reason") or "", 120),
                "created": parse_ts(t.get("created_at")),
                "expires": exp,
                "used": int(t.get("used_count") or 0),
                "single_use": bool(t.get("single_use")),
                "task": t.get("task_id") or "",
            })
        toks.sort(key=lambda t: t["expires"] or float("inf"))

        alerts = boot.get("open_alerts") or []
        by_sev = {"critical": 0, "warn": 0, "info": 0}
        top = []
        for a in alerts if isinstance(alerts, list) else []:
            sev = str(a.get("severity") or "info").lower()
            by_sev[sev] = by_sev.get(sev, 0) + 1
            top.append({
                "id": a.get("id") or "",
                "sev": sev,
                "type": a.get("alert_type") or "",
                "summary": clean(a.get("summary"), 240),
                "ts": parse_ts(a.get("created_at")),
                "details": a.get("details") if isinstance(a.get("details"), dict) else {},
            })
        top.sort(key=lambda a: (_SEV_RANK.get(a["sev"], 3), -(a["ts"] or 0)))

        task_rows = []
        for t in tasks:
            task_rows.append({
                "id": t.get("id") or "?",
                "title": clean(t.get("title"), 200),
                "state": t.get("state") or "",
                "priority": int(t.get("priority") or 2),
                "tier": t.get("required_tier") or "",
                "specialist": t.get("specialist_tag") or "",
                "lane": lane_of({"specialist_tag": t.get("specialist_tag"), "lane": t.get("lane")}),
                "strikes": int(t.get("strike_count") or 0),
                "cycle": int(t.get("cycle_number") or 1),
                "needs_owner": bool(t.get("requires_owner_escalation")) or t.get("state") == "NEEDS_OWNER",
                "hold_reason": clean(t.get("hold_reason"), 300),
                "depends_on": [str(d) for d in (t.get("depends_on") or []) if d],
                "updated": parse_ts(t.get("updated_at")),
                "created": parse_ts(t.get("created_at")),
                "landed": parse_ts(t.get("landed_at")),
            })

        scripts = []
        for r in roots if isinstance(roots, list) else []:
            if not isinstance(r, dict):
                continue
            scripts.append({
                "id": r.get("id") or "?",
                "task": r.get("task_id") or "",
                "path": str(r.get("script_path") or ""),
                "sha256": str(r.get("sha256") or ""),
                "dry_run": bool(r.get("supports_dry_run")),
                "apply": bool(r.get("supports_apply")),
                "undo": bool(r.get("supports_undo")),
                "summary": clean(r.get("summary"), 2000),
                "status": r.get("status") or "",
                "by": r.get("created_by") or "",
                "created": parse_ts(r.get("created_at")),
            })
        scripts.sort(key=lambda s: s["id"], reverse=True)

        sync = proj.get("last_sync") or {}
        return {
            "ok": True,
            "error": None,
            "fetched": now,
            "registered": True,
            "note": "",
            "project_id": project,
            "project": clean(proj.get("name") or project, 60),
            "machine": clean(proj.get("target_machine") or "", 40),
            "tier": str(proj.get("tier") or "governed"),
            "gate": str(proj.get("write_gate") or ""),
            "head": head,
            "counts": {k: int(v or 0) for k, v in (boot.get("pipeline_counts") or {}).items()},
            "sync": {
                "in_sync": bool(sync.get("in_sync")),
                "live": str(sync.get("live_sha") or "")[:7],
                "ship": str(sync.get("ship_sha") or "")[:7],
                "remote": str(sync.get("remote_sha") or "")[:7],
                "checked": parse_ts(proj.get("last_reconciled_at")),
            },
            "lanes": [lanes[f] for f in FAMILIES],
            "others_active": others,
            "agents": agents,
            "tasks": task_rows,
            "tickets": [_lite(t, titles) for t in tickets],
            "feed": msgs,
            "tokens": toks,
            "root_scripts": scripts,
            "alerts": {"total": len(top), "by_sev": by_sev, "top": top[:40]},
            "queue": queue if isinstance(queue, dict) else None,
            # What the alert watcher reads. Token strings are not in here.
            "raw": {"events": [e for e in events if isinstance(e, dict)] if isinstance(events, list) else [],
                    "now": now},
        }
