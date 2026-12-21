"""Launching agents into a project, and knowing which ones are running.

Every agent started from the board opens in its own detached Ghostty
window, titled NYXUS-AGENT:<project>:<role>, so it can be found again and
focused (Jump). What runs in that window is bin/nyxus-agent-run, which
records the session (for the green dot and for Resume) and then starts the
agent inside the jail, or on the host if the project's policy says so.

The existing launchers are respected: for the OS project (nyxus-suxyn) the
Fable / Opus / Verifier entries run ~/.local/bin/nyxus-fable, nyxus-opus and
nyxus-verifier exactly as they are, with `--2` for the second account.
Everywhere else the same model and effort flags are used, without the
OS-specific prompt.

Agents can be started so that they outlive their window ("survive logout"):
the same runner then runs inside a tmux session on a tmux server of the
board's own (tmux -L nyxus), and the Ghostty window is only a view of it.
Close the window or log out and the agent keeps going; Attach opens a new
window onto it. A jailed agent is jailed inside that session exactly as before.

A private locked folder gets a terminal and a file manager and nothing
else: no agent entry is ever built for it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time

from .projects import HOME, Project, is_locked, path_locked, state_dir

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(ROOT, "bin", "nyxus-agent-run")
TITLE_PREFIX = "NYXUS-AGENT:"
OS_PROJECT = "nyxus-suxyn"
TMUX_CONF = os.path.join(ROOT, "share", "tmux-agent.conf")


class Entry:
    __slots__ = ("key", "label", "group", "kind", "model", "legacy", "what", "second_ok")

    def __init__(self, key, label, group, kind, model="", legacy="", what="", second_ok=False):
        self.key, self.label, self.group, self.kind = key, label, group, kind
        self.model, self.legacy, self.what, self.second_ok = model, legacy, what, second_ok


CATALOG: list[Entry] = [
    Entry("fable", "Fable 5.2", "CLAUDE CODE", "claude", "claude-fable-5-2", "nyxus-fable",
          "Claude Code on Fable 5.2, high effort.", True),
    Entry("opus", "Opus 5.5", "CLAUDE CODE", "claude", "claude-opus-5-5", "nyxus-opus",
          "Claude Code on Opus 5.5, high effort.", True),
    Entry("verifier", "Sonnet Verifier", "CLAUDE CODE", "claude", "claude-sonnet-5-5", "nyxus-verifier",
          "Claude Code on Sonnet 5.5: the independent, read-only Stage 1 verifier.", True),
    Entry("claude", "Claude (generic)", "CLAUDE CODE", "claude", "", "", "Plain Claude Code, your default model.", True),
    Entry("resume", "Claude · Resume", "CLAUDE CODE", "claude", "", "",
          "Continues the most recent Claude Code session in this project (--continue).", True),
    Entry("agy", "Antigravity", "MULTI-AI", "agy", what="Google Antigravity (agy)."),
    Entry("codex", "Codex", "MULTI-AI", "codex", what="OpenAI Codex CLI."),
    Entry("gemini", "Gemini CLI", "MULTI-AI", "gemini", what="Google Gemini CLI."),
    Entry("grok", "Grok", "MULTI-AI", "grok", what="xAI Grok CLI."),
    Entry("terminal", "Terminal", "QUICK ACTIONS", "quick", what="A terminal in the project folder (your own shell)."),
    Entry("jailshell", "Jail Shell", "QUICK ACTIONS", "quick",
          what="A shell inside the project's jail: see exactly what an agent would see."),
    Entry("files", "Files", "QUICK ACTIONS", "quick", what="The project folder in the file manager."),
    Entry("run", "Run", "QUICK ACTIONS", "quick", what="The project's run command, then a prompt."),
    Entry("github", "Open on GitHub", "QUICK ACTIONS", "quick", what="The project's remote page in the browser."),
]
BY_KEY = {e.key: e for e in CATALOG}
RESUME_ARGS = {"claude": ["--continue"], "agy": ["--continue"], "codex": ["resume", "--last"],
               "gemini": ["--resume", "latest"], "grok": ["--continue"]}
LOCKED_OK = ("terminal", "files")


def which(name: str) -> str | None:
    path = os.pathsep.join([os.environ.get("PATH") or "", os.path.join(HOME, ".local", "bin"),
                            os.path.join(HOME, ".npm-global", "bin"), "/usr/local/bin", "/usr/bin"])
    return shutil.which(name, path=path)


# ── tmux: agents that outlive their window ───────────────────────────
def tmux_bin() -> str | None:
    over = os.environ.get("NYXUS_BOARD32_TMUX")
    if over:
        return over if over != "off" and os.access(over, os.X_OK) else None
    return which("tmux")


def tmux_socket() -> str:
    """The name of the board's own tmux server (never the user's default one)."""
    return os.environ.get("NYXUS_BOARD32_TMUX_SOCKET") or "nyxus"


def tmux_session(project: str, role_: str) -> str:
    """nyxus-<project>-<role>, in the characters tmux allows in a session name."""
    return "nyxus-" + re.sub(r"[^A-Za-z0-9_-]", "_", f"{project}-{role_}")


def tmux_base() -> list[str] | None:
    exe = tmux_bin()
    return [exe, "-L", tmux_socket(), "-f", TMUX_CONF] if exe else None


def tmux_sessions() -> dict[str, int]:
    """Live sessions on the board's tmux server: name → how many windows are looking at it."""
    exe = tmux_bin()
    if not exe:
        return {}
    sock = os.path.join(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}", tmux_socket())
    if not os.path.exists(sock):
        return {}                       # no server yet: nothing to ask
    try:
        r = subprocess.run([exe, "-L", tmux_socket(), "list-sessions", "-F", "#{session_name}\t#{session_attached}"],
                           capture_output=True, text=True, timeout=4)
    except (OSError, subprocess.SubprocessError):
        return {}
    out = {}
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        name, _, n = line.partition("\t")
        if name:
            out[name] = int(n) if n.isdigit() else 0
    return out


def attach_command(project: Project, role_: str) -> str | None:
    """A new window onto an agent's tmux session (the agent itself is not restarted)."""
    ghostty, base = which("ghostty"), tmux_base()
    if not ghostty or not base:
        return None
    return shlex.join([ghostty, f"--class={window_class(project.name, role_)}", f"--title={window_title(project.name, role_)}",
                       f"--working-directory={project.path}", "-e", *base, "attach-session", "-t",
                       "=" + tmux_session(project.name, role_)])


def _shell() -> str:
    sh = os.environ.get("SHELL") or ""
    return sh if os.path.isabs(sh) and os.access(sh, os.X_OK) else "/bin/bash"


def role(entry: Entry, second: bool) -> str:
    return f"{entry.key}-2" if second and entry.second_ok else entry.key


def window_title(project: str, role_: str) -> str:
    return f"{TITLE_PREFIX}{project}:{role_}"


def window_class(project: str, role_: str) -> str:
    """A GTK-valid application id: dot-separated words that do not start with a digit."""
    def seg(s: str) -> str:
        s = re.sub(r"[^A-Za-z0-9_]", "_", s) or "x"
        return s if not s[0].isdigit() else "n" + s
    return f"com.nyxus.agent.{seg(project)}.{seg(role_)}"


def board_prompt(project: Project, entry: Entry) -> str:
    """One paragraph that points a fresh agent at the board. No project-specific orders."""
    pid = project.board_id
    base = (f"This project is registered on the nyxus-board as '{pid}'. Before changing anything, call "
            f"board_boot(project_id='{pid}') (or run: nyx-board boot --project {pid}) and follow the rules and "
            "your ticket. Read the board feed for messages from the Owner and the Head; post your own updates "
            "there. Never push, never run sudo.")
    if entry.key == "verifier":
        base += (" You are the independent Stage 1 verifier: strictly read-only on source files. Take your "
                 "ISSUED verifier ticket, audit the submitted commit, run the real tests, and submit an honest "
                 "PASS or FAIL verdict.")
    return base


class Plan:
    """Everything about one launch, decided before anything runs."""

    def __init__(self) -> None:
        self.ok = False
        self.why = ""            # why it is not on offer
        self.command = ""        # the full command line handed to the compositor
        self.argv: list[str] = []      # what runs in the window (after the runner)
        self.agent: list[str] = []     # the agent's own command
        self.role = ""
        self.title = ""
        self.sandbox = ""        # jail / host / "" for things that are not agents
        self.profile = "none"
        self.tracked = False     # shows up as a running agent
        self.note = ""
        self.persist = False     # runs inside tmux: outlives its window and a logout


def plan(entry: Entry, project: Project, second: bool = False, resume: bool = False,
         remote: str = "", run_cmd: str | None = None, persist: bool = False) -> Plan:
    """The launch plan for one catalogue entry in one project."""
    p = Plan()
    p.role = role(entry, second)
    p.title = window_title(project.name, p.role)
    ghostty, opener = which("ghostty"), which("xdg-open")
    if project.locked and entry.key not in LOCKED_OK:
        p.why = "locked folder: Terminal and Files only"
        return p

    def window(inner: list[str] | None, tracked: bool) -> str | None:
        if not ghostty:
            return None
        cmd = [ghostty, f"--working-directory={project.path}"]
        if tracked:
            cmd[1:1] = [f"--class={window_class(project.name, p.role)}", f"--title={p.title}"]
        if inner:
            cmd += ["-e", *inner]
        return shlex.join(cmd)

    # ── quick actions ────────────────────────────────────────────────
    if entry.key == "terminal":
        p.command = window(None, False) or ""
        p.ok, p.why = bool(p.command), "" if p.command else "ghostty not found"
        return p
    if entry.key == "files":
        if not opener:
            p.why = "xdg-open not found"
            return p
        p.command, p.ok = shlex.join([opener, project.path]), True
        return p
    if entry.key == "github":
        if not remote.startswith("https://"):
            p.why = "no remote to open"
            return p
        if not opener:
            p.why = "xdg-open not found"
            return p
        p.command, p.ok = shlex.join([opener, remote]), True
        return p
    if entry.key == "run":
        if not run_cmd:
            p.why = "no run command known (set \"run\" in projects.json)"
            return p
        sh = _shell()
        p.command = window([sh, "-lc", f"{run_cmd}; exec {shlex.quote(sh)}"], False) or ""
        p.ok, p.why = bool(p.command), "" if p.command else "ghostty not found"
        return p

    # ── agents (and the jail shell) ──────────────────────────────────
    if entry.key == "jailshell":
        if not project.in_vault:
            p.why = "outside the vault: there is no jail to open"
            return p
        agent, profile, sandbox = ["/bin/bash"], "none", "jail"
    elif entry.kind == "claude":
        launcher = "claude-ultra" if second else "claude"
        profile = "claude-ultra" if second else "claude"
        if not which(launcher):
            p.why = f"{launcher} not found"
            return p
        legacy = which(entry.legacy) if entry.legacy else None
        if project.board_id == OS_PROJECT and legacy and not resume and entry.key != "resume":
            # The OS project keeps its own launchers, prompts and folders.
            agent = [legacy, *(["--2"] if second else [])]
            p.note = f"uses {entry.legacy}{' --2' if second else ''} as it is"
        else:
            agent = [launcher]
            if entry.model:
                agent += ["--model", entry.model, "--effort", "high", "-n", f"{project.name}-{entry.key}"]
            if resume or entry.key == "resume":
                agent += RESUME_ARGS["claude"]
            elif project.board_id:
                agent += ["--", board_prompt(project, entry)]
        sandbox = project.sandbox
    else:
        exe = which(entry.kind)
        if not exe:
            p.why = f"{entry.kind} not found"
            return p
        agent = [entry.kind, *(RESUME_ARGS.get(entry.kind, []) if resume else [])]
        profile, sandbox = entry.kind, project.sandbox
    if sandbox == "jail" and not project.in_vault:
        sandbox = "host"
    if sandbox == "jail" and not shutil.which("bwrap"):
        p.why = "bubblewrap (bwrap) is not installed, and this project is set to jail"
        return p
    runner = [RUNNER, "--role", p.role, "--project", project.name, "--dir", project.path,
              "--sandbox", sandbox, "--profile", profile]
    if project.notes_dir and sandbox == "jail":
        runner += ["--rw", project.notes_dir]
    if entry.kind in RESUME_ARGS or entry.kind == "claude":
        runner += ["--kind", entry.kind]
    base = tmux_base() if persist else None
    if base:
        # `new-session -A` starts the agent in a session of its own, or, if that
        # session is already there, simply attaches to it: nothing runs twice.
        name = tmux_session(project.name, p.role)
        runner += ["--tmux", name]
        p.persist = True
    runner += ["--", *agent]
    p.agent, p.argv, p.sandbox, p.profile, p.tracked = agent, runner, sandbox, profile, True
    p.command = window([*base, "new-session", "-A", "-s", name, "-c", project.path, *runner] if base else runner, True) or ""
    p.ok, p.why = bool(p.command), "" if p.command else "ghostty not found"
    return p


def dispatch(cmd: str) -> str | None:
    """Hand a command line to the compositor. Returns an error message, or None."""
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    if dry:
        try:
            with open(dry, "a") as f:
                f.write(cmd + "\n")
        except OSError as e:
            return str(e)
        return None
    try:
        hyprctl = _hyprctl()
        if hyprctl:
            r = subprocess.run([hyprctl, "dispatch", "exec", cmd], capture_output=True, text=True, timeout=5)
            if r.returncode != 0 or "ok" not in r.stdout.lower():
                return (r.stderr or r.stdout).strip()[:120] or "hyprctl refused"
        else:
            subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)[:120]
    return None


def _hyprctl() -> str | None:
    over = os.environ.get("NYXUS_BOARD32_HYPRCTL")
    if over:
        return over if over != "off" and os.access(over, os.X_OK) else None
    return which("hyprctl")


# ── sessions: what nyxus-agent-run wrote down ────────────────────────
def sessions_dir() -> str:
    return os.environ.get("NYXUS_BOARD32_SESSIONS") or os.path.join(state_dir(), "sessions")


def session_path(project: str, role_: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{project}__{role_}")
    return os.path.join(sessions_dir(), safe + ".json")


def _alive(pid: int, started: float) -> bool:
    """Is that process still the one we started? (the pid may have been reused)"""
    try:
        st = os.stat(f"/proc/{int(pid)}")
    except (OSError, ValueError, TypeError):
        return False
    return abs(st.st_ctime - started) < 120 or st.st_ctime <= started + 120


def load_sessions() -> list[dict]:
    """Every recorded session, newest first, each marked running or not."""
    out = []
    try:
        names = os.listdir(sessions_dir())
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(sessions_dir(), n)) as f:
                s = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(s, dict) or not s.get("project") or not s.get("role") or path_locked(str(s.get("dir") or "")):
            continue
        s["running"] = s.get("ended") is None and _alive(s.get("pid") or 0, float(s.get("started") or 0))
        out.append(s)
    out.sort(key=lambda s: -(s.get("started") or 0))
    return out


class Tracker(threading.Thread):
    """Which agents are up: recorded sessions, plus their windows for Jump."""

    def __init__(self, interval: float = 2.0) -> None:
        super().__init__(name="agent-tracker", daemon=True)
        self.interval = interval
        self.sessions: list[dict] = []
        self.windows: dict[str, dict] = {}     # title → hyprland client
        self.tmux: dict[str, int] = {}         # tmux session → windows attached
        self.version = 0
        self._stop = threading.Event()
        self._wake = threading.Event()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def poke(self) -> None:
        self._wake.set()

    def _windows(self) -> dict[str, dict]:
        hyprctl = _hyprctl()
        if not hyprctl:
            return {}
        try:
            r = subprocess.run([hyprctl, "-j", "clients"], capture_output=True, text=True, timeout=4)
            clients = json.loads(r.stdout) if r.returncode == 0 else []
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}
        out = {}
        for c in clients if isinstance(clients, list) else []:
            if not isinstance(c, dict):
                continue
            for key in ("title", "initialTitle"):
                t = str(c.get(key) or "")
                if t.startswith(TITLE_PREFIX):
                    out[t] = c
                    break
        return out

    def run(self) -> None:
        while not self._stop.is_set():
            sessions, windows = load_sessions(), self._windows()
            tm = tmux_sessions() if any(s.get("tmux") for s in sessions) else {}
            sig_new = ([(s["project"], s["role"], s["running"], s.get("ended")) for s in sessions], sorted(windows),
                       sorted(tm.items()))
            sig_old = ([(s["project"], s["role"], s["running"], s.get("ended")) for s in self.sessions],
                       sorted(self.windows), sorted(self.tmux.items()))
            self.sessions, self.windows, self.tmux = sessions, windows, tm
            if sig_new != sig_old:
                self.version += 1
            self._wake.wait(self.interval)
            self._wake.clear()

    # ── questions the UI asks ────────────────────────────────────────
    def for_project(self, name: str) -> list[dict]:
        seen, out = set(), []
        for s in self.sessions:
            if s["project"] == name and s["role"] not in seen:
                seen.add(s["role"])
                out.append(s)
        return out

    def running(self, name: str, role_: str | None = None) -> bool:
        return any(s["running"] for s in self.sessions
                   if s["project"] == name and (role_ is None or s["role"] == role_))

    def running_count(self, name: str) -> int:
        return len({s["role"] for s in self.sessions if s["project"] == name and s["running"]})

    def window(self, name: str, role_: str) -> dict | None:
        return self.windows.get(window_title(name, role_))

    def detached(self, name: str, role_: str) -> bool:
        """Running in tmux with no window looking at it: Attach, not Jump."""
        s = next((s for s in self.sessions if s["project"] == name and s["role"] == role_), None)
        if not s or not s.get("tmux") or self.window(name, role_):
            return False
        return self.tmux.get(s["tmux"]) == 0

    def jump(self, name: str, role_: str) -> str | None:
        """Focus an agent's window. Returns an error message, or None."""
        dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
        win = self.window(name, role_)
        if dry:
            target = f"address:{win['address']}" if win else f"title:^{re.escape(window_title(name, role_))}$"
            with open(dry, "a") as f:
                f.write(f"hyprctl dispatch focuswindow {target}\n")
            return None
        hyprctl = _hyprctl()
        if not hyprctl:
            return "hyprctl not found"
        target = f"address:{win['address']}" if win else f"title:^{re.escape(window_title(name, role_))}$"
        try:
            r = subprocess.run([hyprctl, "dispatch", "focuswindow", target], capture_output=True, text=True, timeout=4)
        except (OSError, subprocess.SubprocessError) as e:
            return str(e)[:100]
        if r.returncode != 0 or "ok" not in r.stdout.lower():
            return (r.stderr or r.stdout).strip()[:100] or "no such window"
        return None


def short_name(agent_id: str) -> str:
    """builder-fable-1 → fable · verifier-sonnet-1 → verifier · builder-opus-2 → opus-2"""
    a = agent_id.lower()
    if a.startswith("head"):
        return "head"
    if a.startswith("verifier"):
        m = re.search(r"-(\d+)$", a)
        return "verifier" if not m or m.group(1) == "1" else f"verifier-{m.group(1)}"
    m = re.match(r"(?:builder|worker|agent)-([a-z0-9]+)(?:-(\d+))?$", a)
    if m:
        return m.group(1) if not m.group(2) or m.group(2) == "1" else f"{m.group(1)}-{m.group(2)}"
    return agent_id[:14]


def now() -> float:
    return time.time()
