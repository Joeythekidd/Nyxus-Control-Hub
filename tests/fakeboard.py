"""A throwaway nyxus-board for tests: its own folder, database, socket and daemon.

The real `nyx-board` CLI is used, pointed at a temporary NYX_BOARD_HOME, so
the cockpit is tested against the real protocol while the live board
(~/.nyxus/control) is never opened. The daemon the CLI auto-starts for the
temporary home is stopped again in stop().

Owner-only commands need the board's one-time code typed on a terminal.
In tests, owner() plays the Owner: it runs the command on a pseudo-terminal
and answers with the code the board asked for. (The cockpit never does
this for a real Owner; see nyxus_board32/actions.py.)
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shutil
import subprocess
import tempfile
import termios
import time

_BUNDLED_CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine", "bin", "nyx-board")
# The engine bundled under engine/ first, so the suites test exactly what ships;
# NYXUS_TEST_BOARD_CLI picks another one, and PATH is the last resort.
CLI = (os.environ.get("NYXUS_TEST_BOARD_CLI")
       or (_BUNDLED_CLI if os.access(_BUNDLED_CLI, os.X_OK) else None)
       or shutil.which("nyx-board") or "")
LIVE_HOME = os.path.realpath(os.path.expanduser("~/.nyxus/control"))



def _take_controlling_tty() -> None:
    """In the child, after setsid: the pty on fd 0 becomes its controlling terminal,
    as a terminal window's is. The macOS Owner check asks `ps` for it (Linux reads
    /proc/<pid>/fd), so a test pty must be a real controlling terminal on both."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

class FakeBoard:
    def __init__(self, cli: str | None = None):
        self.cli_path = cli or CLI
        if not self.cli_path:
            raise RuntimeError("nyx-board CLI not found")
        self.tmp = tempfile.mkdtemp(prefix="nyxus-fakeboard-")
        self.home = os.path.join(self.tmp, "control")
        if os.path.realpath(self.home) == LIVE_HOME or os.path.realpath(self.home).startswith(LIVE_HOME + os.sep):
            raise RuntimeError("refusing to run tests against the live board")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NYX_BOARD_")}
        self.env.update(NYX_BOARD_HOME=self.home, PYTHONDONTWRITEBYTECODE="1")
        self.n = 0

    # ── plumbing ─────────────────────────────────────────────────────
    def cli(self, *args: str, check: bool = True):
        p = subprocess.run([self.cli_path, "--json", *args], env=self.env, capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            if check:
                raise RuntimeError(f"nyx-board {' '.join(args)} failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}")
            return None
        try:
            return json.loads(p.stdout)
        except ValueError:
            return p.stdout

    def owner(self, *args: str, wrong: bool = False):
        """Run an Owner command on a pty and answer the board's challenge."""
        master, slave = pty.openpty()
        proc = subprocess.Popen([self.cli_path, "--json", *args], env=self.env, stdin=slave, stdout=slave, stderr=slave,
                                close_fds=True, start_new_session=True, preexec_fn=_take_controlling_tty)
        os.close(slave)
        out, answered, end = "", False, time.monotonic() + 20
        try:
            while time.monotonic() < end:
                r, _, _ = select.select([master], [], [], 0.2)
                if r:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    out += chunk.decode("utf-8", "replace")
                    m = re.search(r"Enter code \[([0-9A-Za-z]+)\]", out)
                    if m and not answered:
                        answered = True
                        os.write(master, (("0000" if wrong else m.group(1)) + "\n").encode())
                elif proc.poll() is not None:
                    break
            rc = proc.wait(timeout=5)
        finally:
            os.close(master)
        if rc != 0:
            raise RuntimeError(f"owner command failed ({rc}): {out}")
        tail = out[out.rfind("]: ") + 3:] if "]: " in out else out
        start = min((i for i in (tail.find("{"), tail.find("[")) if i >= 0), default=-1)
        try:
            return json.loads(tail[start:]) if start >= 0 else tail
        except ValueError:
            return tail

    def stop(self) -> None:
        subprocess.run([self.cli_path, "daemon", "stop"], env=self.env, capture_output=True, text=True, timeout=15)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self) -> "FakeBoard":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    # ── building a scenario ──────────────────────────────────────────
    def project(self, pid: str, repo: str, name: str | None = None, machine: str = "TestBox") -> dict:
        os.makedirs(repo, exist_ok=True)
        return self.cli("project", "create", pid, "--name", name or pid, "--repo", repo, "--machine", machine)

    def head(self, pid: str, agent: str = "head-test-1", model: str = "claude-opus-5-5") -> dict:
        r = self.cli("claim-head", "--project", pid, "--agent-id", agent, "--model", model)
        # A fresh board does not know every model name the tests use.
        for pattern, tier in (("fable", "flagship"), ("opus", "flagship"), ("sonnet", "mid"), ("codex", "mid")):
            self.cli("models", "set", pattern, tier, "--project", pid, "--agent-id", agent, check=False)
        return r

    def task(self, pid: str, title: str, head: str = "head-test-1", tier: str = "mid", specialist: str | None = None,
             priority: int = 2, extra: tuple = ()) -> str:
        a = ["task", "create", "--project", pid, "--agent-id", head, "--title", title, "--tier", tier,
             "--priority", str(priority), "--evidence", "checked in the test fixture"]
        if specialist:
            a += ["--specialist", specialist]
        return self.cli(*a, *extra)["id"]

    def ticket(self, task: str, role: str, worktree: str, head: str = "head-test-1", **kw) -> str:
        a = ["ticket", "issue", "--task", task, "--role", role, "--worktree", worktree, "--head-id", head]
        if role == "builder":
            a += ["--write-glob", "**"]
        for k, v in kw.items():
            a += [f"--{k.replace('_', '-')}", str(v)]
        return self.cli(*a)["id"]

    def take(self, ticket: str, agent: str, model: str, specialist: str | None = None) -> dict:
        a = ["ticket", "take", ticket, "--agent-id", agent, "--model", model]
        if specialist:
            a += ["--specialist", specialist]
        return self.cli(*a)

    def submit(self, ticket: str, agent: str, commit: str = "cafebabe01") -> dict:
        return self.cli("ticket", "submit-build", ticket, "--agent-id", agent, "--commit", commit, "--path", "src/app.py",
                        "--summary", "built in the test fixture")

    def verdict(self, task: str, stage: int, agent: str, model: str, verdict: str, commit: str = "cafebabe01") -> dict:
        return self.cli("verdict", "submit", "--task", task, "--stage", str(stage), "--agent-id", agent, "--model", model,
                        "--verdict", verdict, "--commit", commit, "--summary", f"stage {stage} {verdict}",
                        "--check", "python3 -m unittest::0::OK" if verdict == "PASS" else "python3 -m unittest::1::FAILED")

    def land(self, task: str, head: str = "head-test-1", commit: str = "cafebabe01") -> dict:
        return self.cli("land", "--task", task, "--agent-id", head, "--commit", commit, "--github-sha", commit)

    def post(self, pid: str, role: str, agent: str, body: str, channel: str = "board", task: str | None = None) -> dict:
        a = ["post", "--project", pid, "--role", role, "--agent-id", agent, "--channel", channel]
        if task:
            a += ["--task", task]
        return self.cli(*a, body)

    def owner_post(self, pid: str, body: str, channel: str = "owner") -> dict:
        return self.owner("post", "--project", pid, "--role", "owner", "--agent-id", "owner", "--channel", channel, body)

    @staticmethod
    def write_root_script(path: str, marker: str = "") -> str:
        """A well-formed staged script: --dry-run / --apply / --undo, and it only ever echoes."""
        with open(path, "w") as f:
            f.write("#!/usr/bin/env bash\n# test root script: prints what it would do, changes nothing\n"
                    'case "${1:-}" in\n'
                    f'  --dry-run) echo "DRY-RUN ok {marker}" ;;\n'
                    f'  --apply) echo "APPLIED {marker}" ;;\n'
                    f'  --undo) echo "UNDONE {marker}" ;;\n'
                    '  *) echo "usage: $0 --dry-run|--apply|--undo" >&2; exit 2 ;;\nesac\n')
        os.chmod(path, 0o755)
        return path

    def stage_root(self, pid: str, path: str, agent: str, summary: str = "test root script", task: str | None = None) -> dict:
        a = ["root-script", "stage", "--project", pid, "--path", path, "--summary", summary, "--agent-id", agent]
        if task:
            a += ["--task", task]
        return self.cli(*a)

    def full_cycle(self, pid: str, title: str, wt: str, builder=("builder-opus-1", "claude-opus-5-5"),
                   verifier=("verifier-sonnet-1", "claude-sonnet-5-5"), head=("head-test-1", "claude-opus-5-5"),
                   upto: str = "LANDED", **task_kw) -> str:
        """One task driven to a stage: BUILDING, STAGE_1_VERIFY, STAGE_2_HEAD or LANDED."""
        t = self.task(pid, title, head[0], **task_kw)
        b = self.ticket(t, "builder", wt, head[0])
        self.take(b, *builder)
        if upto == "BUILDING":
            return t
        self.n += 1
        commit = f"c0ffee{self.n:04d}"
        self.submit(b, builder[0], commit)
        if upto == "STAGE_1_VERIFY":
            return t
        v = self.ticket(t, "verifier", wt, head[0])
        self.take(v, *verifier)
        self.verdict(t, 1, verifier[0], verifier[1], "PASS", commit)
        if upto == "STAGE_2_HEAD":
            return t
        self.verdict(t, 2, head[0], head[1], "PASS", commit)
        self.land(t, head[0], commit)
        return t

    def strike(self, task: str, wt: str, builder: tuple, verifier: tuple, head: str = "head-test-1",
               specialist: str | None = None) -> dict:
        """One failed build cycle: issue, take, submit, Stage 1 FAIL."""
        kw = {"specialist": specialist} if specialist else {}
        b = self.ticket(task, "builder", wt, head, **kw)
        self.take(b, builder[0], builder[1], specialist)
        self.n += 1
        commit = f"bad{self.n:07d}"
        self.submit(b, builder[0], commit)
        v = self.ticket(task, "verifier", wt, head)
        self.take(v, *verifier)
        return self.verdict(task, 1, verifier[0], verifier[1], "FAIL", commit)


if __name__ == "__main__":
    # A quick look at what a seeded board contains.
    with FakeBoard() as fb:
        repo = os.path.join(fb.tmp, "repo")
        fb.project("demo", repo)
        fb.head("demo")
        fb.full_cycle("demo", "First task", os.path.join(repo, "wt1"))
        print(json.dumps(fb.cli("boot", "--project", "demo")["pipeline_counts"]))
