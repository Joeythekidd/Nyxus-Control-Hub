"""Agent health: no agent dies, stalls or loops without someone hearing.

For every agent launched from the board (it has a recorded session: pid,
window, folder) the watchdog answers one question: what is it doing?

    DEAD      the process is gone but the board still shows its ticket ACTIVE
    LOOP?     the tail of its session log shows the same tool call failing
              again and again, or a lot of output with nothing changed on disk
    IDLE 6m   nothing has moved for a while: not its session log, not its
              worktree, not its board heartbeat, and none of its child
              processes is new or using the CPU
    working   quiet on the surface, but a child process (a long test run,
              an ISO build) is alive and busy: this is not a stall
    ok        recently active

It only ever reads: /proc, file times, the last part of the agent's own
session log, `git status`. It never types into an agent's terminal and
never signals a process. Session logs under a private locked path are
never opened. Of a session log only tool names, a short label of the
failing call and token counts are kept; message text is never stored.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time

from . import agents
from .projects import HOME, runtime_dir
from .projects import path_locked as is_locked
from .textutil import ago, clean

TAIL_BYTES = 400_000
_CLK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_QUIET_COMM = {"bwrap", "bash", "sh", "zsh", "fish", "dash"}


def _boot_time() -> float:
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except OSError:
        pass
    return 0.0


class Probe:
    """The machine, as the watchdog sees it. Tests hand in a made-up one."""

    def __init__(self) -> None:
        self.boot = _boot_time()

    def alive(self, pid: int, started: float) -> bool:
        return agents._alive(pid, started)

    def descendants(self, pid: int) -> list[dict]:
        """Every process below pid: {pid, comm, started (epoch), cpu (seconds)}."""
        out, todo, seen = [], [int(pid)], set()
        while todo and len(out) < 400:
            p = todo.pop()
            if p in seen:
                continue
            seen.add(p)
            try:
                tasks = os.listdir(f"/proc/{p}/task")
            except OSError:
                continue
            for t in tasks:
                try:
                    with open(f"/proc/{p}/task/{t}/children") as f:
                        kids = [int(k) for k in f.read().split()]
                except (OSError, ValueError):
                    continue
                for k in kids:
                    info = self._stat(k)
                    if info:
                        out.append(info)
                        todo.append(k)
        return out

    def _stat(self, pid: int) -> dict | None:
        try:
            with open(f"/proc/{pid}/stat") as f:
                raw = f.read()
        except OSError:
            return None
        end = raw.rfind(")")
        comm = raw[raw.find("(") + 1:end]
        rest = raw[end + 2:].split()
        try:
            cpu = (int(rest[11]) + int(rest[12])) / _CLK
            started = self.boot + int(rest[19]) / _CLK
        except (IndexError, ValueError):
            return None
        return {"pid": pid, "comm": comm, "started": started, "cpu": cpu}

    def mtime(self, path: str) -> float | None:
        if not path or is_locked(path):
            return None
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None

    def newest_log(self, dirs: list[str], after: float) -> tuple[str, float] | None:
        best = None
        for d in dirs:
            if is_locked(d):
                continue
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                if not e.name.endswith(".jsonl"):
                    continue
                try:
                    m = e.stat().st_mtime
                except OSError:
                    continue
                if m >= after and (best is None or m > best[1]):
                    best = (e.path, m)
        return best

    def tail(self, path: str, nbytes: int = TAIL_BYTES) -> str:
        if is_locked(path):
            return ""
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - nbytes))
                data = f.read()
        except OSError:
            return ""
        text = data.decode("utf-8", "replace")
        return text if size <= nbytes else text[text.find("\n") + 1:]

    def git_changed(self, path: str) -> tuple[bool | None, float | None]:
        """(has uncommitted changes, time of the last commit). None when it cannot be told."""
        from .gitstat import read_status
        st = read_status(path)
        if st.get("kind") in ("none", "error", "locked"):
            return None, None
        head = None
        for name in (os.path.join(path, ".git", "logs", "HEAD"), os.path.join(path, ".git", "HEAD")):
            head = self.mtime(name)
            if head:
                break
        return bool(st.get("dirty")), head


def claude_log_dirs(*cwds: str) -> list[str]:
    """Where Claude Code keeps the session logs for these folders (both accounts share them)."""
    out = []
    for cwd in cwds:
        if cwd and not is_locked(cwd):
            d = os.path.join(HOME, ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd))
            if d not in out:
                out.append(d)
    return out


def scan_log(text: str, now: float, burn_minutes: float = 30) -> dict:
    """What the tail of a Claude Code session log says about loops and burn.

    Returns {"fails": n, "label": "Bash: npm test", "sig": "ab12…",
             "out_tokens": output tokens in the window, "last": epoch of the last record}.
    Only tool names, the first words of a failing call and token counts are read.
    """
    calls: dict[str, tuple[str, str]] = {}
    results: list[tuple[str, bool, str]] = []
    out_tokens, last, seen_msgs = 0, None, set()
    cutoff = now - burn_minutes * 60
    for line in text.splitlines():
        if '"tool_use' not in line and '"tool_result"' not in line and '"usage"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        ts = None
        if isinstance(rec.get("timestamp"), str):
            try:
                from datetime import datetime
                ts = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
        if ts:
            last = ts if last is None else max(last, ts)
        if rec.get("type") == "assistant":
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            mid = msg.get("id") or rec.get("requestId")
            if usage and mid not in seen_msgs and (ts is None or ts >= cutoff):
                seen_msgs.add(mid)
                out_tokens += int(usage.get("output_tokens") or 0)
        content = msg.get("content")
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                inp = part.get("input") if isinstance(part.get("input"), dict) else {}
                key = inp.get("command") or inp.get("file_path") or inp.get("path") or inp.get("pattern") \
                    or json.dumps(inp, sort_keys=True)[:400]
                key = str(key)
                sig = hashlib.sha1(f"{part.get('name')}\0{key}".encode()).hexdigest()[:12]
                label = f"{part.get('name')}: {clean(key, 60)}"
                calls[str(part.get("id"))] = (sig, "" if is_locked(key) else label)
            elif part.get("type") == "tool_result":
                sig, label = calls.get(str(part.get("tool_use_id")), ("?", ""))
                results.append((sig, bool(part.get("is_error")), label))
    fails, sig, label = 0, "", ""
    for s, err, lab in reversed(results):
        if not err or s == "?" or (sig and s != sig):
            break
        sig, label = s, lab
        fails += 1
    return {"fails": fails, "label": label, "sig": sig, "out_tokens": out_tokens, "last": last}


def match_ticket(session: dict, snap: dict) -> dict | None:
    """The live board ticket this launched agent is working, if any."""
    role = str(session.get("role") or "").lower()
    base = role[:-2] if role.endswith("-2") else role
    cands = [a for a in snap.get("agents") or [] if a["status"] == "ACTIVE"]
    for a in cands:
        if agents.short_name(a["agent"]) == role:
            return a
    for a in cands:
        short = agents.short_name(a["agent"])
        if short.split("-")[0] == base or (base == "verifier" and a["role"] == "verifier") \
                or (base in ("fable", "opus", "sonnet", "codex", "gemini", "grok", "agy") and a["family"] == base):
            return a
    return None


class Watchdog:
    """Keeps a little memory between looks (CPU counters, parsed log tails)."""

    def __init__(self, cfg: dict | None = None, probe: Probe | None = None):
        from .notify import load_config
        self.cfg = cfg or load_config()
        self.probe = probe or Probe()
        self._cpu: dict[tuple, tuple[float, float]] = {}      # session → (cpu seconds, when it last moved)
        self._logs: dict[str, tuple[float, dict]] = {}        # log path → (mtime, scan)
        self._git: dict[str, tuple[float, tuple]] = {}

    def _statusline_log(self, cwds: list[str], after: float) -> tuple[str, float] | None:
        d = os.path.join(runtime_dir(), "statusline")
        best = None
        try:
            names = os.listdir(d)
        except OSError:
            return None
        for n in names:
            if not n.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, n)) as f:
                    s = json.load(f)
            except (OSError, ValueError):
                continue
            path = str(s.get("transcript_path") or "")
            if s.get("cwd") in cwds and path and not is_locked(path):
                m = self.probe.mtime(path)
                if m and m >= after and (best is None or m > best[1]):
                    best = (path, m)
        return best

    def assess(self, session: dict, snap: dict, now: float) -> dict:
        """One agent's health. Never raises on a missing file or a vanished process."""
        cfg, probe = self.cfg, self.probe
        role, project = session.get("role") or "?", session.get("project") or "?"
        ticket = match_ticket(session, snap) if snap else None
        h = {"project": project, "role": role, "state": "ok", "badge": "", "detail": "", "alert": False,
             "ticket": ticket["id"] if ticket else "", "task": ticket["task"] if ticket else "",
             "agent": ticket["agent"] if ticket else "", "started": session.get("started"),
             "idle_for": 0.0, "active_at": None, "sig": "", "working": ""}
        started = float(session.get("started") or 0)
        running = session.get("ended") is None and probe.alive(int(session.get("pid") or 0), started)
        if not running:
            if ticket:
                rc = session.get("rc")
                h.update(state="dead", badge="DEAD", alert=True,
                         detail=f"{role} exited{'' if rc is None else f' (code {rc})'} while {ticket['id']} → "
                                f"{ticket['task']} is still ACTIVE. Resume or respawn it.")
            else:
                h.update(state="ended", badge="", detail="not running")
            return h

        folder = str(session.get("dir") or "")
        worktree = ticket["worktree"] if ticket and ticket.get("worktree") else ""
        cwds = [c for c in (folder, worktree) if c and not is_locked(c)]
        signals: list[tuple[float, str]] = [(started, "started")]
        if ticket and ticket.get("heartbeat"):
            signals.append((ticket["heartbeat"], "board heartbeat"))
        for c in cwds:
            for sub in ("", ".git", os.path.join(".git", "index")):
                m = probe.mtime(os.path.join(c, sub) if sub else c)
                if m:
                    signals.append((m, "worktree"))

        log = None
        if session.get("kind") == "claude" or str(session.get("profile") or "").startswith("claude"):
            log = self._statusline_log(cwds, started - 5) or probe.newest_log(claude_log_dirs(*cwds), started - 5)
        scan = None
        if log:
            signals.append((log[1], "session log"))
            cached = self._logs.get(log[0])
            if cached and cached[0] == log[1]:
                scan = cached[1]
            else:
                scan = scan_log(probe.tail(log[0]), now, float(cfg["burn_minutes"]))
                self._logs[log[0]] = (log[1], scan)

        # Child processes: a long test run is work, not a stall.
        kids = probe.descendants(int(session.get("pid") or 0))
        cpu = sum(k["cpu"] for k in kids)
        key = (project, role, started)
        prev = self._cpu.get(key)
        moved_at = prev[1] if prev else None       # the first look has nothing to compare with
        if prev is not None and cpu - prev[0] > 0.5:
            moved_at = now
        self._cpu[key] = (cpu, moved_at)
        if moved_at:
            signals.append((moved_at, "a child process using the CPU"))
        cpu_live = moved_at is not None and now - moved_at < 90
        tools = [k for k in kids if k["comm"] not in _QUIET_COMM]
        if tools:
            newest = max(tools, key=lambda k: k["started"])
            signals.append((newest["started"], f"started {newest['comm']}"))

        active_at, why = max(signals)
        idle_for = max(0.0, now - active_at)
        h.update(idle_for=idle_for, active_at=active_at)
        limit = float(cfg["idle_minutes"]) * 60

        if scan and scan["fails"] >= int(cfg["loop_failures"]):
            h.update(state="loop", badge="LOOP?", alert=True, sig=scan["sig"],
                     detail=f"{scan['fails']} failures in a row on the same call"
                            + (f" ({scan['label']})" if scan["label"] else "") + ". It may be stuck in a loop.")
            return h
        if scan and scan["out_tokens"] >= int(cfg["burn_output_tokens"]) and now - started > float(cfg["burn_minutes"]) * 60:
            target = worktree or folder
            g = self._git.get(target)
            if not g or now - g[0] > 120:
                g = (now, probe.git_changed(target))
                self._git[target] = g
            dirty, head_at = g[1]
            if dirty is False and (head_at is None or now - head_at > float(cfg["burn_minutes"]) * 60):
                h.update(state="loop", badge="LOOP?", alert=True, sig=f"burn:{int(started)}",
                         detail=f"{scan['out_tokens']:,} output tokens in {int(cfg['burn_minutes'])} min with no change "
                                "on disk and no commit. It may be spinning.")
                return h
        if idle_for > limit:
            busy = [k for k in tools if now - k["started"] < 6 * 3600 and k["comm"] not in ("node", "claude", "codex")]
            if cpu_live and busy:
                longest = min(busy, key=lambda k: k["started"])
                h.update(state="working", badge="", working=longest["comm"],
                         detail=f"running {longest['comm']} for {ago(now - longest['started'])}")
                return h
            h.update(state="idle", badge=f"IDLE {ago(idle_for)}", alert=bool(ticket),
                     detail=f"nothing has moved for {ago(idle_for)} (last sign of life: {why})"
                            + (f"; it holds {ticket['id']} → {ticket['task']}" if ticket else ""))
            return h
        work = [k for k in tools if k["comm"] not in ("node", "claude", "codex")]
        if work and cpu_live:
            longest = min(work, key=lambda k: k["started"])
            if now - longest["started"] > 120:
                h.update(state="working", working=longest["comm"],
                         detail=f"running {longest['comm']} for {ago(now - longest['started'])}")
        return h

    def project(self, name: str, sessions: list[dict], snap: dict, now: float | None = None) -> list[dict]:
        """Health of every launched agent in one project (newest session per role)."""
        now = time.time() if now is None else now
        out, seen = [], set()
        for s in sessions:
            if s.get("project") != name or s.get("role") in seen or is_locked(str(s.get("dir") or "")):
                continue
            seen.add(s["role"])
            if s.get("role") in ("jailshell",):
                continue
            try:
                out.append(self.assess(s, snap, now))
            except Exception as e:      # a vanished /proc entry mid-read: skip this round
                out.append({"project": name, "role": s["role"], "state": "ok", "badge": "", "alert": False,
                            "detail": f"health check skipped: {type(e).__name__}", "task": "", "ticket": ""})
        return out


_shared: Watchdog | None = None


def project_health(project_id: str, snap: dict) -> list[dict]:
    """For the notifier: health by board project id, using recorded sessions."""
    global _shared
    if _shared is None:
        _shared = Watchdog()
    sessions = agents.load_sessions()
    repo = ""
    names = {project_id}
    for p in snap.get("projects") or []:
        if isinstance(p, dict) and p.get("id") == project_id:
            repo = str(p.get("repo_path") or "")
    for s in sessions:
        if repo and os.path.normpath(str(s.get("dir") or "")) == os.path.normpath(repo):
            names.add(s["project"])
    out = []
    for n in names:
        out += _shared.project(n, sessions, snap)
    return out
