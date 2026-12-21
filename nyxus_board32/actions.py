"""The only place the cockpit changes anything, and only when the Owner says so.

Two kinds of action live here.

Owner actions on the board (post a message as Owner, mint an unlock token,
release a held task, record a decision on a staged root script, pause a
lane) are done by running the real `nyx-board ...` command, exactly as the
Owner would type it. The board's own Owner check is not bypassed, faked or
answered for you: the board issues a one-time code, the cockpit shows it,
and the Owner types it. The cockpit only carries those keystrokes to the
command. Nothing here ever knows a code in advance or sends one by itself.

Local actions (create a project folder, git init, open a link, copy text)
touch only what they name. A new project is made with mkdir, which fails
rather than overwrite. `gh repo create` is built here but only ever run
after its own, second confirmation. Nothing in this file runs sudo.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pty
import re
import shlex
import shutil
import subprocess
import termios
import threading
import time

from .board import cli_path
from .projects import is_locked, path_locked, vault_root
from .textutil import clean

CODE_RE = re.compile(r"Enter code \[([0-9A-Za-z]{2,12})\]")
CHALLENGE_SECONDS = 55.0     # the board's challenge lives 60 s
RUN_SECONDS = 20.0
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_RUN = os.path.join(ROOT, "bin", "nyxus-root-run")
UNLOCK_ACTIONS = ("unlock_path", "approve_delete", "approve_system", "waive_stage1_3party", "reassign_specialist")


def _nonblock(fd: int) -> None:
    fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)


def _drain(fd: int) -> str:
    out = b""
    while True:
        try:
            chunk = os.read(fd, 65536)
        except (BlockingIOError, InterruptedError):
            break
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    return out.decode("utf-8", "replace")


class OwnerRun:
    """One real `nyx-board` Owner command, on a terminal of its own.

    The board insists that an Owner command comes from a terminal, and asks
    for a one-time code. The command gets a private pseudo-terminal; its
    prompt is read, the code it names is shown to the Owner, and what the
    Owner types is passed on. States: starting → need_code → running → done.
    """

    def __init__(self, args: list[str], label: str, cli: str | None = None):
        self.args = list(args)
        self.label = label
        self.cli = cli or cli_path()
        self.state = "starting"
        self.code = ""          # the code the board asked for (shown, never auto-sent)
        self.ok = False
        self.rc: int | None = None
        self.error = ""
        self.result: object = None
        self._out = ""
        self._err = ""
        self._proc: subprocess.Popen | None = None
        self._master = -1
        self._t0 = time.monotonic()
        self._code_at = 0.0
        self._sent = False

    @property
    def command(self) -> str:
        return shlex.join(["nyx-board", *self.args])

    def start(self) -> "OwnerRun":
        if not self.cli:
            self._finish(False, "nyx-board CLI not found on PATH")
            return self
        master, slave = pty.openpty()
        try:
            attrs = termios.tcgetattr(slave)
            attrs[3] &= ~(termios.ECHO | termios.ECHONL)       # typed code is not echoed back into the output
            attrs[1] &= ~termios.OPOST                         # no \n → \r\n rewriting of the JSON
            termios.tcsetattr(slave, termios.TCSANOW, attrs)
            self._proc = subprocess.Popen([self.cli, "--no-autostart", "--json", *self.args], stdin=slave,
                                          stdout=slave, stderr=subprocess.PIPE, close_fds=True,
                                          start_new_session=True)
        except (OSError, termios.error) as e:
            os.close(master)
            os.close(slave)
            self._finish(False, f"cannot run nyx-board: {e}")
            return self
        os.close(slave)
        self._master = master
        _nonblock(master)
        _nonblock(self._proc.stderr.fileno())
        return self

    def poll(self) -> str:
        """Advance; call every frame while a sheet is open. Returns the state."""
        if self.state == "done" or self._proc is None:
            return self.state
        self._err += _drain(self._proc.stderr.fileno())
        self._out += _drain(self._master)
        if self.state == "starting":
            m = CODE_RE.search(self._err)
            if m:
                self.code = m.group(1)
                self.state = "need_code"
                self._code_at = time.monotonic()
        rc = self._proc.poll()
        if rc is not None:
            self._err += _drain(self._proc.stderr.fileno())
            self._out += _drain(self._master)
            self.rc = rc
            err = CODE_RE.sub("", self._err)
            err = re.sub(r"Owner TTY confirmation required for '[^']*'\.\s*:?", "", err)
            if rc == 0:
                try:
                    self.result = json.loads(self._out) if self._out.strip() else None
                except ValueError:
                    self.result = None
                self._finish(True, "")
            else:
                self._finish(False, clean(err or self._out, 300) or f"nyx-board exited {rc}")
            return self.state
        now = time.monotonic()
        if self.state == "need_code" and now - self._code_at > CHALLENGE_SECONDS:
            self.cancel("the code expired (60 s). Nothing was changed.")
        elif self.state in ("starting", "running") and now - (self._code_at if self._sent else self._t0) > RUN_SECONDS:
            self.cancel("the board did not answer in time. Nothing was confirmed.")
        return self.state

    def remaining(self) -> float:
        return max(0.0, CHALLENGE_SECONDS - (time.monotonic() - self._code_at)) if self.state == "need_code" else 0.0

    def send_code(self, typed: str) -> None:
        """Pass on what the Owner typed. Only ever called from a key press."""
        if self.state != "need_code" or self._sent:
            return
        try:
            os.write(self._master, (typed.strip() + "\n").encode())
        except OSError as e:
            self.cancel(f"could not answer the board: {e}")
            return
        self._sent = True
        self._code_at = time.monotonic()
        self.state = "running"

    def cancel(self, why: str = "cancelled. Nothing was changed.") -> None:
        if self.state == "done":
            return
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                try:
                    self._proc.kill()
                except OSError:
                    pass
        self._finish(False, why)

    def _finish(self, ok: bool, error: str) -> None:
        self.ok, self.error, self.state = ok, error, "done"
        if self._master >= 0:
            try:
                os.close(self._master)
            except OSError:
                pass
            self._master = -1
        if self._proc is not None and self._proc.stderr:
            try:
                self._proc.stderr.close()
            except OSError:
                pass

    def secret(self, key: str = "token") -> str:
        """A value from the result that must not be drawn (an unlock token)."""
        r = self.result
        return str(r.get(key) or "") if isinstance(r, dict) else ""


# ── the commands, exactly as the Owner would type them ───────────────
def post_args(project: str, channel: str, body: str, task: str = "") -> list[str]:
    a = ["post", "--project", project, "--role", "owner", "--agent-id", "owner", "--channel", channel]
    if task:
        a += ["--task", task]
    return [*a, body]


def unlock_args(project: str, action: str, targets: list[str], reason: str, ttl: str, task: str = "",
                single_use: bool = True) -> list[str]:
    a = ["owner", "unlock", "--project", project, "--action", action]
    for t in targets:
        a += ["--target", t]
    if task:
        a += ["--task", task]
    a += ["--reason", reason, "--ttl", ttl]
    if single_use:
        a.append("--single-use")
    return a


def unhold_args(task: str, note: str, reset_lockouts: bool = False) -> list[str]:
    return ["owner", "unhold", task, "--note", note, *(["--reset-lockouts"] if reset_lockouts else [])]


def decide_root_args(script_id: str, decision: str, note: str = "") -> list[str]:
    return ["owner", "decide-root", script_id, decision, *(["--note", note] if note else [])]


def lane_args(project: str, lane: str, pause: bool, reason: str = "") -> list[str]:
    a = ["queue", "pause" if pause else "resume", "--project", project, "--lane", lane, "--owner"]
    return [*a, "--reason", reason] if pause and reason else a


def priority_args(task: str, priority: int) -> list[str]:
    return ["queue", "priority", task, str(priority), "--owner"]


_TARGET = re.compile(r"ZONE:[A-Z][A-Z0-9_]+|(?<![\w/.-])(?:[\w.-]+/)+[\w.*-]+(?:\.\w+)?")


def guess_unlock(msg: dict) -> dict:
    """A starting point for the token sheet, from the message that asked. The Owner edits it."""
    body = str(msg.get("full") or msg.get("body") or "")
    low = body.lower()
    action = "unlock_path"
    if "delet" in low or "rm " in low or "remove" in low:
        action = "approve_delete"
    elif "system" in low and "zone" in low or "approve_system" in low:
        action = "approve_system"
    elif "waive" in low or "3-party" in low or "3party" in low:
        action = "waive_stage1_3party"
    targets = []
    for m in _TARGET.findall(body):
        if m not in targets and not is_locked(m):
            targets.append(m)
    return {"action": action, "targets": targets[:4], "task": msg.get("task") or "", "ttl": "30m",
            "reason": clean(f"Requested by {msg.get('author') or 'agent'}", 120), "single_use": True}


# ── staged root scripts: look, hash, never run from here ─────────────
def inspect_script(path: str, pinned: str) -> dict:
    """The file as it is on disk right now, against the SHA-256 that was staged."""
    out = {"path": path, "pinned": pinned, "actual": "", "match": False, "exists": False, "size": 0, "head": [],
           "error": ""}
    if path_locked(path):
        out["error"] = "locked path: not opened"
        return out
    try:
        with open(path, "rb") as f:
            data = f.read(2_000_000)
    except OSError as e:
        out["error"] = clean(str(e), 120)
        return out
    out.update(exists=True, size=len(data), actual=hashlib.sha256(data).hexdigest())
    out["match"] = bool(pinned) and out["actual"] == pinned.lower()
    out["head"] = [clean(ln, 200) for ln in data.decode("utf-8", "replace").splitlines()[:400]]
    return out


def root_command(path: str, mode: str = "--dry-run") -> str:
    """What the Owner would type. --apply is prefixed with sudo for them to run; we never do."""
    cmd = shlex.join([path, mode])
    return cmd if mode == "--dry-run" else "sudo " + cmd


def root_window(path: str, sha: str, apply: bool) -> str | None:
    """A visible terminal running the guarded helper (verifies the hash, dry-runs, asks before sudo)."""
    ghostty = shutil.which("ghostty")
    if not ghostty:
        return None
    return shlex.join([ghostty, "--title=NYXUS-ROOT-SCRIPT", "-e", ROOT_RUN, "--sha256", sha,
                       *(["--offer-apply"] if apply else []), path])


def copy_text(text: str) -> str | None:
    """Put text on the clipboard. Returns an error message, or None."""
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    if dry:
        with open(dry, "a") as f:
            f.write(f"copy {len(text)} chars\n")
        return None
    tool = shutil.which("wl-copy") or shutil.which("xclip")
    if not tool:
        return "no clipboard tool (wl-copy) found"
    try:
        args = [tool] if tool.endswith("wl-copy") else [tool, "-selection", "clipboard"]
        subprocess.run(args, input=text.encode(), timeout=3, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return clean(str(e), 80)
    return None


def open_url(url: str) -> str | None:
    """Open an https page in the browser. Returns an error message, or None."""
    if not url.startswith("https://"):
        return "not an https link"
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    if dry:
        with open(dry, "a") as f:
            f.write(f"xdg-open {url}\n")
        return None
    opener = shutil.which("xdg-open")
    if not opener:
        return "xdg-open not found"
    try:
        subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return clean(str(e), 80)
    return None


# ── new projects ─────────────────────────────────────────────────────
_NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def name_problem(name: str, root: str | None = None) -> str | None:
    """Why this cannot be the name of a new project, or None if it can."""
    root = root or vault_root()
    if not name:
        return "Type a name for the new project."
    if not _NAME_OK.match(name):
        return "Start with a letter or digit. Letters, digits, dash, underscore and dot only."
    if is_locked(name):
        return "Names matching a private lock are reserved."
    try:
        names = os.listdir(root)
    except OSError:
        return f"{root} is not there to create it in."
    for n in names:
        if n.lower() == name.lower():
            return f"That name is taken: {n}"
    return None


class Job(threading.Thread):
    """Slow local work (git init, gh, registering) off the render thread."""

    def __init__(self, fn, *args):
        super().__init__(daemon=True)
        self.fn, self.args = fn, args
        self.done = False
        self.steps: list[tuple[bool, str]] = []    # (ok, what happened)
        self.start()

    def run(self) -> None:
        try:
            self.fn(self, *self.args)
        except Exception as e:  # report it; never take the board down
            self.steps.append((False, f"{type(e).__name__}: {e}"))
        self.done = True

    @property
    def ok(self) -> bool:
        return self.done and all(ok for ok, _ in self.steps)


def _sh(cmd: list[str], cwd: str | None = None, timeout: float = 30) -> tuple[bool, str]:
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    if dry and os.path.basename(cmd[0]) == "gh":
        with open(dry, "a") as f:
            f.write(shlex.join(cmd) + "\n")
        return True, ""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return False, clean(str(e), 160)
    return p.returncode == 0, clean(p.stderr or p.stdout, 200)


def board_can_add(cli: str | None = None) -> bool:
    """Does this board have `project add --tier` (the write-gate build)?"""
    cli = cli or cli_path()
    if not cli:
        return False
    ok, _ = _sh([cli, "--no-autostart", "project", "add", "--help"], timeout=10)
    return ok


def create_project(job: Job, name: str, git: bool, tier: str, cli: str | None = None) -> None:
    """mkdir in the vault (never overwrites) → optional git init → optional board registration."""
    root = vault_root()
    problem = name_problem(name, root)
    if problem:
        job.steps.append((False, problem))
        return
    path = os.path.join(root, name)
    try:
        os.mkdir(path)      # fails rather than touch anything that is already there
    except OSError as e:
        job.steps.append((False, clean(str(e), 160)))
        return
    job.steps.append((True, f"created {path}"))
    if git:
        g = shutil.which("git")
        ok, msg = _sh([g, "init", "-q", "-b", "main", path]) if g else (False, "git not found")
        job.steps.append((ok, "git init (branch main)" if ok else f"git init failed: {msg}"))
    if tier in ("governed", "light", "free"):
        cli = cli or cli_path()
        if not cli:
            job.steps.append((False, "not registered: nyx-board CLI not found"))
            return
        if board_can_add(cli):
            ok, msg = _sh([cli, "project", "add", path, "--tier", tier])
        elif tier == "governed":
            ok, msg = _sh([cli, "project", "create", name, "--name", name, "--repo", path])
        else:
            ok, msg = False, f"this board build has no '{tier}' tier yet (needs the write-gate build)"
        job.steps.append((ok, f"registered on the board as {tier}" if ok else f"not registered: {msg}"))


def gh_create_command(name: str, path: str) -> list[str]:
    """Private, with this folder as its source. No --push: nothing is uploaded by this."""
    return ["gh", "repo", "create", name, "--private", "--source", path, "--remote", "origin"]


def gh_create(job: Job, name: str, path: str) -> None:
    gh = os.environ.get("NYXUS_BOARD32_GH") or shutil.which("gh")
    if not gh:
        job.steps.append((False, "gh is not installed"))
        return
    if path_locked(path):
        job.steps.append((False, "locked folder"))
        return
    cmd = gh_create_command(name, path)
    ok, msg = _sh([gh, *cmd[1:]], timeout=60)
    job.steps.append((ok, "private GitHub repository created (nothing pushed)" if ok else f"gh: {msg}"))
