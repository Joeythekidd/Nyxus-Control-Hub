"""Nyxus Pocket: the board on your phone.

    nyxus-board-32 --pocket-setup     choose a PIN and what the phone may do (asks at this terminal)
    nyxus-board-32 --pocket           run it (stays in the foreground; Ctrl-C stops it)
    nyxus-board-32 --pocket-status    what is configured

A small web app served by this machine. It is a companion to the desktop
board, with the most-used controls: what is waiting on you, the agents and
their health, the message board, the Stage Queue. The commit diffs, proposal
cards and vitals curves in it come from pocket_rich.py.

How it is kept private

  * It listens on 127.0.0.1 only. It is never reachable from the network by
    itself. You put it on your tailnet yourself with `tailscale serve`
    (HTTPS, only your own devices); docs/COCKPIT-V2.md has the one command.
  * Nothing works without the PIN you chose at --pocket-setup. Five wrong
    PINs lock out the device that typed them for five minutes, then longer
    each time. Somebody else's guesses do not lock out your phone.
  * Optionally only the Tailscale accounts you list may use it at all. The
    account name is believed only from tailscaled itself: on Linux the
    program at the other end of the connection has to run as root
    (`proxy_user` in the settings file). macOS cannot tell programs apart
    this way, so there a program on this machine could claim a name; it
    would still need the PIN.
  * It refuses to start without a PIN. There is no open mode.

What it can and cannot do

  * Reading is the same read-only `nyx-board --json` the desktop board uses.
  * Anything that changes the board (a message as Owner, releasing a held
    task, a token, pausing a lane) runs the real `nyx-board owner ...`
    command. The board's one-time code is shown on the phone and you type
    it there. This server never answers the code by itself.
  * Starting and stopping agents works only through tmux sessions on the
    board's own tmux server, so an agent started from the phone keeps
    running with no window and the desktop board can Attach to it later.
  * Staged root scripts can be read. They can never be run from here, and
    no decision on them can be recorded from here. The same goes for commit
    diffs and agent proposals: reading only.
  * Private locked projects appear by name only.
  * Unlock-token strings are never sent to the phone.

Every action taken through it is written to
~/.local/state/nyxus-board-32/pocket-audit.log.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import pwd
import re
import secrets
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from urllib.parse import parse_qs, urlsplit

from . import actions, agents, autoproject, notify, pocket_rich, usage as U
from .board import Board
from .projects import config_dir, path_locked, state_dir
from .textutil import clean, parse_ts

DEFAULT_LISTEN = "127.0.0.1:8377"
COOKIE = "nyxus_pocket"
CHANNELS = ("owner", "board", "handoff", "alert")
TTLS = ("10m", "30m", "1h", "2h", "4h")
MAX_BODY = 16_384
LOCK_BASE, LOCK_MAX, TRIES = 300.0, 3600.0, 5
ALL_TRIES = 4 * TRIES       # wrong PINs from all unknown devices together before they all wait
IDLE = 60.0                 # a connection that says nothing for this long is closed
KNOWN_FOR = 90 * 86_400     # how long a phone keeps its cookie. The sign-in itself ends after session_hours; what is left
                            # only shows that this device has signed in before
PROXY_USER = "root"         # the account tailscaled runs as
ALLOW_DEFAULT = {"messages": True, "agents": False, "owner": False}
ALLOW_WORDS = {"messages": "write messages as Owner", "agents": "start, nudge and stop agents",
               "owner": "release held tasks, mint unlock tokens, pause lanes"}


# ── settings ─────────────────────────────────────────────────────────
def config_path() -> str:
    return os.environ.get("NYXUS_BOARD32_POCKET") or os.path.join(config_dir(), "pocket.json")


def load_config(path: str | None = None) -> dict:
    cfg = {"pin": None, "listen": DEFAULT_LISTEN, "allow": dict(ALLOW_DEFAULT), "allow_logins": [], "hosts": [],
           "session_hours": 12, "proxy_user": "any"}
    try:
        with open(path or config_path()) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return cfg
    if isinstance(raw, dict):
        cfg["proxy_user"] = str(raw.get("proxy_user") or PROXY_USER)    # a server never runs without this file: the PIN is in it
        if isinstance(raw.get("pin"), dict):
            cfg["pin"] = raw["pin"]
        if isinstance(raw.get("listen"), str):
            cfg["listen"] = raw["listen"]
        if isinstance(raw.get("allow"), dict):
            cfg["allow"].update({k: bool(v) for k, v in raw["allow"].items() if k in ALLOW_DEFAULT})
        for key in ("allow_logins", "hosts"):
            if isinstance(raw.get(key), list):
                cfg[key] = [str(x).strip().lower() for x in raw[key] if str(x).strip()]
        if isinstance(raw.get("session_hours"), (int, float)) and not isinstance(raw["session_hours"], bool):
            cfg["session_hours"] = max(0.25, min(168.0, float(raw["session_hours"])))
    return cfg


def save_config(cfg: dict, path: str | None = None) -> None:
    path = path or config_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, path)


def hash_pin(pin: str, salt: bytes | None = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(pin.encode(errors="replace"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return {"scrypt": digest.hex(), "salt": salt.hex()}


def check_pin(pin: str, stored: dict | None) -> bool:
    if not isinstance(stored, dict) or not stored.get("scrypt") or not stored.get("salt"):
        return False
    try:
        want = hash_pin(pin, bytes.fromhex(stored["salt"]))["scrypt"]
    except ValueError:
        return False
    return hmac.compare_digest(want, str(stored["scrypt"]))


def pin_problem(pin: str) -> str:
    if len(pin) < 6:
        return "at least 6 characters"
    if len(set(pin)) < 3 or pin in ("123456", "654321", "password", "qwerty"):
        return "too easy to guess"
    return ""


def listen_problem(listen: str) -> str:
    """This server only ever listens on this machine. Tailscale carries it to the phone."""
    host, _, port = listen.rpartition(":")
    if host not in ("127.0.0.1", "localhost", "[::1]", "::1") or not port.isdigit():
        return "listen must be 127.0.0.1:PORT (use `tailscale serve` to reach it from your phone)"
    return ""


def _host_name(host: str) -> str:
    name = host.strip().lower()
    return name[1:name.index("]")] if name.startswith("[") and "]" in name else name.rsplit(":", 1)[0] if ":" in name else name


def host_ok(host: str, extra: list[str]) -> bool:
    """Only answer to the names this server is known by (stops a web page elsewhere from talking to it).

    Any tailnet name will do until the settings list this machine's own under `hosts`; then only that one does.
    """
    name = _host_name(host)
    if name in ("localhost", "127.0.0.1", "::1") or name in extra:
        return True
    return name.endswith(".ts.net") and not any(h.endswith(".ts.net") for h in extra)


def origin_ok(origin: str, host: str, scheme: str, extra: list[str]) -> bool:
    """Did the page that sent this request come from this server: the same name and port as the request itself, and the
    same scheme when the proxy in front says which one it was?

    Another machine on a tailnet is another site. A name listed under `hosts` in the settings counts as this server.
    """
    usual = {"http": 80, "https": 443}
    try:
        o = urlsplit(origin.strip().lower())
        me = urlsplit(f"{scheme if scheme in usual else o.scheme}://{host.strip().lower()}")
        if o.scheme not in usual or not o.hostname or o.username is not None or o.path or o.query or o.fragment:
            return False
        return o.hostname in extra or \
            (o.scheme, o.hostname, o.port or usual[o.scheme]) == (me.scheme, me.hostname, me.port or usual[me.scheme])
    except ValueError:
        return False


def _connected_uid(client: tuple, server: tuple) -> int | None:
    """Which user's program is at the other end of this loopback connection (Linux). None: it cannot be told."""
    def end(addr: tuple) -> str:
        raw = socket.inet_pton(socket.AF_INET6 if ":" in addr[0] else socket.AF_INET, addr[0])
        words = [int.from_bytes(raw[i:i + 4], sys.byteorder) for i in range(0, len(raw), 4)]
        return "".join(f"{w:08X}" for w in words) + f":{addr[1]:04X}"
    try:
        want = [end(client), end(server)]
        with open("/proc/net/tcp6" if ":" in client[0] else "/proc/net/tcp") as f:
            for line in f:
                row = line.split()
                # "01" is an open connection. One already closed by its program is listed under user 0, which would
                # let anybody pass for root by hanging up early.
                if row[1:3] == want and row[3] == "01" and row[9] != "0":
                    return int(row[7])
    except (OSError, ValueError, IndexError):
        pass
    return None


def from_proxy(client: tuple, server: tuple, user: str) -> bool:
    """May this connection say who is on the other side of it (the Tailscale-… and X-Forwarded-… headers)?

    Everything reaches this server over loopback, so the address proves nothing: a program on this machine, an agent
    included, can send the same headers. On Linux the kernel says whose program it is, and that has to be tailscaled's.
    """
    try:
        if not ipaddress.ip_address(client[0]).is_loopback:
            return False
    except ValueError:
        return False
    if user == "any" or not sys.platform.startswith("linux"):
        return True
    try:
        uid = int(user) if user.isdigit() else pwd.getpwnam(user).pw_uid
    except KeyError:
        return False
    return _connected_uid(client, server) == uid


# ── sign-in ──────────────────────────────────────────────────────────
class Tries:
    """Wrong PINs from one place. After `allowed` of them it has to wait, longer each time."""

    def __init__(self, allowed: int):
        self.allowed, self.fails, self.locks, self.until, self.last = allowed, 0, 0, 0.0, 0.0

    def stale(self, now: float) -> bool:
        return now - max(self.last, self.until) > LOCK_MAX

    def wrong(self, now: float) -> bool:
        """Count one. True when that was one too many."""
        if self.stale(now):
            self.fails = self.locks = 0
        self.fails, self.last = self.fails + 1, now
        if self.fails < self.allowed:
            return False
        self.fails, self.locks = 0, self.locks + 1
        self.until = now + min(LOCK_MAX, LOCK_BASE * 2 ** min(self.locks - 1, 16))
        return True


class Gate:
    """PIN sign-in, sessions, and the wait after wrong PINs.

    Wrong PINs count against the device they came from, so a stranger who keeps guessing does not lock the Owner out.
    Devices that never signed in here also share one larger allowance: a program that pretends to be many devices
    gets no more guesses out of it. A device that has signed in before (its cookie proves it, also after a restart)
    is not held up by that one.
    """

    def __init__(self, cfg: dict, clock=time.monotonic):
        self.cfg, self.clock = cfg, clock
        self.sessions: dict[str, dict] = {}
        self.tries: dict[str, Tries] = {}
        self.strangers = Tries(ALL_TRIES)
        self.lock = threading.Lock()

    def _mark(self, part: str) -> str:
        """What makes a cookie one of ours: only this server, with this PIN, could have written it."""
        key = str((self.cfg.get("pin") or {}).get("scrypt") or "")
        return hmac.new(key.encode(), b"pocket device " + part.encode(errors="replace"), hashlib.sha256).hexdigest()[:32]

    def device(self, token: str | None) -> str:
        """A name for the device that holds this cookie, or "" if it never signed in here."""
        part, _, mark = (token or "").partition(".")
        ok = bool(part and self.cfg.get("pin")) and hmac.compare_digest(mark.encode(errors="replace"), self._mark(part).encode())
        return "device " + part if ok else ""

    def locked_for(self, client: str = "", token: str | None = None) -> float:
        device = self.device(token)
        t = self.tries.get(device or client)
        until = max(t.until if t else 0.0, 0.0 if device else self.strangers.until)
        return max(0.0, until - self.clock())

    def sign_in(self, pin: str, client: str = "", token: str | None = None) -> tuple[str | None, str]:
        """(session token, error). `client` is where the request came from, `token` the cookie it already had."""
        with self.lock:
            now, device = self.clock(), self.device(token)
            wait = self.locked_for(client, token)
            if wait > 0:
                return None, f"too many wrong PINs: locked for {int(wait // 60) + 1} more min"
            if not check_pin(pin, self.cfg.get("pin")):
                self.tries = {k: t for k, t in self.tries.items() if not t.stale(now)}
                over = self.tries.setdefault(device or client, Tries(TRIES)).wrong(now)
                if not device:
                    over = self.strangers.wrong(now) or over
                return None, "too many wrong PINs: sign-in is locked for a while" if over else "wrong PIN"
            self.tries.pop(device or client, None)
            part = secrets.token_urlsafe(32)
            new = f"{part}.{self._mark(part)}"
            self.sessions[new] = {"csrf": secrets.token_urlsafe(24), "at": now, "project": ""}
            return new, ""

    def session(self, token: str | None) -> dict | None:
        with self.lock:
            s = self.sessions.get(token or "")
            if not s:
                return None
            if self.clock() - s["at"] > float(self.cfg.get("session_hours") or 12) * 3600:
                self.sessions.pop(token, None)
                return None
            return s

    def sign_out(self, token: str | None) -> None:
        with self.lock:
            self.sessions.pop(token or "", None)


# ── the board, with no screen ────────────────────────────────────────
def task_commits(tasks, tickets) -> dict[str, str]:
    """Task id → the commit to look at for it, from the board's own rows; tasks without one are left out.

    A landed task has the commit that landed. One still in flight has what its
    builder submitted in the current cycle: after a failed check there is
    nothing to show again until the next build is handed in.
    """
    out: dict[str, str] = {}
    cycles: dict = {}
    for t in tasks if isinstance(tasks, list) else []:
        if not isinstance(t, dict):
            continue
        if t.get("state") != "LANDED":
            cycles[t.get("id")] = int(t.get("cycle_number") or 1)
        elif sha := pocket_rich.valid_sha(t.get("landed_commit_sha")):
            out[str(t.get("id"))] = sha
    built = [k for k in tickets if isinstance(k, dict) and k.get("role") == "builder"] if isinstance(tickets, list) else []
    for k in sorted(built, key=lambda k: parse_ts(k.get("updated_at")) or 0.0):     # the last one submitted wins
        sha = pocket_rich.valid_sha(k.get("commit_sha"))
        if sha and cycles.get(k.get("task_id")) == int(k.get("cycle_number") or 1):
            out[str(k["task_id"])] = sha
    return out


class PhoneBoard(Board):
    """The same read-only board, keeping two things the desktop panels do not show: commits and open proposals."""

    def _digest(self, project, boot, tickets, tasks, *rest) -> dict:
        snap = super()._digest(project, boot, tickets, tasks, *rest)
        ideas = [p for p in boot.get("open_proposals") or [] if isinstance(p, dict)]
        snap["commits"] = task_commits(tasks, tickets)
        snap["proposals"] = {"open": len(ideas), "waiting": sum(p.get("status") == "HEAD_REVIEWED" for p in ideas)}
        return snap


class Desk:
    """A cockpit that draws nothing: the same data and the same rules, read by the phone."""

    def __init__(self, project: str, note: str = ""):
        from .cockpit import Cockpit
        from .vitals import Vitals
        self.args = argparse.Namespace(project=project, role="", view="mission")
        self.board = PhoneBoard(project, note=note)
        self.canvas = None
        self.vitals = Vitals()
        self.lock = threading.RLock()
        self.turn = threading.RLock()       # held while one request looks at, or acts on, its own project
        self.ck = Cockpit(self)
        self._stop = threading.Event()
        self._pump = threading.Thread(target=self._loop, name="pocket-desk", daemon=True)

    def start(self) -> None:
        self.board.start()
        self.vitals.start()
        self.ck.start()
        self._pump.start()

    def stop(self) -> None:
        self._stop.set()
        self.ck.stop()
        self.board.stop()
        self.vitals.stop()

    def _loop(self) -> None:
        while not self._stop.wait(0.5):
            with self.lock:
                try:
                    self.ck._sync(time.time())
                except Exception:
                    pass

    # ── reading ──────────────────────────────────────────────────────
    @contextlib.contextmanager
    def on(self, name: str):
        """This desk pointed at one project, for as long as the block runs. Yields "" or why that cannot be.

        The board under it shows one project at a time, and two phones (or two tabs) may be looking at two. So a
        request always says which project it means, and no other request can change it halfway.
        """
        with self.turn:
            why = self.select(name) if name else "say which project"
            with self.lock:
                self.ck._sync(time.time())      # its agents and what waits on the Owner, not the last project's
                p = self.ck.project
                if not why and (p is None or p.name != name):
                    why = "that project went away: try again"
            yield why

    def current(self) -> str:
        """The project on the desk now: where a phone starts that has not opened one yet."""
        with self.lock:
            return self.ck.project.name if self.ck.project else ""

    def select(self, name: str, settle: float = 5.0) -> str:
        """Point the desk at a project, and wait (briefly) until the board has fetched it,
        so the phone never shows one project's name over another project's data."""
        with self.lock:
            ck = self.ck
            p = next((p for p in ck.projects if p.name == name), None)
            if not p:
                return "no such project"
            if ck.project is p:
                return ""
            ck._activate(p, remember=False)      # the desktop board's "last opened" order is not changed by the phone
            if p.locked:
                return ""
            want = p.board_id or p.name
        end = time.monotonic() + settle
        while time.monotonic() < end:
            with self.lock:
                ck._sync(time.time())
                snap = ck.board.snap
                if snap.get("project_id") == want and snap.get("fetched"):
                    return ""
            time.sleep(0.05)
        return ""

    def state(self, allow: dict) -> dict:
        from .cockpit import deck
        with self.lock:
            ck, now = self.ck, time.time()
            ck._sync(now)
            p, snap = ck.project, ck.board.snap
            head = snap.get("head")
            vit = ck.vitals()
            net = vit.get("net") or {}
            src = (ck.usage.snap.get("sources") or {})
            d = deck(snap, now) if snap.get("tasks") is not None else {"cols": {}, "lanes": [], "paused": {}, "engine": False}
            eta = ck._eta(snap, now)
            commits = snap.get("commits") or {}         # every "commit_sha" below: something /api/diff can open, or ""
            out = {
                "now": now, "allow": allow, "tmux": bool(agents.tmux_bin()),
                "project": {"name": p.name if p else "", "id": (p.board_id if p else "") or "", "locked": bool(p and p.locked),
                            "title": snap.get("project") or (p.name if p else ""), "ok": bool(snap.get("ok")),
                            "note": snap.get("note") or snap.get("error") or ""},
                "projects": [{"name": q.name, "tier": q.tier, "locked": q.locked, "sandbox": "" if q.locked else q.sandbox,
                              "board": bool(q.board_id), "running": 0 if q.locked else ck.tracker.running_count(q.name),
                              "active": q is p} for q in ck.projects],
                "head": {k: head.get(k) for k in ("agent", "model", "status", "expires", "heartbeat")} if head else None,
                "counts": snap.get("counts") or {}, "eta": eta[0] if eta else None,
                "owner": [{"id": o["id"], "kind": o["kind"], "level": o["level"], "title": o["title"],
                           "body": o["body"], "task": o.get("task") or "",
                           "commit_sha": commits.get(o.get("task"), "")} for o in ck.oq],
                "agents": [self._agent(r, p, commits) for r in ck.rows] if p and not p.locked else [],
                "alerts": {"total": (snap.get("alerts") or {}).get("total", 0),
                           "top": [{"sev": a["sev"], "summary": a["summary"], "ts": a["ts"]}
                                   for a in ((snap.get("alerts") or {}).get("top") or [])[:12]]},
                "net": {"state": net.get("state") or "", "iface": net.get("iface") or "", "down": net.get("down"),
                        "up": net.get("up")} if net else None,
                "machine": {"cpu": vit.get("cpu"), "cpu_temp": vit.get("cpu_temp"), "mem_used": vit.get("mem_used"),
                            "mem_total": vit.get("mem_total"), "disk": (vit.get("disk") or {}).get("pct")},
                "usage": [{"key": k, "label": src[k]["label"], "h5": src[k]["5h"]["work"], "today": src[k]["today"]["work"],
                           "burn": src[k]["burn"]} for k in U.SOURCES if k in src],
                "budgets": [{"label": b["label"], "unit": b["unit"], "frac": b["frac"], "level": b["level"]}
                            for b in notify.budget_state(ck.usage.snap, ck.notifier.cfg)],
                "deck": {"engine": bool(d.get("engine")), "lanes": d.get("lanes") or [], "paused": sorted(d.get("paused") or {}),
                         "cols": {k: [{"id": c["id"], "title": c["title"], "lane": c["lane"], "priority": c["priority"],
                                       "sub": c["sub"], "ready": bool(c.get("ready")), "waiting": c.get("waiting") or [],
                                       "commit_sha": commits.get(c["id"], "")}
                                      for c in cards[:40]] for k, cards in (d.get("cols") or {}).items()}},
                "roots": [{"id": s["id"], "status": s["status"], "summary": s["summary"], "task": s["task"]}
                          for s in snap.get("root_scripts") or []][:10],
                "proposals": snap.get("proposals") or {"open": 0, "waiting": 0},
                "catalog": self._catalog(p) if p and not p.locked and allow.get("agents") else [],
            }
            return out

    def _agent(self, r: dict, p, commits: dict) -> dict:
        s, t, hl = r["session"], r["ticket"], r["health"] or {}
        role = (s or {}).get("role") or r["short"]
        tm = bool(s and s.get("tmux") and s.get("running") and s["tmux"] in self.ck.tracker.tmux)
        return {"key": r["key"], "name": r["name"], "role": role, "running": bool(s and s.get("running")),
                "sandbox": (s or {}).get("sandbox") or "", "badge": hl.get("badge") or "", "state": hl.get("state") or "",
                "working": hl.get("working") or "", "tmux": tm, "detached": self.ck.tracker.detached(p.name, role),
                "ctx": (r.get("ctx") or {}).get("context_pct"),
                "ticket": {"id": t["id"], "task": t["task"], "title": t["title"], "status": t["status"],
                           "agent": t["agent"], "commit_sha": commits.get(t["task"], "")} if t else None}

    def _catalog(self, p) -> list[dict]:
        out = []
        for e in agents.CATALOG:
            if e.kind == "quick":
                continue                    # a terminal or a file manager is no use from a phone
            pl = agents.plan(e, p, False, False, "", p.run, True)
            ok = pl.ok and pl.persist
            out.append({"key": e.key, "label": e.label, "group": e.group, "ok": ok, "second": e.second_ok,
                        "why": pl.why if not pl.ok else "" if pl.persist else "tmux is off or not installed",
                        "sandbox": pl.sandbox, "running": self.ck.tracker.running(p.name, pl.role)})
        return out

    def feed(self, tab: str, limit: int = 60) -> list[dict]:
        with self.lock:
            ck = self.ck
            p = ck.project
            if not p or p.locked:
                return []
            old = ck.tab
            ck.tab = tab if tab in ("all", "head", "alerts") or tab.startswith("agent:") else "all"
            try:
                msgs = ck._filter(ck.board.snap)[:limit]
            finally:
                ck.tab = old
            return [{"id": m["id"], "ts": m["ts"], "role": m["role"], "author": m["author"], "task": m["task"],
                     "channel": m["channel"], "body": m["full"]} for m in msgs]

    def root(self, script_id: str) -> dict | None:
        """A staged root script, to read. Its text and whether it still matches the staged hash."""
        with self.lock:
            s = next((s for s in self.ck.board.snap.get("root_scripts") or [] if s["id"] == script_id), None)
        if not s:
            return None
        info = actions.inspect_script(s["path"], s.get("sha256") or "")
        return {"id": s["id"], "status": s["status"], "summary": s["summary"], "path": s["path"], "pinned": info["pinned"],
                "actual": info["actual"], "match": info["match"], "error": info["error"], "lines": info["head"][:300]}

    # ── agents ───────────────────────────────────────────────────────
    def launch(self, key: str, second: bool) -> tuple[bool, str]:
        with self.lock:
            p = self.ck.project
            e = agents.BY_KEY.get(key)
            if not p or p.locked or not e or e.kind == "quick":
                return False, "that cannot be started from the phone"
            pl = agents.plan(e, p, bool(second and e.second_ok), False, "", p.run, True)
            if not pl.ok:
                return False, pl.why
            if not pl.persist:
                return False, "tmux is off or not installed: an agent started with no window could not be reached again"
            if self.ck.tracker.running(p.name, pl.role):
                return False, f"{pl.role} is already running in {p.name}"
            # No window: the agent starts in a detached session and the desktop board can Attach to it.
            cmd = [*agents.tmux_base(), "new-session", "-d", "-s", agents.tmux_session(p.name, pl.role), "-x", "200", "-y", "50",
                   "-c", p.path, *pl.argv]
            err = _run(cmd)
            self.ck.tracker.poke()
            return (False, err) if err else (True, f"Started {e.label} [{pl.sandbox.upper()}] in {p.name}.")

    def nudge(self, key: str) -> tuple[bool, str]:
        with self.lock:
            p = self.ck.project
            r = next((r for r in self.ck.rows if r["key"] == key), None)
            if not p or not p.board_id or not r:
                return False, "no such agent on a board project"
            who = r["ticket"]["agent"] if r["ticket"] and r["ticket"]["agent"] != "unclaimed" else r["short"]
            notify.emit_wake(p.board_id, f"agent:{who}", "nudge", "The Owner is checking in on you",
                             "Post a one-line status on the board, then carry on.", (r["ticket"] or {}).get("task", ""))
            return True, f"Wake sent to {who}."

    def stop_agent(self, role: str) -> tuple[bool, str]:
        """Ends an agent the board started in tmux. Nothing else can be stopped from here."""
        with self.lock:
            p = self.ck.project
            s = next((s for s in self.ck.tracker.sessions if p and s["project"] == p.name and s["role"] == role), None)
            if not p or p.locked or not s or not s.get("running") or not s.get("tmux"):
                return False, "only an agent the board started in tmux can be stopped from the phone"
            if s["tmux"] != agents.tmux_session(p.name, role) or s["tmux"] not in agents.tmux_sessions():
                return False, "its tmux session is not there any more"
            err = _run([*agents.tmux_base(), "kill-session", "-t", "=" + s["tmux"]])
            self.ck.tracker.poke()
            return (False, err) if err else (True, f"Stopped {role} in {p.name}.")

    # ── Owner commands: built here, run by OwnerRun, confirmed by the Owner's typed code ──
    def owner_args(self, kind: str, d: dict) -> tuple[list[str] | None, str, str]:
        """(arguments, permission needed, error)."""
        with self.lock:
            ck = self.ck
            p, snap = ck.project, ck.board.snap
            if not p or not p.board_id or p.locked:
                return None, "", "this project is not on the board"
            text = lambda k, n: clean(str(d.get(k) or ""), n)          # noqa: E731
            if kind == "post":
                body, channel, target = text("body", 2000), str(d.get("channel") or "owner"), str(d.get("target") or "@head")
                known = {"@head", "@all"} | {"@" + r["ticket"]["agent"] for r in ck.rows
                                            if r["ticket"] and r["ticket"]["agent"] != "unclaimed"}
                if not body or channel not in CHANNELS or target not in known:
                    return None, "", "a message needs text, a known channel and a known recipient"
                if target.lower() not in body.lower():
                    body = f"{target} {body}"
                task = next((r["ticket"]["task"] for r in ck.rows if r["ticket"] and "@" + r["ticket"]["agent"] == target), "")
                return actions.post_args(p.board_id, channel, body, task), "messages", ""
            if kind == "unhold":
                item = next((o for o in ck.oq if o["kind"] == "unhold" and o["id"] == d.get("task")), None)
                if not item:
                    return None, "", "that task is not held for you"
                return actions.unhold_args(item["id"], text("note", 300) or "Released by the Owner from the phone"), "owner", ""
            if kind == "token":
                action, ttl = str(d.get("action") or ""), str(d.get("ttl") or "30m")
                targets = [clean(str(t), 200) for t in (d.get("targets") or []) if str(t).strip()][:6]
                if action not in actions.UNLOCK_ACTIONS or ttl not in TTLS or not targets or not text("reason", 200):
                    return None, "", "a token needs an action, at least one target, a lifetime and a reason"
                if any(path_locked(t) for t in targets):
                    return None, "", "a locked path can never be unlocked from here"
                return actions.unlock_args(p.board_id, action, targets, text("reason", 200), ttl, text("task", 20)), "owner", ""
            if kind == "lane":
                lane = str(d.get("lane") or "")
                lanes = set((ck._deck or {}).get("lanes") or []) | {str(l.get("lane")) for l in (snap.get("queue") or {}).get("lanes") or []}
                if lane not in lanes:
                    return None, "", "no such lane"
                return actions.lane_args(p.board_id, lane, bool(d.get("pause")), text("reason", 200)), "owner", ""
            return None, "", "unknown action"


def _run(cmd: list[str]) -> str:
    """Run one command (or, in a dry run, write it down). Returns an error message or ""."""
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    if dry:
        with open(dry, "a") as f:
            f.write(shlex.join(cmd) + "\n")
        return ""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)[:160]
    return "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[:160] or f"exit {r.returncode}"


# ── the web server ───────────────────────────────────────────────────
class Pocket:
    """Everything one running server needs: settings, sign-in, the desk, Owner commands in flight."""

    def __init__(self, cfg: dict, desk, audit_path: str | None = None):
        self.cfg, self.desk = cfg, desk
        self.gate = Gate(cfg)
        self.runs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.audit_path = audit_path or os.path.join(state_dir(), "pocket-audit.log")
        self.rich = pocket_rich.context_for(desk)       # diffs, proposals, sparklines; keeps the vitals history

    def close(self) -> None:
        self.rich.close()

    def audit(self, who: str, action: str, detail: str, ok: bool) -> None:
        try:
            os.makedirs(os.path.dirname(self.audit_path), mode=0o700, exist_ok=True)
            fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "who": who, "action": action,
                                    "detail": clean(detail, 300), "ok": ok}) + "\n")
        except OSError:
            pass

    # Owner commands: start → (code shown, Owner types it) → done
    def owner_start(self, kind: str, d: dict, who: str, project: str) -> dict:
        with self.desk.on(project) as why:
            args, need, err = (None, "", why) if why else self.desk.owner_args(kind, d)
        if not args:
            return {"ok": False, "error": err}
        if not self.cfg["allow"].get(need):
            return {"ok": False, "error": f"not allowed from the phone ({ALLOW_WORDS[need]}): turn it on with --pocket-setup"}
        with self.lock:
            for rid, r in list(self.runs.items()):        # one at a time; an unanswered one is dropped
                r["run"].cancel("superseded")
                self.runs.pop(rid, None)
            run = actions.OwnerRun(args, kind, self.desk.ck.cli).start()
            rid = secrets.token_urlsafe(12)
            self.runs[rid] = {"run": run, "kind": kind, "who": who}
        end = time.monotonic() + 10
        while run.poll() == "starting" and time.monotonic() < end:
            time.sleep(0.05)
        return self._owner_view(rid)

    def owner_code(self, rid: str, code: str) -> dict:
        with self.lock:
            r = self.runs.get(rid)
        if not r:
            return {"ok": False, "state": "done", "error": "that request is gone; start again"}
        run = r["run"]
        if run.poll() == "need_code":
            run.send_code(code)             # what the Owner typed on the phone, passed on as typed
        end = time.monotonic() + 20
        while run.poll() != "done" and time.monotonic() < end:
            time.sleep(0.05)
        return self._owner_view(rid)

    def owner_cancel(self, rid: str) -> dict:
        with self.lock:
            r = self.runs.pop(rid, None)
        if r:
            r["run"].cancel()
            self.audit(r["who"], "owner:" + r["kind"], "cancelled", False)
        return {"ok": True, "state": "done"}

    def _owner_view(self, rid: str) -> dict:
        r = self.runs[rid]
        run = r["run"]
        state = run.poll()
        out = {"id": rid, "state": state, "command": run.command, "ok": run.ok, "error": run.error}
        if state == "need_code":
            out.update(code=run.code, seconds=int(run.remaining()))
        if state == "done":
            with self.lock:
                self.runs.pop(rid, None)
            self.audit(r["who"], "owner:" + r["kind"], run.command if run.ok else f"{run.command} → {run.error}", run.ok)
            if run.ok:
                self.desk.board.refresh()
        return out          # the result itself (a token string, for one) is never sent


def make_handler(pk: Pocket):
    cfg, desk, gate = pk.cfg, pk.desk, pk.gate

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "nyxus-pocket"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = IDLE

        def log_message(self, *a) -> None:
            pass

        # ── plumbing ────────────────────────────────────────────────
        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: dict, code: int = 200, extra: dict | None = None) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json", extra)

        def _proxied(self, name: str) -> str:
            """A header only tailscaled may set, or "". Said twice, or by some other program, it counts for nothing."""
            said = self.headers.get_all(name) or []
            if len(said) != 1 or not from_proxy(self.client_address, self.connection.getsockname(), str(cfg.get("proxy_user") or PROXY_USER)):
                return ""
            return said[0].strip()

        def _login(self) -> str:
            return self._proxied("Tailscale-User-Login").lower()

        def _who(self) -> str:
            return self._login() or self.client_address[0]

        def _client(self) -> str:
            """Where this request comes from, for counting wrong PINs: the phone's own address when tailscaled gives it."""
            try:
                return str(ipaddress.ip_address(self._proxied("X-Forwarded-For").rsplit(",", 1)[-1].strip()))
            except ValueError:
                return self._who()

        def _refused(self) -> str:
            """Why this request is not even looked at, or ""."""
            if len(self.headers.get_all("Host") or []) != 1 or not host_ok(self.headers["Host"], cfg["hosts"]):
                return "unknown host"
            if cfg["allow_logins"] and self._login() not in cfg["allow_logins"]:
                if self.headers.get("Tailscale-User-Login") and not self._login():
                    return "the account name did not come from tailscaled (proxy_user in the settings)"
                return "this Tailscale account is not on the list"
            return ""

        def _length(self) -> int | None:
            """How long the body is. None: that is not said plainly, and whoever forwards requests to this server may
            read it differently from how it is read here."""
            said = self.headers.get_all("Content-Length") or ["0"]
            if self.headers.defects or "Transfer-Encoding" in self.headers or len(said) != 1 or not re.fullmatch("[0-9]{1,9}", said[0].strip()):
                return None
            return int(said[0])

        def _cookie(self) -> str | None:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return v
            return None

        def _session(self) -> dict | None:
            return gate.session(self._cookie())

        def _body(self) -> dict | None:
            """Read the whole body first, whatever is decided next, so a kept-alive
            connection never mistakes a leftover body for the next request. What
            cannot be read whole ends the connection."""
            n = self._length()
            if n is None or n > MAX_BODY:
                self.close_connection = True
                return None
            raw = self.rfile.read(n)
            if len(raw) < n:
                self.close_connection = True
                return None
            try:
                d = json.loads(raw or b"{}")
            except (ValueError, RecursionError):
                return None
            return d if isinstance(d, dict) else None

        # ── GET ─────────────────────────────────────────────────────
        def do_GET(self) -> None:  # noqa: N802
            if self._length() != 0:         # nothing here takes a body with a GET: left unread, it would be the next request
                self.close_connection = True
                return self._json({"error": "a GET request has no body here"}, 400)
            why = self._refused()
            if why:
                return self._json({"error": why}, 403)
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            static = {"/": (PAGE, "text/html; charset=utf-8"),
                      "/app.js": (APP_JS + pocket_rich.POCKET_RICH_JS, "text/javascript; charset=utf-8"),
                      "/app.css": (APP_CSS + pocket_rich.POCKET_RICH_CSS, "text/css; charset=utf-8"),
                      "/manifest.webmanifest": (MANIFEST, "application/manifest+json"),
                      "/icon.png": (icon_png(180), "image/png"), "/icon-512.png": (icon_png(512), "image/png")}
            if u.path in static:
                body, ctype = static[u.path]
                return self._send(200, body if isinstance(body, bytes) else body.encode(), ctype)
            if u.path == "/api/session":
                s = self._session()
                return self._json({"signed_in": bool(s), "csrf": s["csrf"] if s else "",
                                   "locked": int(gate.locked_for(self._client(), self._cookie()))})
            s = self._session()
            if not s:
                return self._json({"error": "sign in"}, 401)
            name = q["project"] = q.get("project") or s["project"]
            if u.path in pocket_rich.RICH_ROUTES and not (name and u.path.endswith("/sparklines")):
                # only ever after the session check above. These find the project by its name; the sparklines read the desk's.
                return self._send(*pocket_rich.handle_rich_route(u.path, q, pk.rich))
            name = name or desk.current()
            with desk.on(name) as why:
                if why and name:
                    return self._json({"error": why}, 404)
                if u.path == "/api/state":
                    s["project"] = name
                    return self._json(desk.state(cfg["allow"]))
                if u.path == "/api/feed":
                    return self._json({"messages": desk.feed(q.get("tab") or "all")})
                if u.path == "/api/root":
                    r = desk.root(q.get("id") or "")
                    return self._json(r, 200) if r else self._json({"error": "no such script"}, 404)
                if u.path in pocket_rich.RICH_ROUTES:
                    return self._send(*pocket_rich.handle_rich_route(u.path, q, pk.rich))
            self._json({"error": "not found"}, 404)

        # ── POST ────────────────────────────────────────────────────
        def do_POST(self) -> None:  # noqa: N802
            d = self._body()
            why = self._refused()
            if why:
                return self._json({"error": why}, 403)
            origins = self.headers.get_all("Origin") or []
            scheme = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
            if origins and not (len(origins) == 1 and origin_ok(origins[0], self.headers["Host"], scheme, cfg["hosts"])):
                return self._json({"error": "cross-site request"}, 403)
            if d is None:
                return self._json({"error": "bad request"}, 400)
            path, who = urlsplit(self.path).path, self._who()
            if path == "/api/login":
                token, err = gate.sign_in(str(d.get("pin") or ""), self._client(), self._cookie())
                pk.audit(who, "sign-in", err or "ok", bool(token))
                if not token:
                    return self._json({"ok": False, "error": err, "locked": int(gate.locked_for(self._client(), self._cookie()))}, 403)
                secure = "; Secure" if scheme == "https" else ""
                return self._json({"ok": True, "csrf": gate.sessions[token]["csrf"]}, 200, {
                    "Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={KNOWN_FOR}{secure}"})
            s = self._session()
            if not s:
                return self._json({"error": "sign in"}, 401)
            if not hmac.compare_digest((self.headers.get("X-Nyxus-Csrf") or "").encode(errors="replace"), s["csrf"].encode()):
                return self._json({"error": "stale page: reload"}, 403)
            if path == "/api/logout":
                gate.sign_out(self._cookie())
                return self._json({"ok": True}, 200, {"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0"})
            project = str(d.get("project") or s["project"])        # the page names it with every action
            if path == "/api/owner/start":
                return self._json(pk.owner_start(str(d.get("kind") or ""), d, who, project))
            if path == "/api/owner/code":
                return self._json(pk.owner_code(str(d.get("id") or ""), str(d.get("code") or "")[:32]))
            if path == "/api/owner/cancel":
                return self._json(pk.owner_cancel(str(d.get("id") or "")))
            if path.startswith("/api/agent/"):
                if not cfg["allow"].get("agents"):
                    return self._json({"ok": False, "error": f"not allowed from the phone ({ALLOW_WORDS['agents']}): "
                                                             "turn it on with --pocket-setup"})
                verb = path.rsplit("/", 1)[1]
                if verb not in ("launch", "nudge", "stop") or verb == "stop" and d.get("confirm") is not True:
                    return self._json({"error": "not found"}, 404)
                with desk.on(project) as why:
                    ok, msg = (False, why) if why else \
                        desk.launch(str(d.get("key") or ""), bool(d.get("second"))) if verb == "launch" else \
                        desk.nudge(str(d.get("key") or "")) if verb == "nudge" else desk.stop_agent(str(d.get("role") or ""))
                pk.audit(who, "agent:" + verb, f"{project}: {d.get('key') or d.get('role')}: {msg}", ok)
                return self._json({"ok": ok, "message": msg} if ok else {"ok": False, "error": msg})
            self._json({"error": "not found"}, 404)

    return Handler


# ── the page ─────────────────────────────────────────────────────────
def _png(w: int, h: int, pixel) -> bytes:
    rows = b"".join(b"\x00" + b"".join(bytes(pixel(x, y)) for x in range(w)) for y in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


_ICONS: dict[int, bytes] = {}


def icon_png(size: int) -> bytes:
    """The home-screen icon: a ringed planet in plum on obsidian, drawn here (no image file, no network)."""
    if size in _ICONS:
        return _ICONS[size]
    c, r = size / 2, size * 0.27

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        dx, dy = x - c + 0.5, y - c + 0.5
        d = (dx * dx + dy * dy) ** 0.5
        # the ring: a tilted ellipse, in front of the planet below its middle
        rx, ry = dx * 0.94 + dy * 0.34, (dy * 0.94 - dx * 0.34) * 3.1
        ring = abs((rx * rx + ry * ry) ** 0.5 - size * 0.41) < size * 0.022
        if ring and (d > r or ry > 0):
            return (244, 240, 246)
        if d <= r:
            t = max(0.0, min(1.0, (dx + dy) / (2 * r) * 0.9 + 0.5))
            return (int(181 - 110 * t), int(38 - 26 * t), int(111 - 64 * t))
        return (3, 2, 3)
    _ICONS[size] = _png(size, size, pixel)
    return _ICONS[size]


MANIFEST = json.dumps({
    "name": "Nyxus Pocket", "short_name": "Nyxus", "start_url": "/", "display": "standalone",
    "background_color": "#030203", "theme_color": "#030203",
    "icons": [{"src": "/icon.png", "sizes": "180x180", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]})

PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#030203">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Nyxus">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icon.png">
<link rel="icon" href="/icon.png">
<link rel="stylesheet" href="/app.css">
<title>Nyxus Pocket</title>
</head><body>
<div id="app"></div>
<script src="/app.js"></script>
</body></html>
"""

APP_CSS = """
:root{--bg:#030203;--glass:#150613;--edge:#3a0c27;--plum:#630e3c;--bright:#b5266f;--rose:#ff7eb6;--ink:#e9e4ec;
--muted:#a898ad;--faint:#6f6174;--white:#fff;--green:#7be28f;--amber:#e8a84c;--red:#ff4d5e}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.4 -apple-system,system-ui,"Segoe UI",Roboto,sans-serif}
body{padding:env(safe-area-inset-top) env(safe-area-inset-right) calc(72px + env(safe-area-inset-bottom)) env(safe-area-inset-left)}
#app{max-width:720px;margin:0 auto;padding:0 14px}
header{display:flex;align-items:center;gap:10px;padding:14px 0 10px;position:sticky;top:0;background:var(--bg);z-index:5}
header h1{font-size:13px;letter-spacing:.32em;margin:0;font-weight:700;color:var(--white);flex:1}
.chip{font-size:12px;padding:3px 9px;border-radius:999px;border:1px solid var(--edge);color:var(--muted);white-space:nowrap}
.chip.ok{color:var(--green)}.chip.warn{color:var(--amber)}.chip.bad{color:var(--red)}
select,input,textarea,button{font:inherit;color:var(--ink)}
select,input,textarea{width:100%;background:var(--glass);border:1px solid var(--edge);border-radius:12px;padding:13px 12px;outline:none}
select:focus,input:focus,textarea:focus{border-color:var(--bright)}
textarea{min-height:96px;resize:vertical}
button{background:var(--glass);border:1px solid var(--edge);border-radius:12px;padding:13px 16px;min-height:48px;font-weight:600}
button.go{background:var(--plum);border-color:var(--bright);color:var(--white)}
button.danger{border-color:var(--red);color:var(--red)}
button.small{min-height:40px;padding:8px 12px;font-size:14px}
button:disabled{opacity:.45}
.card{background:var(--glass);border:1px solid var(--edge);border-radius:16px;padding:14px;margin:12px 0}
.card h2{font-size:12px;letter-spacing:.14em;color:var(--muted);margin:0 0 10px;font-weight:700;display:flex;justify-content:space-between}
.card.owner{border-color:var(--rose)}
.row{display:flex;align-items:center;gap:10px;padding:10px 0;border-top:1px solid var(--edge)}
.row:first-of-type{border-top:0}
.grow{flex:1;min-width:0}.t{color:var(--white);font-weight:600;overflow-wrap:anywhere}.s{color:var(--muted);font-size:14px;overflow-wrap:anywhere}
.f{color:var(--faint);font-size:13px}
.dot{width:10px;height:10px;border-radius:50%;background:var(--faint);flex:none}
.dot.on{background:var(--green)}.dot.dead{background:var(--red)}.dot.idle{background:var(--amber)}.dot.loop{background:#e070e0}
.badge{font-size:11px;font-weight:700;padding:2px 7px;border-radius:6px;border:1px solid currentColor}
.badge.dead{color:var(--red)}.badge.idle{color:var(--amber)}.badge.loop{color:#e070e0}.badge.jail{color:#4fd6a0}.badge.host{color:var(--amber)}
.bar{height:10px;border-radius:5px;background:#2b0c22;overflow:hidden;display:flex}
.bar i{display:block;height:100%}
.btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.stat{background:#0c040b;border:1px solid var(--edge);border-radius:12px;padding:10px;text-align:center}
.stat b{display:block;font-size:22px;color:var(--white)}.stat span{font-size:12px;color:var(--muted)}
nav{position:fixed;left:0;right:0;bottom:0;display:flex;background:#0a0309;border-top:1px solid var(--edge);padding-bottom:env(safe-area-inset-bottom);z-index:6}
nav button{flex:1 1 auto;border:0;border-radius:0;background:none;color:var(--muted);min-height:60px;font-size:13px;padding:13px 4px;white-space:nowrap}
nav button.on{color:var(--white);box-shadow:inset 0 2px 0 var(--bright)}
nav button em{font-style:normal;color:var(--rose)}
.msg{padding:10px 0;border-top:1px solid var(--edge)}.msg:first-child{border-top:0}
.msg .who{font-weight:700;color:var(--white)}.msg .who.owner{color:#4fd6a0}.msg .who.head{color:var(--white)}.msg .who.system{color:var(--muted)}
.msg p{margin:4px 0 0;white-space:pre-wrap;overflow-wrap:anywhere}
.sheet{position:fixed;inset:0;background:rgba(3,2,3,.86);display:flex;align-items:flex-end;z-index:10}
.sheet>div{background:var(--glass);border:1px solid var(--bright);border-radius:20px 20px 0 0;padding:18px 16px calc(18px + env(safe-area-inset-bottom));width:100%;max-width:720px;margin:0 auto;max-height:88vh;overflow:auto}
.sheet h3{margin:0 0 10px;color:var(--white)}
.sheet.tall>div{height:92vh;max-height:92vh;padding-top:0;overscroll-behavior:contain}
.sheet-top{position:sticky;top:0;z-index:2;display:flex;align-items:center;gap:10px;margin:0 -16px;padding:12px 16px;background:var(--glass);border-bottom:1px solid var(--edge)}
.sheet-top h3{flex:1;min-width:0;margin:0;overflow-wrap:anywhere}
.code{font:700 34px/1.2 ui-monospace,Menlo,monospace;letter-spacing:.25em;color:var(--white);text-align:center;padding:12px;background:#0c040b;border-radius:12px;margin:10px 0}
pre{background:#0c040b;border:1px solid var(--edge);border-radius:12px;padding:10px;overflow:auto;font:12px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap;overflow-wrap:anywhere;margin:8px 0}
.toast{position:fixed;left:14px;right:14px;bottom:calc(76px + env(safe-area-inset-bottom));background:var(--plum);border:1px solid var(--bright);border-radius:12px;padding:12px 14px;z-index:20;color:var(--white)}
.toast.bad{background:#3a0a12;border-color:var(--red)}
.tabs{display:flex;gap:8px;overflow:auto;padding:4px 0 2px}.tabs button{white-space:nowrap}
.tabs button.on{border-color:var(--bright);color:var(--white)}
.rx-tile .rx-pills .chip{padding:2px 6px}
label{display:block;font-size:13px;color:var(--muted);margin:12px 0 6px}
.center{max-width:380px;margin:18vh auto 0;text-align:center}
.center h1{letter-spacing:.3em;font-size:16px;color:var(--white)}
"""

APP_JS = r"""
'use strict';
var ACTIONS = ['unlock_path', 'approve_delete', 'approve_system', 'waive_stage1_3party', 'reassign_specialist'];
var S = {view: 'now', tab: 'all', st: null, project: '', asking: null, feed: [], csrf: '', signed: false, sheet: null, toast: null, busy: false};
var app = document.getElementById('app'), drawn = null;      /* the sheet that is on the screen now */
function h(tag, props, kids) {
  var e = document.createElement(tag); props = props || {};
  for (var k in props) {
    if (k === 'on') { for (var ev in props.on) e.addEventListener(ev, props.on[ev]); }
    else if (k === 'cls') e.className = props[k];
    else if (k === 'style') props[k].split(';').forEach(function (d) { var i = d.indexOf(':');   /* CSSOM, so the strict CSP allows it */
      if (i > 0) e.style.setProperty(d.slice(0, i).trim(), d.slice(i + 1).trim()); });
    else if (props[k] !== false && props[k] != null) e[k] = props[k];
  }
  (Array.isArray(kids) ? kids : kids == null ? [] : [kids]).forEach(function (c) {
    if (c == null || c === false) return;
    e.appendChild(typeof c === 'object' ? c : document.createTextNode(String(c)));
  });
  return e;
}
function api(path, body) {
  var opt = {credentials: 'same-origin', headers: {}};
  if (body !== undefined) { opt.method = 'POST'; opt.headers['Content-Type'] = 'application/json';
    opt.headers['X-Nyxus-Csrf'] = S.csrf; opt.body = JSON.stringify(body); }
  return fetch(path, opt).then(function (r) {
    if (r.status === 401) { S.signed = false; draw(); throw new Error('sign in'); }
    return r.json();
  });
}
function toast(msg, bad) { S.toast = {msg: msg, bad: !!bad}; draw(); setTimeout(function () { S.toast = null; draw(); }, bad ? 6000 : 3500); }
function ago(ts) { if (!ts) return ''; var s = Math.max(0, Date.now() / 1000 - ts);
  return s < 60 ? Math.floor(s) + 's' : s < 3600 ? Math.floor(s / 60) + 'm' : s < 86400 ? Math.floor(s / 3600) + 'h' : Math.floor(s / 86400) + 'd'; }
function clock(ts) { return ts ? new Date(ts * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : ''; }
function human(n) { n = n || 0; return n >= 1e9 ? (n / 1e9).toFixed(1) + 'B' : n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e3 ? (n / 1e3).toFixed(0) + 'K' : String(Math.round(n)); }
function rate(b) { if (b == null) return '—'; return b >= 1e6 ? (b / 1e6).toFixed(1) + ' MB/s' : b >= 1e3 ? (b / 1e3).toFixed(0) + ' kB/s' : Math.round(b) + ' B/s'; }
function dur(s) { s = Math.max(0, Math.floor(s)); return s >= 86400 ? Math.floor(s / 86400) + 'd ' + Math.floor(s % 86400 / 3600) + 'h' : s >= 3600 ? Math.floor(s / 3600) + 'h ' + Math.floor(s % 3600 / 60) + 'm' : Math.max(1, Math.floor(s / 60)) + 'm'; }

function refresh(project) {
  if (!S.signed || S.asking && !project) return;               /* one question at a time: the board answers for one project at a time */
  if (project) S.project = project;
  var mine = S.asking = {};
  api('/api/state' + (S.project ? '?project=' + encodeURIComponent(S.project) : '')).finally(function () { if (S.asking === mine) S.asking = null; }).then(function (st) {
    if (st.error) { if (S.project) { S.project = ''; toast(st.error, true); } return; }
    if (S.project && st.project.name !== S.project) return;      /* the answer to an older question */
    S.project = st.project.name; S.st = st; if (!inUse()) draw();
    if (S.view === 'msgs') loadFeed();
  }).catch(function () {});
}
/* The project the thing on the screen is about: what every action says it is for. */
function here() { return S.sheet && S.sheet.project || (S.st ? S.st.project.name : ''); }
/* The three-second redraw waits while you type, read a long sheet or have text selected: it would take that away. */
function inUse() { var sh = S.sheet; return !!(sh && (sh.typing || sh.reading)) || String(window.getSelection()) !== ''; }
function loadFeed() { api('/api/feed?tab=' + encodeURIComponent(S.tab) + '&project=' + encodeURIComponent(here())).then(function (r) { S.feed = r.messages || []; if (!S.sheet) draw(); }).catch(function () {}); }

/* ── Owner actions: confirm → the board's code → done ── */
function owner(kind, params, title, lines) {
  S.sheet = {type: 'owner', step: 'confirm', kind: kind, params: params, title: title, lines: lines, project: here()}; draw();
}
function ownerGo() {
  var sh = S.sheet; sh.step = 'wait'; draw();
  var body = {kind: sh.kind, project: sh.project}; for (var k in sh.params) body[k] = sh.params[k];
  api('/api/owner/start', body).then(ownerStep).catch(function (e) { sh.step = 'done'; sh.error = String(e.message || e); draw(); });
}
function ownerStep(r) {
  var sh = S.sheet; if (!sh) return;
  sh.command = r.command || sh.command;
  if (r.state === 'need_code') { sh.step = 'code'; sh.id = r.id; sh.code = r.code; sh.typing = true; }
  else { sh.step = 'done'; sh.ok = !!r.ok; sh.error = r.error || ''; sh.typing = false; if (r.ok) refresh(); }
  draw();
}
function ownerCode(v) { var sh = S.sheet; sh.step = 'wait'; sh.typing = false; draw();
  api('/api/owner/code', {id: sh.id, code: v}).then(ownerStep).catch(function (e) { sh.step = 'done'; sh.error = String(e.message || e); draw(); }); }
function closeSheet() { var sh = S.sheet; if (sh && sh.type === 'owner' && sh.id && sh.step !== 'done') api('/api/owner/cancel', {id: sh.id}).catch(function () {});
  S.sheet = null; draw(); }

function agentDo(verb, body, okmsg) {
  body.project = body.project || here();
  api('/api/agent/' + verb, body).then(function (r) { toast(r.ok ? (r.message || okmsg) : r.error, !r.ok); refresh(); }).catch(function () {});
}

/* ── views ── */
function vLogin() {
  var pin = h('input', {type: 'password', inputMode: 'numeric', autocomplete: 'current-password', placeholder: 'PIN'});
  var err = h('p', {cls: 's'});
  function go() { fetch('/api/login', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({pin: pin.value})})
    .then(function (r) { return r.json(); }).then(function (r) {
      if (r.ok) { S.signed = true; S.csrf = r.csrf; refresh(); draw(); } else { err.textContent = r.error || 'no'; pin.value = ''; } }); }
  pin.addEventListener('keydown', function (e) { if (e.key === 'Enter') go(); });
  return h('div', {cls: 'center'}, [h('h1', {}, 'N Y X U S'), h('p', {cls: 's'}, 'Control Board · Pocket'), pin,
    h('div', {cls: 'btns'}, h('button', {cls: 'go', style: 'flex:1', on: {click: go}}, 'Unlock')), err]);
}
function chipNet(n) { if (!n) return null; var w = {online: ['online', 'ok'], limited: ['no internet', 'warn'], portal: ['sign-in page', 'warn'], offline: ['offline', 'bad']}[n.state] || [n.state, ''];
  return h('span', {cls: 'chip ' + w[1]}, 'net ' + w[0]); }
function vHeader(st) {
  var sel = h('select', {style: 'width:auto;max-width:46vw;padding:8px 10px', on: {change: function () { refresh(sel.value); }}},
    st.projects.map(function (p) { return h('option', {value: p.name, selected: p.active}, p.name + (p.running ? '  ●' : '')); }));
  return h('header', {}, [h('h1', {}, 'NYXUS'), chipNet(st.net), sel]);
}
function vOwner(st) {
  if (!st.owner.length) return h('div', {cls: 'card'}, [h('h2', {}, 'NEEDS OWNER'), h('div', {cls: 's'}, 'Nothing is waiting on you.')]);
  return h('div', {cls: 'card owner'}, [h('h2', {}, ['NEEDS OWNER', h('span', {}, String(st.owner.length))])].concat(st.owner.map(function (o) {
    var btn = null;
    if (o.kind === 'unhold') btn = h('button', {cls: 'small go', on: {click: function () { owner('unhold', {task: o.id}, 'Release ' + o.id, [o.title, o.body]); }}}, 'Release');
    else if (o.kind === 'root') btn = h('button', {cls: 'small', on: {click: function () { openRoot(o.id); }}}, 'Read');
    else if (o.kind === 'token') btn = h('button', {cls: 'small', on: {click: function () { tokenSheet(o); }}}, 'Token');
    else if (o.kind === 'message') btn = h('button', {cls: 'small', on: {click: function () { S.view = 'msgs'; S.tab = 'alerts'; loadFeed(); draw(); }}}, 'Open');
    return h('div', {cls: 'row'}, [h('div', {cls: 'grow'}, [h('div', {cls: 't'}, o.title), h('div', {cls: 's'}, o.body)]), diffBtn(o.commit_sha, o.task), btn]);
  })));
}
function vPipeline(st) {
  var c = st.counts, keys = [['QUEUED', '#8a1856'], ['BUILDING', '#b5266f'], ['STAGE_1_VERIFY', '#e08ab5'], ['STAGE_2_HEAD', '#ff7eb6'], ['HELD', '#e8a84c'], ['LANDED', '#fff']];
  var total = keys.reduce(function (a, k) { return a + (c[k[0]] || 0); }, 0) + (c.STAGED || 0);
  var landed = c.LANDED || 0;
  return h('div', {cls: 'card'}, [h('h2', {}, ['PIPELINE', h('span', {}, total ? Math.round(100 * landed / total) + '% landed' : '')]),
    h('div', {cls: 'bar'}, keys.slice().reverse().map(function (k) { return h('i', {style: 'width:' + (total ? 100 * (c[k[0]] || 0) / total : 0) + '%;background:' + k[1]}); })),
    h('div', {cls: 'stats', style: 'margin-top:10px'}, [['queued', (c.QUEUED || 0) + (c.STAGED || 0)], ['building', c.BUILDING || 0], ['verify', (c.STAGE_1_VERIFY || 0) + (c.STAGE_2_HEAD || 0)],
      ['held', c.HELD || 0], ['landed', landed], ['ETA', st.eta != null ? dur(st.eta) : '--']].map(function (x) { return h('div', {cls: 'stat'}, [h('b', {}, String(x[1])), h('span', {}, x[0])]); }))]);
}
function vHead(st) { var hd = st.head; if (!hd) return null;
  var left = hd.expires ? hd.expires - st.now : null;
  return h('div', {cls: 'card'}, [h('h2', {}, ['HEAD', h('span', {}, hd.status || '')]), h('div', {cls: 't'}, hd.agent), h('div', {cls: 's'}, (hd.model || '') + (left != null ? ' · lease ' + (left > 0 ? dur(left) + ' left' : 'EXPIRED') : ''))]); }
function vNow(st) {
  var m = st.machine || {};
  return [vOwner(st), vPipeline(st), vHead(st), NyxRich.panel('/fragment/sparklines?project=' + encodeURIComponent(st.project.name), 2500),
    h('div', {cls: 'card'}, [h('h2', {}, ['ALERTS', h('span', {}, st.alerts.total ? st.alerts.total + ' open' : 'all clear')])].concat(st.alerts.top.slice(0, 5).map(function (a) {
      return h('div', {cls: 'row'}, [h('span', {cls: 'dot ' + (a.sev === 'critical' ? 'dead' : '')}), h('div', {cls: 'grow s'}, a.summary), h('span', {cls: 'f'}, ago(a.ts))]); }))),
    h('div', {cls: 'card'}, [h('h2', {}, 'MACHINE'), h('div', {cls: 'stats'}, [['CPU temp', m.cpu_temp != null ? Math.round(m.cpu_temp) + '°C' : '—'], ['GB RAM', m.mem_total ? m.mem_used.toFixed(1) : '—'], ['disk', m.disk != null ? Math.round(m.disk) + '%' : '—']].map(function (x) {
      return h('div', {cls: 'stat'}, [h('b', {}, x[1]), h('span', {}, x[0])]); })),
      st.net ? h('div', {cls: 's', style: 'margin-top:10px'}, (st.net.iface || 'no link') + ' · ↓ ' + rate(st.net.down) + ' · ↑ ' + rate(st.net.up)) : null]),
    st.usage.length ? h('div', {cls: 'card'}, [h('h2', {}, ['USAGE', h('span', {}, 'local estimate')])].concat(st.usage.map(function (u) {
      return h('div', {cls: 'row'}, [h('div', {cls: 'grow'}, [h('div', {cls: 't'}, u.label), h('div', {cls: 's'}, '5h ' + human(u.h5) + ' · today ' + human(u.today) + ' · ' + human(u.burn) + '/h')])]); }),
      st.budgets.map(function (b) { return h('div', {cls: 'row'}, [h('div', {cls: 'grow'}, [h('div', {cls: 's'}, b.label + ' · ' + Math.round(100 * b.frac) + '% of 5h budget'),
        h('div', {cls: 'bar'}, h('i', {style: 'width:' + Math.min(100, 100 * b.frac) + '%;background:' + (b.level === 'critical' ? '#ff4d5e' : b.level === 'warn' ? '#e8a84c' : '#b5266f')}))])]); }))) : null];
}
function vAgents(st) {
  var out = [];
  if (st.project.locked) return [h('div', {cls: 'card'}, [h('h2', {}, 'AGENTS'), h('div', {cls: 's'}, 'Locked folder: nothing is shown or started here.')])];
  out.push(h('div', {cls: 'card'}, [h('h2', {}, ['AGENTS & LANES', h('span', {}, st.project.name)])].concat(st.agents.length ? st.agents.map(function (a) {
    var cls = a.state === 'dead' ? 'dead' : a.state === 'loop' ? 'loop' : a.state === 'idle' ? 'idle' : (a.running || (a.ticket && a.ticket.status === 'ACTIVE')) ? 'on' : '';
    var btns = [];
    if (a.ticket) btns.push(h('button', {cls: 'small', on: {click: function () { composeTo('@' + a.ticket.agent); }}}, 'Message'), diffBtn(a.ticket.commit_sha, a.ticket.task));
    if (st.allow.agents && st.project.id) btns.push(h('button', {cls: 'small', on: {click: function () { agentDo('nudge', {key: a.key}, 'Wake sent.'); }}}, 'Nudge'));
    if (st.allow.agents && a.tmux) btns.push(h('button', {cls: 'small danger', on: {click: function () { stopSheet(a); }}}, 'Stop'));
    return h('div', {cls: 'row', style: 'align-items:flex-start'}, [h('span', {cls: 'dot ' + cls, style: 'margin-top:7px'}), h('div', {cls: 'grow'}, [
      h('div', {cls: 't'}, [a.name, ' ', a.sandbox ? h('span', {cls: 'badge ' + a.sandbox}, a.sandbox.toUpperCase()) : null, ' ', a.badge ? h('span', {cls: 'badge ' + a.state}, a.badge) : null]),
      h('div', {cls: 's'}, a.ticket ? a.ticket.id + ' → ' + a.ticket.task + '  ' + (a.ticket.title || '') : a.running ? 'running' : 'stopped'),
      h('div', {cls: 'f'}, [a.working ? '▸ ' + a.working + '  ' : '', a.ctx != null ? 'context ' + Math.round(a.ctx) + '%  ' : '', a.detached ? 'no window (survives logout)' : a.tmux ? 'in tmux' : ''].join('')),
      btns.length ? h('div', {cls: 'btns'}, btns) : null])]);
  }) : [h('div', {cls: 's'}, 'No agents on this project right now.')])));
  if (st.allow.agents) out.push(h('div', {cls: 'card'}, [h('h2', {}, 'START AN AGENT')].concat(st.tmux ? st.catalog.map(function (e) {
    return h('div', {cls: 'row'}, [h('div', {cls: 'grow'}, [h('div', {cls: 't'}, e.label), h('div', {cls: 's'}, e.ok ? (e.running ? 'running' : e.sandbox.toUpperCase() + ' · runs in tmux, no window') : e.why)]),
      h('button', {cls: 'small go', disabled: !e.ok || e.running, on: {click: function () { launchSheet(e); }}}, 'Start')]); })
    : [h('div', {cls: 's'}, 'tmux is off or not installed on the computer, so agents are not started from the phone: one with no window could not be reached again.')])));
  else out.push(h('div', {cls: 'card'}, [h('h2', {}, 'START / STOP'), h('div', {cls: 's'}, 'Starting and stopping agents from the phone is off. Turn it on at the computer: nyxus-board-32 --pocket-setup')]));
  return out;
}
function vMsgs(st) {
  var tabs = [['all', 'All'], ['head', 'Head'], ['alerts', 'Alerts']].concat(st.agents.filter(function (a) { return a.ticket; }).map(function (a) { return ['agent:' + a.key, a.role]; }));
  return [h('div', {cls: 'tabs'}, tabs.map(function (t) { return h('button', {cls: 'small' + (S.tab === t[0] ? ' on' : ''), on: {click: function () { S.tab = t[0]; loadFeed(); draw(); }}}, t[1]); })),
    st.project.id ? h('div', {cls: 'btns'}, h('button', {cls: 'go', style: 'flex:1', on: {click: function () { composeTo('@head'); }}}, 'Write a message')) : h('div', {cls: 'card s'}, 'This project is not on the board: no message board.'),
    h('div', {cls: 'card'}, S.feed.length ? S.feed.map(function (m) {
      return h('div', {cls: 'msg'}, [h('span', {cls: 'who ' + m.role}, m.author), h('span', {cls: 'f'}, '  ' + clock(m.ts) + (m.task ? ' · ' + m.task : '') + (m.channel && m.channel !== 'board' ? ' · ' + m.channel : '')), h('p', {}, m.body)]); })
      : h('div', {cls: 's'}, 'No messages here yet.'))];
}
function vQueue(st) {
  var names = [['staged', 'STAGED / QUEUED'], ['building', 'BUILDING'], ['verify', 'STAGE 1 VERIFY'], ['head', 'STAGE 2 HEAD'], ['landed', 'LANDED']];
  var out = [];
  if (st.deck.lanes.length) out.push(h('div', {cls: 'card'}, [h('h2', {}, 'LANES')].concat(st.deck.lanes.map(function (l) {
    var paused = st.deck.paused.indexOf(l) >= 0;
    return h('div', {cls: 'row'}, [h('div', {cls: 'grow'}, [h('span', {cls: 't'}, l), h('span', {cls: 's'}, paused ? '  paused' : '  open')]),
      st.allow.owner && st.deck.engine ? h('button', {cls: 'small', on: {click: function () { owner('lane', {lane: l, pause: !paused, reason: 'Paused by the Owner from the phone'}, (paused ? 'Resume ' : 'Pause ') + l + ' lane', [paused ? 'Builders on this lane may claim work again.' : 'No new ticket is claimed on this lane until you resume it.']); }}}, paused ? 'Resume' : 'Pause') : null]); }))));
  names.forEach(function (n) { var cards = st.deck.cols[n[0]] || [];
    out.push(h('div', {cls: 'card'}, [h('h2', {}, [n[1], h('span', {}, String(cards.length))])].concat(cards.length ? cards.slice(0, n[0] === 'landed' ? 8 : 30).map(function (c) {
      return h('div', {cls: 'row'}, [h('div', {cls: 'grow'}, [h('div', {cls: 't'}, c.id + (c.priority === 1 ? '  P1' : '') + '  ' + c.title), h('div', {cls: 's'}, c.lane + ' · ' + c.sub)]), diffBtn(c.commit_sha, c.id)]); }) : [h('div', {cls: 's'}, 'nothing here')]))); });
  return out;
}

function vProposals(st) {
  if (st.project.locked) return [h('div', {cls: 'card'}, [h('h2', {}, 'PROPOSALS'), h('div', {cls: 's'}, 'Locked folder: nothing is shown here.')])];
  if (!st.project.id) return [h('div', {cls: 'card'}, [h('h2', {}, 'PROPOSALS'), h('div', {cls: 's'}, 'This project is not on the board: no proposals.')])];
  return [NyxRich.panel('/fragment/proposals?project=' + encodeURIComponent(st.project.name), 60000)];
}

/* ── sheets ── */
function diffBtn(sha, task) { return sha ? h('button', {cls: 'small', ariaLabel: 'Diff of ' + task, on: {click: function () {
  S.sheet = {type: 'diff', sha: sha, task: task, project: S.st.project.name, reading: true}; draw(); }}}, 'Diff') : null; }
function vDiff(sh) {
  var p = NyxRich.diff(sh.project, sh.sha);
  if (!p.rxHtml) NyxRich.panel(p.rxPath, 2500);      /* the last try got no answer: ask again */
  return [h('div', {cls: 'sheet-top'}, [h('h3', {}, sh.task), h('button', {cls: 'small', on: {click: closeSheet}}, 'Close')]), p];
}
function composeTo(target) { S.sheet = {type: 'compose', target: target, channel: 'owner', typing: true, project: here()}; draw(); }
function vCompose(sh, st) {
  var who = ['@head', '@all'].concat(st.agents.filter(function (a) { return a.ticket && a.ticket.agent !== 'unclaimed'; }).map(function (a) { return '@' + a.ticket.agent; }));
  var to = h('select', {}, who.map(function (w) { return h('option', {value: w, selected: w === sh.target}, w); }));
  var ch = h('select', {}, ['owner', 'board', 'handoff', 'alert'].map(function (c) { return h('option', {value: c}, c); }));
  var body = h('textarea', {placeholder: 'Type or dictate your message…', value: sh.draft || ''});
  body.addEventListener('input', function () { sh.draft = body.value; });
  return [h('h3', {}, 'Message as Owner'), h('label', {}, 'To'), to, h('label', {}, 'Channel'), ch, h('label', {}, 'Message'), body,
    h('div', {cls: 'btns'}, [h('button', {cls: 'go', style: 'flex:1', on: {click: function () { if (!body.value.trim()) return;
      owner('post', {target: to.value, channel: ch.value, body: body.value.trim()}, 'Post as Owner', ['to ' + to.value + ' on the ' + ch.value + ' channel', body.value.trim()]); }}}, 'Send'),
      h('button', {on: {click: closeSheet}}, 'Cancel')])];
}
function vOwnerSheet(sh) {
  var kids = [h('h3', {}, sh.title)].concat((sh.lines || []).map(function (l) { return h('div', {cls: 's'}, l); }));
  if (sh.step === 'confirm') kids.push(h('div', {cls: 'f', style: 'margin-top:10px'}, 'This runs the real board command on your computer. The board will then ask for a one-time code.'),
    h('div', {cls: 'btns'}, [h('button', {cls: 'go', style: 'flex:1', on: {click: ownerGo}}, 'Confirm'), h('button', {on: {click: closeSheet}}, 'Cancel')]));
  else if (sh.step === 'wait') kids.push(h('div', {cls: 's', style: 'margin-top:14px'}, 'asking the board…'));
  else if (sh.step === 'code') { var inp = h('input', {autocapitalize: 'characters', autocomplete: 'off', autocorrect: 'off', spellcheck: false, placeholder: 'type the code'});
    inp.addEventListener('keydown', function (e) { if (e.key === 'Enter' && inp.value.trim()) ownerCode(inp.value); });
    kids.push(h('pre', {}, sh.command || ''), h('div', {cls: 's'}, 'Owner check. The board asks you to type this code:'), h('div', {cls: 'code'}, sh.code), inp,
      h('div', {cls: 'btns'}, [h('button', {cls: 'go', style: 'flex:1', on: {click: function () { if (inp.value.trim()) ownerCode(inp.value); }}}, 'Submit code'), h('button', {on: {click: closeSheet}}, 'Cancel')]));
    setTimeout(function () { inp.focus(); }, 50); }
  else kids.push(h('pre', {}, sh.command || ''), h('div', {cls: 't', style: 'margin-top:8px;color:' + (sh.ok ? '#7be28f' : '#ff4d5e')}, sh.ok ? 'Done. The board accepted it.' : (sh.error || 'Nothing was changed.')),
    h('div', {cls: 'btns'}, h('button', {style: 'flex:1', on: {click: closeSheet}}, 'Close')));
  return kids;
}
function tokenSheet(o) { S.sheet = {type: 'token', item: o, typing: true, project: here()}; draw(); }
function vToken(sh) {
  var action = h('select', {}, ACTIONS.map(function (a) { return h('option', {value: a}, a); }));
  var targets = h('input', {placeholder: 'ZONE:FABLE, quickshell/Theme.qml', autocapitalize: 'off', autocorrect: 'off', spellcheck: false});
  var ttl = h('select', {}, ['10m', '30m', '1h', '2h', '4h'].map(function (t) { return h('option', {value: t, selected: t === '30m'}, t); }));
  var reason = h('input', {value: 'Requested by ' + ((sh.item.title || '').split(' ')[0] || 'agent')});
  return [h('h3', {}, 'Mint an unlock token'), h('div', {cls: 's'}, sh.item.body), h('label', {}, 'Action'), action, h('label', {}, 'Targets (comma separated)'), targets,
    h('label', {}, 'Lives for'), ttl, h('label', {}, 'Reason'), reason,
    h('div', {cls: 'f', style: 'margin-top:8px'}, 'Single use. The token itself is never sent to the phone.'),
    h('div', {cls: 'btns'}, [h('button', {cls: 'go', style: 'flex:1', on: {click: function () {
      var ts = targets.value.split(',').map(function (x) { return x.trim(); }).filter(Boolean); if (!ts.length || !reason.value.trim()) return;
      owner('token', {action: action.value, targets: ts, ttl: ttl.value, reason: reason.value.trim(), task: sh.item.task || ''}, 'Mint unlock token', [action.value + ' · ' + ts.join(', '), 'for ' + ttl.value + ' · ' + reason.value.trim()]); }}}, 'Continue'),
      h('button', {on: {click: closeSheet}}, 'Cancel')])];
}
function openRoot(id) { api('/api/root?id=' + encodeURIComponent(id) + '&project=' + encodeURIComponent(here())).then(function (r) { S.sheet = {type: 'root', r: r, reading: true}; draw(); }).catch(function () {}); }
function vRoot(sh) { var r = sh.r;
  return [h('h3', {}, r.id + ' · staged root script'), h('div', {cls: 's'}, r.summary), h('label', {}, 'File'), h('pre', {}, r.path),
    h('label', {}, 'SHA-256 staged'), h('pre', {}, r.pinned || '(none)'), h('div', {cls: 't', style: 'color:' + (r.match ? '#7be28f' : '#ff4d5e')}, r.error ? r.error : r.match ? 'The file on disk matches the staged hash.' : 'The file on disk does NOT match the staged hash.'),
    h('label', {}, 'Contents'), h('pre', {}, (r.lines || []).join('\n')),
    h('div', {cls: 'f'}, 'Reading only. A root script is never run from the phone, and no decision on it is recorded from here: do that at the computer.'),
    h('div', {cls: 'btns'}, h('button', {style: 'flex:1', on: {click: closeSheet}}, 'Close'))];
}
function launchSheet(e) { S.sheet = {type: 'launch', e: e, project: here()}; draw(); }
function vLaunch(sh, st) { var e = sh.e; var second = h('input', {type: 'checkbox', style: 'width:auto'});
  return [h('h3', {}, 'Start ' + e.label + ' in ' + sh.project), h('div', {cls: 's'}, 'It starts on your computer inside tmux with no window' + (e.sandbox === 'jail' ? ', jailed to this project' : ', on the host') + '. The desktop board can Attach to it later.'),
    e.second ? h('label', {}, [second, ' Use the second Claude account']) : null,
    h('div', {cls: 'btns'}, [h('button', {cls: 'go', style: 'flex:1', on: {click: function () { var s2 = !!second.checked; closeSheet(); agentDo('launch', {key: e.key, second: s2, project: sh.project}, 'Started.'); }}}, 'Start'), h('button', {on: {click: closeSheet}}, 'Cancel')])];
}
function stopSheet(a) { S.sheet = {type: 'stop', a: a, project: here()}; draw(); }
function vStop(sh, st) { return [h('h3', {}, 'Stop ' + sh.a.name + '?'), h('div', {cls: 's'}, 'This ends its tmux session on your computer. Work it has not saved or committed is lost.' + (sh.a.ticket ? ' It holds ticket ' + sh.a.ticket.id + '.' : '')),
  h('div', {cls: 'btns'}, [h('button', {cls: 'danger', style: 'flex:1', on: {click: function () { var role = sh.a.role; closeSheet(); agentDo('stop', {role: role, confirm: true, project: sh.project}, 'Stopped.'); }}}, 'Stop it'), h('button', {on: {click: closeSheet}}, 'Keep it running')])]; }

function draw() {
  var kids = [];
  if (!S.signed) kids.push(vLogin());
  else if (!S.st) kids.push(h('div', {cls: 'center s'}, 'reading the board…'));
  else { var st = S.st;
    kids.push(vHeader(st));
    if (!st.project.ok && st.project.note) kids.push(h('div', {cls: 'card s'}, st.project.note));
    kids = kids.concat(S.view === 'now' ? vNow(st) : S.view === 'agents' ? vAgents(st) : S.view === 'msgs' ? vMsgs(st) : S.view === 'queue' ? vQueue(st) : vProposals(st));
    kids.push(h('div', {cls: 'btns', style: 'margin:18px 0'}, h('button', {cls: 'small', on: {click: function () { api('/api/logout', {}).then(function () { S.signed = false; S.st = null; draw(); }); }}}, 'Lock')));
    kids.push(h('nav', {}, [['now', 'Now', st.owner.length], ['agents', 'Agents', 0], ['msgs', 'Messages', 0], ['queue', 'Queue', 0], ['proposals', 'Proposals', st.proposals.waiting]].map(function (v) {
      return h('button', {cls: S.view === v[0] ? 'on' : '', on: {click: function () { S.view = v[0]; if (v[0] === 'msgs') loadFeed(); draw(); window.scrollTo(0, 0); }}}, [v[1], v[2] ? h('em', {}, ' ' + v[2]) : null]); })));
    if (S.sheet) { var sh = S.sheet; var inner = sh.type === 'owner' ? vOwnerSheet(sh) : sh.type === 'compose' ? vCompose(sh, st) : sh.type === 'token' ? vToken(sh) : sh.type === 'root' ? vRoot(sh) : sh.type === 'diff' ? vDiff(sh) : sh.type === 'launch' ? vLaunch(sh, st) : vStop(sh, st);
      kids.push(h('div', {cls: 'sheet' + (sh.type === 'diff' ? ' tall' : '')}, h('div', {}, inner))); }
  }
  if (S.toast) kids.push(h('div', {cls: 'toast' + (S.toast.bad ? ' bad' : '')}, S.toast.msg));
  var pane = app.querySelector('.sheet>div'), at = pane && S.sheet === drawn ? pane.scrollTop : 0;
  app.replaceChildren.apply(app, kids);
  if (at) app.querySelector('.sheet>div').scrollTop = at;      /* the same sheet again: stay where the reader was */
  drawn = S.sheet;
}
fetch('/api/session', {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (r) { S.signed = !!r.signed_in; S.csrf = r.csrf || ''; draw(); refresh(); }).catch(draw);
setInterval(function () { if (!document.hidden) refresh(); }, 3000);
document.addEventListener('visibilitychange', function () { if (!document.hidden) refresh(); });
"""


# ── command line ─────────────────────────────────────────────────────
def serve(cfg: dict, desk, port_hook=None) -> http.server.ThreadingHTTPServer:
    host, _, port = cfg["listen"].rpartition(":")
    host = "127.0.0.1" if host in ("localhost", "127.0.0.1") else "::1"
    pk = Pocket(cfg, desk)
    srv = http.server.ThreadingHTTPServer((host, int(port)), make_handler(pk))
    srv.daemon_threads = True
    srv.pocket = pk
    return srv


def setup() -> int:
    if not sys.stdin.isatty():
        print("nyxus pocket: --pocket-setup asks questions; run it in a terminal.", file=sys.stderr)
        return 2
    cfg = load_config()
    print("Nyxus Pocket setup. Nothing leaves this machine; the PIN is stored only as a salted scrypt hash in")
    print(f"  {config_path()}  (mode 0600)\n")
    while True:
        pin = getpass.getpass("Choose a PIN or passphrase (6 or more characters): ")
        why = pin_problem(pin)
        if why:
            print(f"  not that one: {why}")
            continue
        if getpass.getpass("Again: ") != pin:
            print("  they differ")
            continue
        break
    cfg["pin"] = hash_pin(pin)
    print("\nWhat may the phone do? Reading is always on once signed in.")
    for key in ("messages", "agents", "owner"):
        cur = cfg["allow"][key]
        ans = input(f"  Allow it to {ALLOW_WORDS[key]}? [{'Y/n' if cur else 'y/N'}] ").strip().lower()
        cfg["allow"][key] = cur if not ans else ans.startswith("y")
    ans = input("\nOnly allow these Tailscale accounts (comma separated e-mails; empty = any device on your tailnet): ").strip()
    cfg["allow_logins"] = [a.strip().lower() for a in ans.split(",") if a.strip()]
    save_config(cfg)
    print(f"\nSaved. Start it with:  nyxus-board-32 --pocket\nThen, once:  tailscale serve --bg {cfg['listen'].rsplit(':', 1)[1]}")
    return 0


def status() -> int:
    cfg = load_config()
    print(f"settings   {config_path()}")
    print(f"PIN        {'set' if cfg['pin'] else 'NOT SET (run --pocket-setup)'}")
    print(f"listens    {cfg['listen']}  (this machine only)")
    for key in ALLOW_DEFAULT:
        print(f"{key:<10} {'allowed' if cfg['allow'][key] else 'off'}  ({ALLOW_WORDS[key]})")
    print(f"accounts   {', '.join(cfg['allow_logins']) or 'any device on your tailnet'}")
    print(f"proxy      account names are believed from programs run by: {cfg['proxy_user']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nyxus-board-32 --pocket", description="Nyxus Pocket: the board on your phone.")
    ap.add_argument("--project", default=None,
                    help="board project (default: NYXUS_BOARD_PROJECT, else the registered project this folder "
                         "is in, else the board's most active project)")
    ap.add_argument("--listen", default=None, help="127.0.0.1:PORT (default from settings, or %s)" % DEFAULT_LISTEN)
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.listen:
        cfg["listen"] = args.listen
    if not cfg["pin"]:
        print("nyxus pocket: no PIN is set, so it will not start. Run:  nyxus-board-32 --pocket-setup", file=sys.stderr)
        return 2
    why = listen_problem(cfg["listen"])
    if why:
        print(f"nyxus pocket: {why}", file=sys.stderr)
        return 2
    pick = autoproject.resolve(args.project)
    desk = Desk(pick.project, note=pick.note)
    try:
        srv = serve(cfg, desk)
    except OSError as e:
        print(f"nyxus pocket: cannot listen on {cfg['listen']}: {e}", file=sys.stderr)
        return 1
    desk.start()
    port = cfg["listen"].rsplit(":", 1)[1]
    print(f"Nyxus Pocket is up on http://{cfg['listen']}/  (this machine only)")
    print(f"Reach it from your phone over Tailscale:  tailscale serve --bg {port}")
    print("Ctrl-C stops it.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        srv.pocket.close()
        desk.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
