"""Zero-stall alerts and wake-ups.

A read-only monitor: it looks at board snapshots (the same ones the panels
draw) and decides who needs to hear about what.

    The Owner hears (desktop notification, optional chime, the plum banner):
      1. an agent posts on the alert channel, mentions @owner, or asks for
         an unlock token or a decision
      2. a task is held for the Owner (two strikes, or escalated)
      3. a root script is staged (ROOT-xxxx)
      4. a task lands, or fails Stage 1 / Stage 2
      5. a working ticket goes quiet past the stall threshold
      6. the watchdog finds an agent dead, idle or looping

    Agents hear (a wake event in the spool that `nyxus-wake wait` and the
    session hook read):
      - the Owner writes to @head or to an agent
      - a build enters Stage 1 (the verifier lane wakes)
      - Stage 1 finishes, PASS or FAIL (the Head wakes; on FAIL the builder too)
      - the Head lease has under five minutes left
      - the watchdog raises an agent (the Head wakes)

Everything is keyed, so nothing is said twice, even across restarts; the
first look at a project is silent (history is not news); a burst is
rate-limited and summed up; quiet hours hold back everything but critical.
Nothing here writes to the board. The spool is a plain local file.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time

from .board import Board, BoardError, db_stamp, query
from .projects import config_dir, is_locked, runtime_dir, state_dir
from .textutil import ago, clean

DEFAULTS = {
    "desktop": True, "chime": True,
    "stall_minutes": 15, "idle_minutes": 6, "lease_warn_minutes": 5,
    "loop_failures": 4, "burn_minutes": 30, "burn_output_tokens": 150000,
    "quiet_hours": {"start": "", "end": ""},      # e.g. "23:00" – "07:00"; empty = never quiet
    "rate": {"burst": 4, "per_minute": 6},
    "landed": True,                                # tell me when a task lands
    # Budget warnings. Per source (claude-main, claude-2nd, codex, antigravity), a ceiling for
    # the rolling 5 hours, in tokens processed and/or estimated dollars. Empty = no warnings.
    #   "budgets": {"claude-main": {"tokens_5h": 40000000}, "claude-2nd": {"usd_5h": 60}}
    "budgets": {},
    "budget_warn_at": 0.8,                         # warn at 80 % of the ceiling, critical at 100 %
    # Phone notifications. OFF until you turn them on and give an address: this is the only
    # thing here that sends anything off this machine. See docs/COCKPIT-V2.md.
    "phone": {"enabled": False, "url": "", "token": "", "detail": "minimal", "levels": ["critical"]},
}
PHONE_WORDS = {"needs_owner": "a task is held for you", "strike2": "a task hit strike 2", "root_staged": "a root script waits for review",
               "message": "an agent is asking you", "agent_dead": "an agent stopped while holding a ticket",
               "agent_loop": "an agent may be stuck in a loop", "agent_idle": "an agent has stalled", "stalled": "a worker has gone quiet",
               "verdict_fail": "a verification failed", "landed": "a task landed", "budget": "a usage budget was crossed"}
ASK = re.compile(r"unlock[ _-]?token|owner (?:approval|decision|ok|sign-?off|unlock)|needs?[ _]owner|"
                 r"approve_(?:delete|system)|waiv(?:e|er)|awaiting (?:the )?owner|owner tty|joseph", re.I)
SEEN_MAX = 6000
SOUNDS = {"critical": "dialog-warning.oga", "warn": "message-new-instant.oga", "info": "message-new-instant.oga"}
SOUND_DIR = "/usr/share/sounds/freedesktop/stereo"
ROOT_OPEN = ("STAGED", "PENDING", "PROPOSED")


def load_config(path: str | None = None) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    path = path or os.environ.get("NYXUS_BOARD32_NOTIFY") or os.path.join(config_dir(), "notify.json")
    try:
        with open(path) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return cfg
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg and isinstance(v, dict) and isinstance(cfg[k], dict):
                cfg[k].update(v)
            elif k in cfg and isinstance(v, type(cfg[k])):
                cfg[k] = v
            elif k in cfg and isinstance(cfg[k], (int, float)) and isinstance(v, (int, float)) and not isinstance(v, bool):
                cfg[k] = v
    return cfg


def _hm(s: str) -> int | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(s or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m and int(m.group(1)) < 24 and int(m.group(2)) < 60 else None


def is_quiet(cfg: dict, now: float) -> bool:
    q = cfg.get("quiet_hours") or {}
    a, b = _hm(q.get("start")), _hm(q.get("end"))
    if a is None or b is None or a == b:
        return False
    lt = time.localtime(now)
    m = lt.tm_hour * 60 + lt.tm_min
    return a <= m < b if a < b else (m >= a or m < b)


def budget_state(summary: dict, cfg: dict) -> list[dict]:
    """How far each source is into its 5-hour ceiling. One row per configured ceiling, fullest first."""
    out = []
    warn_at = float(cfg.get("budget_warn_at") or 0.8)
    sources = (summary or {}).get("sources") or {}
    for src, lim in (cfg.get("budgets") or {}).items():
        five = (sources.get(src) or {}).get("5h")
        if not isinstance(lim, dict) or not five:
            continue
        for field, unit, used in (("tokens_5h", "tokens", five.get("total") or 0), ("usd_5h", "usd", five.get("usd") or 0.0)):
            limit = lim.get(field)
            if not isinstance(limit, (int, float)) or isinstance(limit, bool) or limit <= 0:
                continue
            frac = used / limit
            out.append({"source": src, "label": (sources.get(src) or {}).get("label") or src, "unit": unit, "used": used,
                        "limit": limit, "frac": frac,
                        "level": "critical" if frac >= 1 else "warn" if frac >= warn_at else "ok"})
    out.sort(key=lambda b: -b["frac"])
    return out


def _amount(unit: str, v: float) -> str:
    if unit == "usd":
        return f"${v:,.2f}"
    for name, size in (("M", 1e6), ("K", 1e3)):
        if v >= size:
            return f"{v / size:.1f}{name}"
    return f"{v:.0f}"


def phone_url_problem(url: str) -> str:
    """Why this address will not be used, or "" if it is fine. https, or plain http only to this machine / the LAN."""
    import ipaddress
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
    except ValueError:
        return "not a URL"
    if u.scheme not in ("http", "https") or not u.hostname:
        return "not an http(s) URL"
    if u.username or u.password:
        return "put the token in \"token\", not in the URL"
    if u.scheme == "https":
        return ""
    host = u.hostname
    if host == "localhost" or host.endswith(".local") or host.endswith(".lan"):
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "plain http is only allowed to this machine or the local network; use https"
    return "" if (ip.is_loopback or ip.is_private or ip.is_link_local) else \
        "plain http is only allowed to this machine or the local network; use https"


def notice(key: str, kind: str, to: str, level: str, title: str, body: str = "", **extra) -> dict:
    return {"key": key, "kind": kind, "to": to, "level": level, "title": clean(title, 120), "body": clean(body, 300),
            **extra}


def addressed_to_owner(m: dict) -> bool:
    """Is this message one the Owner has to see?"""
    if m.get("role") == "owner":
        return False
    return (m.get("channel") == "alert" or "owner" in (m.get("mentions") or [])
            or bool(ASK.search(m.get("full") or m.get("body") or "")))


def pending_owner(snap: dict, now: float, health: list | None = None, hours: float = 12.0) -> list[dict]:
    """What is waiting on the Owner right now. Pure state: drives the banner and the queue."""
    out: list[dict] = []
    for t in snap.get("tasks") or []:
        if t["state"] in ("HELD", "NEEDS_OWNER") and t["needs_owner"]:
            why = f"strike {t['strikes']}" if t["strikes"] >= 2 else "escalated"
            out.append({"kind": "unhold", "id": t["id"], "task": t["id"], "level": "critical",
                        "title": f"{t['id']} is held for you ({why})", "body": t["hold_reason"] or t["title"], "ref": t})
    for s in snap.get("root_scripts") or []:
        if s["status"] in ROOT_OPEN:
            out.append({"kind": "root", "id": s["id"], "task": s["task"], "level": "critical",
                        "title": f"{s['id']} staged: a root script waits for your review",
                        "body": s["summary"] or s["path"], "ref": s})
    feed = snap.get("feed") or []
    last_owner = max((m["id"] or 0 for m in feed if m["role"] == "owner"), default=0)
    for m in feed:
        if (m["id"] or 0) <= last_owner or not addressed_to_owner(m) or m["role"] == "system":
            continue
        if m["ts"] and now - m["ts"] > hours * 3600:
            continue
        asks = bool(ASK.search(m.get("full") or ""))
        out.append({"kind": "token" if asks and "token" in (m.get("full") or "").lower() else "message",
                    "id": f"msg{m['id']}", "task": m["task"], "level": "warn",
                    "title": f"{m['author']} is asking you" if asks else f"{m['author']} posted for you",
                    "body": m["body"], "ref": m})
    for h in health or []:
        if h.get("state") in ("dead", "loop") or (h.get("state") == "idle" and h.get("alert")):
            out.append({"kind": "agent", "id": f"agent:{h['project']}:{h['role']}", "task": h.get("task") or "",
                        "level": "critical" if h["state"] == "dead" else "warn",
                        "title": f"{h['role']} · {h['badge']}", "body": h.get("detail") or "", "ref": h})
    return out


class Watcher:
    """Turns successive snapshots of one project into notices, each said once."""

    def __init__(self, cfg: dict | None = None, state_path: str | None = None):
        self.cfg = cfg or load_config()
        self.state_path = state_path
        self.seen: dict[str, float] = {}
        self.primed: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.state_path:
            return
        try:
            with open(self.state_path) as f:
                raw = json.load(f)
            self.seen = {str(k): float(v) for k, v in (raw.get("seen") or {}).items()}
            self.primed = set(raw.get("primed") or [])
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def save(self) -> None:
        if not self.state_path:
            return
        if len(self.seen) > SEEN_MAX:
            keep = sorted(self.seen.items(), key=lambda kv: kv[1])[-SEEN_MAX * 2 // 3:]
            self.seen = dict(keep)
        try:
            os.makedirs(os.path.dirname(self.state_path), mode=0o700, exist_ok=True)
            tmp = f"{self.state_path}.tmp-{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump({"seen": self.seen, "primed": sorted(self.primed)}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def observe_usage(self, summary: dict, now: float) -> list[dict]:
        """Budget warnings: once when a ceiling's warn level is crossed, once more at 100 %.

        It re-arms only after usage has dropped back under 90 % of the warn
        level, so hovering around the line does not ring twice.
        """
        out = []
        warn_at = float(self.cfg.get("budget_warn_at") or 0.8)
        for b in budget_state(summary, self.cfg):
            base = f"budget|{b['source']}|{b['unit']}"
            if b["frac"] < warn_at * 0.9:
                if self.seen.pop(base + "|warn", None) is not None or self.seen.pop(base + "|critical", None) is not None:
                    self.seen.pop(base + "|critical", None)
                    self.save()
                continue
            for level in (("critical", "warn") if b["level"] == "critical" else ("warn",) if b["level"] == "warn" else ()):
                key = f"{base}|{level}"
                if key in self.seen:
                    continue
                self.seen[key] = now
                if level != b["level"]:
                    continue               # jumped straight past "warn": say only the worse one
                pct = f"{100 * b['frac']:.0f}%"
                out.append(notice(f"budget:{b['source']}:{b['unit']}:{level}", "budget", "owner", level,
                                  f"{b['label']}: {pct} of the 5-hour budget",
                                  f"{_amount(b['unit'], b['used'])} of {_amount(b['unit'], b['limit'])} "
                                  f"{'tokens ' if b['unit'] == 'tokens' else ''}in the last 5 hours (local estimate).",
                                  project="", ts=now))
        if out:
            self.save()
        return out

    def observe(self, snap: dict, now: float, health: list | None = None) -> list[dict]:
        """Every new thing in this snapshot. The first snapshot of a project only sets the baseline."""
        if not snap.get("ok") or not snap.get("registered", True):
            return []
        project = snap.get("project_id") or ""
        found = self._scan(snap, now, health or [])
        first = project not in self.primed
        out = []
        for n in found:
            key = f"{project}|{n['key']}"
            if key in self.seen:
                continue
            self.seen[key] = now
            if not first:
                n["project"] = project
                n["ts"] = now
                out.append(n)
        if first:
            self.primed.add(project)
        if found or first:
            self.save()
        return out

    def _scan(self, snap: dict, now: float, health: list) -> list[dict]:
        cfg, out = self.cfg, []
        agents = {a["agent"]: a for a in snap.get("agents") or []}
        head = snap.get("head")

        # 1 · messages for the Owner; Owner messages for the Head and agents
        for m in snap.get("feed") or []:
            if not m.get("id"):
                continue
            who, body = m["author"] or m["role"], m["body"]
            if addressed_to_owner(m):
                asks = bool(ASK.search(m.get("full") or ""))
                out.append(notice(f"msg:{m['id']}", "message", "owner", "critical" if m["channel"] == "alert" else "warn",
                                  f"{who} needs you" if asks else f"{who} → Owner", body, task=m["task"], msg=m["id"]))
            if m["role"] == "owner":
                targets = set(m.get("mentions") or [])
                if "head" in targets or "all" in targets or m["channel"] in ("owner", "handoff") or not targets:
                    out.append(notice(f"wake:msg:{m['id']}:head", "owner_message", "head", "warn",
                                      "The Owner wrote to the Head", body, msg=m["id"]))
                for name in targets - {"head", "owner"}:
                    for agent_id in ([a for a in agents if name == "all" or name == a.lower()
                                      or a.lower().startswith(name + "-") or name in a.lower().split("-")] or
                                     ([] if name == "all" else [name])):
                        out.append(notice(f"wake:msg:{m['id']}:{agent_id}", "owner_message", f"agent:{agent_id}", "warn",
                                          "The Owner wrote to you", body, msg=m["id"]))

        # 2 · held for the Owner
        for t in snap.get("tasks") or []:
            if t["state"] in ("HELD", "NEEDS_OWNER") and t["needs_owner"]:
                out.append(notice(f"needs_owner:{t['id']}:c{t['cycle']}:s{t['strikes']}", "needs_owner", "owner", "critical",
                                  f"{t['id']} is held for you" + (" (strike 2 lockout)" if t["strikes"] >= 2 else ""),
                                  t["hold_reason"] or t["title"], task=t["id"]))

        # 3 · root scripts
        for s in snap.get("root_scripts") or []:
            if s["status"] in ROOT_OPEN:
                out.append(notice(f"root:{s['id']}", "root_staged", "owner", "critical",
                                  f"{s['id']} staged for your review", f"{s['path']} · sha256 {s['sha256'][:12]}…",
                                  task=s["task"], script=s["id"]))

        # 4 · the audit log: landings, verdicts, submissions
        for e in (snap.get("raw") or {}).get("events") or []:
            et, eid = e.get("event_type") or "", e.get("id")
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            task = p.get("task_id") or (e.get("entity_id") if e.get("entity_type") == "task" else "") or ""
            actor = e.get("actor_id") or ""
            if et == "TASK_LANDED":
                if cfg.get("landed"):
                    out.append(notice(f"event:{eid}", "landed", "owner", "info", f"{task or 'A task'} landed",
                                      f"by {actor} · {str(p.get('landed_commit_sha') or '')[:9]}", task=task))
                out.append(notice(f"wake:event:{eid}", "landed", "lane:*", "info", f"{task} landed",
                                  "Tasks that depended on it may be ready.", task=task))
            elif et in ("STAGE_1_VERDICT_FAIL", "STAGE_2_VERDICT_FAIL"):
                stage = et[6]
                out.append(notice(f"event:{eid}", "verdict_fail", "owner", "warn", f"{task} failed Stage {stage}",
                                  f"verdict by {actor}", task=task))
                out.append(notice(f"wake:event:{eid}:head", "verdict_fail", "head", "warn",
                                  f"{task} failed Stage {stage}", f"verdict by {actor}", task=task))
                out.append(notice(f"wake:event:{eid}:builders", "verdict_fail", "lane:*", "warn",
                                  f"{task} failed Stage {stage}", "A fix cycle may be issued.", task=task))
            elif et == "STAGE_1_VERDICT_PASS":
                out.append(notice(f"wake:event:{eid}", "stage1_pass", "head", "warn",
                                  f"{task} passed Stage 1: your Stage 2 review is next", f"verdict by {actor}", task=task))
            elif et == "BUILD_SUBMITTED":
                out.append(notice(f"wake:event:{eid}", "build_submitted", "lane:verifier", "warn",
                                  f"{task or 'A build'} entered Stage 1: verification is waiting",
                                  f"submitted by {actor} · {str(p.get('commit_sha') or '')[:9]}", task=task))
                out.append(notice(f"wake:event:{eid}:head", "build_submitted", "head", "info",
                                  f"{task or 'A build'} entered Stage 1", f"submitted by {actor}", task=task))
            elif et == "STRIKE_2_FAIL":
                out.append(notice(f"event:{eid}", "strike2", "owner", "critical", f"{task} hit strike 2",
                                  clean(p.get("summary"), 200), task=task))
            elif et == "TICKET_ISSUED":
                lane = "verifier" if p.get("role") == "verifier" else "*"
                out.append(notice(f"wake:event:{eid}", "ticket_issued", f"lane:{lane}", "info",
                                  f"A {p.get('role') or 'worker'} ticket was issued for {p.get('task_id') or task}",
                                  "", task=p.get("task_id") or task))

        # 5 · a working ticket that went quiet
        limit = float(cfg["stall_minutes"]) * 60
        for a in snap.get("agents") or []:
            hb = a.get("heartbeat")
            if a["status"] == "ACTIVE" and hb and now - hb > limit:
                out.append(notice(f"stall:{a['id']}:{int(hb)}", "stalled", "owner", "warn",
                                  f"{a['agent']} has been quiet for {ago(now - hb)}",
                                  f"{a['id']} → {a['task']} {a['title']}", task=a["task"], agent=a["agent"]))
                out.append(notice(f"wake:stall:{a['id']}:{int(hb)}", "stalled", "head", "warn",
                                  f"{a['agent']} has been quiet for {ago(now - hb)}", f"{a['id']} → {a['task']}",
                                  task=a["task"]))

        # the Head lease is about to run out
        if head and head.get("expires"):
            left = head["expires"] - now
            if 0 < left < float(cfg["lease_warn_minutes"]) * 60:
                out.append(notice(f"wake:lease:{head['lease']}:{int(head['expires'])}", "lease_low", "head", "critical",
                                  f"Head lease {head['lease']} expires in {ago(left)}",
                                  "Renew it (nyx-board heartbeat) or hand off."))

        # 6 · the watchdog
        for h in health:
            st = h.get("state")
            if st == "dead":
                key, level = f"dead:{h['role']}:{int(h.get('started') or 0)}", "critical"
                title = f"{h['role']} died holding {h.get('ticket') or 'a ticket'}"
            elif st == "loop":
                key, level = f"loop:{h['role']}:{h.get('sig') or ''}", "critical"
                title = f"{h['role']} may be looping"
            elif st == "idle" and h.get("alert"):
                key, level = f"idle:{h['role']}:{int(h.get('active_at') or 0)}", "warn"
                title = f"{h['role']} has been idle for {ago(h.get('idle_for') or 0)}"
            else:
                continue
            for to in ("owner", "head"):
                out.append(notice(("" if to == "owner" else "wake:") + key, f"agent_{st}", to, level, title,
                                  h.get("detail") or "", task=h.get("task") or "", agent=h["role"]))
        return out


# ── the wake spool ───────────────────────────────────────────────────
def wake_dir() -> str:
    return os.environ.get("NYXUS_BOARD32_WAKE") or os.path.join(state_dir(), "wake")


def wake_path(project: str) -> str:
    return os.path.join(wake_dir(), re.sub(r"[^A-Za-z0-9._-]", "_", project) + ".ndjson")


def emit_wake(project: str, to: str, kind: str, title: str, body: str = "", task: str = "", level: str = "warn") -> dict:
    """Append one wake event. Listeners (`nyxus-wake wait`) see it within a quarter of a second."""
    ev = {"seq": time.time_ns(), "ts": time.time(), "project": project, "to": to, "kind": kind,
          "title": clean(title, 160), "body": clean(body, 400), "task": task, "level": level}
    path = wake_path(project)
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > 512_000:
            with open(path) as f:                # keep the newest third
                lines = f.readlines()
            tmp = f"{path}.tmp-{os.getpid()}"
            with open(tmp, "w") as f:
                f.writelines(lines[-len(lines) // 3:])
            os.replace(tmp, path)
        with open(path, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(ev) + "\n")
    except OSError:
        pass
    return ev


def read_wake(project: str, since: int = 0) -> list[dict]:
    out = []
    try:
        with open(wake_path(project)) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and int(ev.get("seq") or 0) > since:
                    out.append(ev)
    except OSError:
        pass
    return out


def wake_matches(ev: dict, me: str = "", lane: str = "", head: bool = False) -> bool:
    """Is this wake event meant for this listener?"""
    to = str(ev.get("to") or "")
    if to == "all":
        return True
    if to == "head":
        return head or lane == "head" or me.lower().startswith("head")
    if to.startswith("lane:"):
        want = to[5:]
        if want == "*":
            return bool(lane) and lane not in ("verifier", "head")
        return lane == want or (lane == "any" and want != "head")
    if to.startswith("agent:"):
        want = to[6:].lower()
        return bool(me) and (me.lower() == want or me.lower().startswith(want + "-") or want in me.lower().split("-"))
    return False


# ── delivery ─────────────────────────────────────────────────────────
class Dispatcher:
    """Rate limit, quiet hours, and the three ways out: desktop, chime, spool."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or load_config()
        rate = self.cfg.get("rate") or {}
        self.burst = max(1, int(rate.get("burst") or 4))
        self.per_min = max(1.0, float(rate.get("per_minute") or 6))
        self.tokens = float(self.burst)
        self._at = time.monotonic()
        self.held: list[dict] = []
        self.sent: list[dict] = []        # what actually went to the desktop (tests read this)
        self.phoned: list[dict] = []      # what was pushed to the phone, and how it went
        self.last_chime = 0.0

    def _take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self._at) * self.per_min / 60.0)
        self._at = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False

    def deliver(self, notices: list[dict], now: float | None = None) -> None:
        now = time.time() if now is None else now
        quiet = is_quiet(self.cfg, now)
        for n in notices:
            if n["key"].startswith("wake:") or n["to"] != "owner":
                emit_wake(n.get("project") or "", n["to"], n["kind"], n["title"], n["body"], n.get("task") or "",
                          n["level"])
                continue
            if quiet and n["level"] != "critical":
                continue                   # still on the banner; just not out loud
            self.held.append(n)
        self.flush()

    def flush(self) -> None:
        """Send what the rate allows; fold the rest into one line when it is their turn."""
        if not self.held:
            return
        self.held.sort(key=lambda n: {"critical": 0, "warn": 1, "info": 2}.get(n["level"], 3))
        while self.held and len(self.held) <= 2 and self._take():
            self._desktop(self.held.pop(0))
        if len(self.held) > 2 and self._take():
            first, rest = self.held[0], self.held[1:]
            worst = first["level"]
            self._desktop({"level": worst, "title": first["title"], "project": first.get("project") or "",
                           "body": f"{first['body']}  ·  and {len(rest)} more on the board", "key": first["key"],
                           "kind": "summary", "to": "owner"})
            self.held = []

    def phone_payload(self, n: dict) -> tuple[str, str] | None:
        """(title, text) for the phone, or None if this one does not go there."""
        ph = self.cfg.get("phone") or {}
        if not ph.get("enabled") or not ph.get("url") or n.get("level") not in (ph.get("levels") or ["critical"]):
            return None
        if phone_url_problem(str(ph["url"])) or is_locked(str(n.get("project") or "")):
            return None
        project = n.get("project") or ""
        what = PHONE_WORDS.get(n.get("kind"), "something is waiting on you")
        if ph.get("detail") == "full":
            return f"Nyxus{' · ' + project if project else ''}: {n['title']}"[:120], (n.get("body") or "")[:300]
        if ph.get("detail") == "project":
            return "Nyxus board needs you", f"{project + ': ' if project else ''}{what}"
        # minimal (the default): only what kind of thing is waiting. No project name, no task or
        # agent text, no paths: nothing about your work leaves the machine.
        return "Nyxus board needs you", what

    def _phone(self, n: dict) -> None:
        """Push one notice to the Owner's phone (an ntfy-style POST). Never blocks the board."""
        payload = self.phone_payload(n)
        if not payload:
            return
        ph = self.cfg["phone"]
        title, text = payload
        record = {"key": n.get("key"), "title": title, "text": text, "ok": None, "error": ""}
        self.phoned.append(record)

        def send() -> None:
            import urllib.request
            headers = {"Title": title.encode("ascii", "replace").decode(), "Tags": "warning",
                       "Priority": "urgent" if n.get("level") == "critical" else "high", "User-Agent": "nyxus-board-32"}
            if ph.get("token"):
                headers["Authorization"] = f"Bearer {ph['token']}"
            try:
                req = urllib.request.Request(str(ph["url"]), data=text.encode(), headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=8) as r:
                    record["ok"] = 200 <= r.status < 300
            except Exception as e:           # no network, wrong address: the desktop notice already went out
                record["ok"], record["error"] = False, type(e).__name__
        threading.Thread(target=send, name="phone-push", daemon=True).start()

    def _desktop(self, n: dict) -> None:
        self.sent.append(n)
        self._phone(n)
        dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
        if dry:
            try:
                with open(dry, "a") as f:
                    f.write(f"notify [{n['level']}] {n['title']} | {n['body']}\n")
            except OSError:
                pass
            return
        if self.cfg.get("desktop"):
            tool = os.environ.get("NYXUS_BOARD32_NOTIFY_SEND") or shutil.which("notify-send")
            if tool:
                urgency = {"critical": "critical", "warn": "normal"}.get(n["level"], "low")
                project = f" · {n['project']}" if n.get("project") else ""
                try:
                    subprocess.Popen([tool, "-a", "Nyxus Control Board", "-u", urgency, "-i", "dialog-information",
                                      "-h", "string:x-canonical-private-synchronous:nyxus-" + n["key"][:40],
                                      f"NYXUS{project} — {n['title']}", n["body"] or " "],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass
        if self.cfg.get("chime") and n["level"] != "info" and time.monotonic() - self.last_chime > 4:
            self.last_chime = time.monotonic()
            sound = os.path.join(SOUND_DIR, SOUNDS.get(n["level"], SOUNDS["warn"]))
            player = shutil.which("pw-play") or shutil.which("paplay")
            if player and os.path.exists(sound):
                try:
                    subprocess.Popen([player, sound], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                except OSError:
                    pass


# ── the notifier: one per machine, whoever gets there first ──────────
class Notifier(threading.Thread):
    """Watches every registered project. Only the copy holding the lock speaks."""

    def __init__(self, cli: str | None = None, health_fn=None, interval: float = 10.0):
        super().__init__(name="notifier", daemon=True)
        self.cli = cli
        self.cfg = load_config()
        self.watcher = Watcher(self.cfg, os.path.join(state_dir(), "notify-state.json"))
        self.dispatch = Dispatcher(self.cfg)
        self.health_fn = health_fn       # project id → list of watchdog findings
        self.usage_fn = None             # () → usage summary; set by the board, or built on first need
        self._usage_store = None
        self._usage_at = 0.0
        self.interval = interval
        self.active = False              # True while this copy is the one that speaks
        self._lock_f = None
        self._stop = threading.Event()
        self.rounds = 0

    def stop(self) -> None:
        self._stop.set()

    def _elect(self) -> bool:
        if self._lock_f is not None:
            return True
        try:
            os.makedirs(runtime_dir(), mode=0o700, exist_ok=True)
            f = open(os.path.join(runtime_dir(), "notifier.lock"), "a+")
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        self._lock_f = f
        return True

    def once(self) -> int:
        """One round over every project. Returns how many notices were raised."""
        now = time.time()
        try:
            projects = query("project", "list", cli=self.cli)
        except BoardError:
            return 0
        reader = Board("", self.cli)
        raised = 0
        pending: dict[str, int] = {}
        for p in (projects if isinstance(projects, list) else [])[:12]:
            pid = str(p.get("id") or "") if isinstance(p, dict) else ""
            if not pid or is_locked(pid) or is_locked(str(p.get("repo_path") or "")):
                continue
            try:
                snap = reader._poll(pid)
            except (BoardError, Exception):
                continue
            health = []
            if self.health_fn:
                try:
                    health = self.health_fn(pid, snap) or []
                except Exception:
                    health = []
            found = self.watcher.observe(snap, now, health)
            pending[pid] = len(pending_owner(snap, now, health))
            raised += len(found)
            self.dispatch.deliver(found, now)
        raised += self._budgets(now)
        self.dispatch.flush()
        try:        # every board's sidebar reads this for its alert dots
            os.makedirs(runtime_dir(), mode=0o700, exist_ok=True)
            tmp = os.path.join(runtime_dir(), f"pending.json.tmp-{os.getpid()}")
            with open(tmp, "w") as f:
                json.dump({"projects": pending, "at": now}, f)
            os.replace(tmp, os.path.join(runtime_dir(), "pending.json"))
        except OSError:
            pass
        self.rounds += 1
        return raised

    def _budgets(self, now: float) -> int:
        """Budget warnings from the local usage logs. Only does any work if a budget is configured."""
        if not self.cfg.get("budgets"):
            return 0
        try:
            if self.usage_fn:
                summary = self.usage_fn()
            else:
                if time.monotonic() - self._usage_at < 60 and self._usage_at:
                    return 0
                self._usage_at = time.monotonic()
                if self._usage_store is None:
                    from .usage import Store
                    self._usage_store = Store()
                self._usage_store.refresh(now)
                summary = self._usage_store.summary(now)
        except Exception:
            return 0
        found = self.watcher.observe_usage(summary or {}, now)
        self.dispatch.deliver(found, now)
        return len(found)

    def run(self) -> None:
        stamp, last = None, 0.0
        while not self._stop.is_set():
            self.active = self._elect()
            if self.active:
                cur = db_stamp()
                waited = time.monotonic() - last
                if (cur != stamp and waited >= self.interval) or waited >= max(60.0, self.interval * 3) or not last:
                    stamp, last = cur, time.monotonic()
                    self.once()
                else:
                    self.dispatch.flush()
            self._stop.wait(1.0 if self.active else 5.0)


def main(argv: list[str] | None = None) -> int:
    """`nyxus-board-32 --notify`: the notifier on its own, without a board on screen."""
    import signal
    from .watchdog import project_health
    n = Notifier(health_fn=project_health)
    if not n._elect():
        print("nyxus-board-32: a notifier is already running; nothing to do.")
        return 0
    print("nyxus-board-32: watching the board for the Owner (Ctrl-C to stop).", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: n.stop())
    try:
        n.run()
    except KeyboardInterrupt:
        pass
    return 0
