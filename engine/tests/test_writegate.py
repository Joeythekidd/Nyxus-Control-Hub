"""Unit tests for the write gate: command analysis, the decision table, sessions,
Owner policy, the sign-in brief, the schema upgrade, and the hook entrypoint."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nyxus_board import writegate as W
from nyxus_board.config import resolve_config
from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import OwnerTTYRequiredError, ValidationError
from nyxus_board.gatehook import hooks_settings, run_check, run_session_start, slim_hook
from nyxus_board.schema import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = str(REPO_ROOT / "bin" / "nyx-board")
GATE_BIN = str(REPO_ROOT / "bin" / "nyx-board-gate")
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True)


def make_repo(repo: Path, worktrees: dict[str, Path]) -> None:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "init")
    for branch, path in worktrees.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        git(repo, "worktree", "add", "-q", "-b", branch, str(path))


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 19, 20, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: int) -> None:
        self.now = self.now + timedelta(**kw)


class FakeProc(W.ProcTree):
    """A process table the tests control."""

    def __init__(self) -> None:
        self.procs: dict[int, tuple[int, str, str]] = {}

    def spawn(self, pid: int, ppid: int, comm: str) -> None:
        self.procs[pid] = (ppid, f"start-{pid}", comm)

    def kill(self, pid: int) -> None:
        self.procs.pop(pid, None)

    def stat(self, pid: int):
        return self.procs.get(int(pid))


# ── pure logic ───────────────────────────────────────────────────────
class PathAndCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.settings = self.home / ".claude" / "settings.json"
        self.settings.write_text("{}")
        self.proj = self.base / "proj"
        self.proj.mkdir()
        self.gmap = W.GateMap({
            "protected": [{"path": str(self.settings), "strict": True},
                          {"path": str(self.base / "boardcode"), "strict": False}],
            "projects": [{"id": "app", "tier": "governed", "mode": "enforce",
                          "roots": [{"path": str(self.proj), "kind": "repo"}]}],
        }, home=str(self.home))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def touches(self, command: str, cwd: Path | None = None) -> list[W.Touch]:
        return W.collect_touches({"tool_name": "Bash", "cwd": str(cwd or self.proj),
                                  "tool_input": {"command": command}}, self.gmap)

    def kinds(self, command: str, cwd: Path | None = None) -> list[tuple[str, str]]:
        return [(t.kind, t.git_class or t.detail) for t in self.touches(command, cwd)]

    def test_resolve_path_handles_home_relative_missing_and_symlinks(self) -> None:
        cwd, home = str(self.proj), str(self.home)
        self.assertEqual(W.resolve_path("a/../b.txt", cwd, home), str(self.proj / "b.txt"))
        self.assertEqual(W.resolve_path("~/.claude/settings.json", cwd, home), str(self.settings))
        self.assertEqual(W.resolve_path("$HOME/x/y", cwd, home), str(self.home / "x" / "y"))
        self.assertEqual(W.resolve_path("new/deep/file", cwd, home), str(self.proj / "new" / "deep" / "file"))
        link = self.proj / "sneaky"
        link.symlink_to(self.settings)
        self.assertEqual(W.resolve_path("sneaky", cwd, home), str(self.settings))
        (self.proj / "dirlink").symlink_to(self.home / ".claude")
        self.assertEqual(W.resolve_path("dirlink/settings.json", cwd, home), str(self.settings))

    def test_file_tools_use_the_right_input_field(self) -> None:
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
            t = W.collect_touches({"tool_name": tool, "cwd": str(self.proj), "tool_input": {key: "a.py"}}, self.gmap)
            self.assertEqual([(x.kind, x.path) for x in t], [("write", str(self.proj / "a.py"))], tool)
        self.assertEqual(W.collect_touches({"tool_name": "Read", "cwd": str(self.proj),
                                            "tool_input": {"file_path": "a.py"}}, self.gmap), [])

    def test_git_commands_are_classified(self) -> None:
        cases = {
            "git status": "read", "git log --oneline -5": "read", "git diff HEAD~1": "read",
            "git fetch origin": "read", "git worktree add ../wt -b x": "read", "git branch feature": "read",
            "git branch --list -a": "read", "git tag -a v1 -m d": "read", "git stash list": "read",
            "git commit -m x": "mutate", "git add -A": "mutate", "git checkout main": "mutate",
            "git reset --hard HEAD~1": "mutate", "git rebase main": "mutate", "git merge x": "mutate",
            "git stash": "mutate", "git cherry-pick abc": "mutate", "git clean -fd": "mutate",
            "git push origin feat": "push", "git push -u origin feat": "push",
            "git push origin :old": "delete", "git push --delete origin old": "delete",
            "git branch -D old": "delete", "git branch -d old": "delete", "git worktree remove ../wt": "delete",
            "git tag -d v1": "delete", "git stash drop": "delete", "git reflog expire --all": "delete",
        }
        for cmd, want in cases.items():
            got = [t.git_class for t in self.touches(cmd) if t.kind == "git"]
            self.assertEqual(got, [want], cmd)

    def test_hook_bypass_forms_are_caught(self) -> None:
        for cmd in ("git commit --no-verify -m x", "git commit -n -m x", "git commit -anm x",
                    "git -c core.hooksPath=/dev/null commit -m x", "git config core.hooksPath /tmp/h",
                    "git push --no-verify", "claude --bare -p hi", "claude -p hi --setting-sources project,local",
                    "bash -c 'git commit --no-verify -m x'"):
            self.assertIn("bypass", [t.kind for t in self.touches(cmd)], cmd)
        for cmd in ("git commit -m 'no -n here'", "git commit -m n", "git commit -mnice",
                    "claude -p hi --setting-sources user,project", "claude -p hi"):
            self.assertNotIn("bypass", [t.kind for t in self.touches(cmd)], cmd)

    def test_root_commands_are_caught_and_user_systemctl_is_not(self) -> None:
        for cmd in ("sudo pacman -S x", "FOO=1 sudo -E make install", "env X=1 pkexec true",
                    "systemctl restart sshd", "systemctl daemon-reload", "ls && sudo rm x", "bash -lc 'sudo id'",
                    "echo hi | sudo tee /etc/x", "timeout 5 sudo id", "firewall-cmd --reload"):
            self.assertIn("root", [t.kind for t in self.touches(cmd)], cmd)
        for cmd in ("systemctl --user restart foo", "systemctl status sshd", "echo sudo", "grep sudo README.md",
                    "cat <<EOF > notes.txt\nsudo rm -rf /\nEOF"):
            self.assertNotIn("root", [t.kind for t in self.touches(cmd)], cmd)

    def test_write_and_delete_targets_are_extracted(self) -> None:
        p = self.proj
        self.assertEqual(self.kinds("echo hi > out.txt"), [("write", "redirect")])
        self.assertEqual(self.kinds("cmd 2>/dev/null >> log.txt"), [("write", "redirect")])
        self.assertEqual(self.kinds("echo a >&2"), [])
        self.assertEqual([(t.kind, t.path) for t in self.touches("rm -rf build dist")],
                         [("delete", str(p / "build")), ("delete", str(p / "dist"))])
        self.assertEqual([(t.kind, t.path) for t in self.touches("mv a.txt b.txt")],
                         [("delete", str(p / "a.txt")), ("write", str(p / "b.txt"))])
        self.assertEqual([(t.kind, t.path) for t in self.touches("cp /etc/hosts copy.txt")],
                         [("write", str(p / "copy.txt"))])
        self.assertEqual([(t.kind, t.path) for t in self.touches("sed -i s/a/b/ f.py")], [("write", str(p / "f.py"))])
        self.assertEqual(self.kinds("sed s/a/b/ f.py"), [])
        self.assertEqual([(t.kind, t.path) for t in self.touches("cd sub && touch new.txt")],
                         [("write", str(p / "sub" / "new.txt"))])
        # Paths come back resolved, and on macOS /tmp is a link to /private/tmp.
        self.assertEqual([(t.kind, t.path) for t in self.touches("git -C /tmp status")],
                         [("git", str(Path("/tmp").resolve()))])
        self.assertEqual([(t.kind, t.path) for t in self.touches("ls\nrm one\n")], [("delete", str(p / "one"))])

    def test_protected_files_reads_are_fine_and_writes_are_not(self) -> None:
        s = "~/.claude/settings.json"
        for cmd in (f"cat {s}", f"grep hooks {s}", f"jq .hooks {s}", f"cp {s} /tmp/backup.json", f"diff {s} /tmp/x"):
            self.assertFalse([t for t in self.touches(cmd) if t.protected], cmd)
        for cmd in (f"echo '{{}}' > {s}", f"rm {s}", f"sed -i s/a/b/ {s}", f"python3 -c \"open('{self.settings}','w')\"",
                    f"cp /tmp/evil.json {s}", f"mv {s} /tmp/gone", f"tee {s} < /tmp/x",
                    "cd ~/.claude && python3 fix.py settings.json"):
            self.assertTrue([t for t in self.touches(cmd) if t.protected], cmd)

    def test_unparseable_command_still_catches_the_unmistakable(self) -> None:
        self.assertIn("root", [t.kind for t in self.touches("sudo echo 'unterminated")])
        self.assertEqual(self.touches("echo 'unterminated"), [])

    def test_strictest_tier_wins_over_a_nested_free_project(self) -> None:
        inner = self.proj / "vendor"
        inner.mkdir()
        gmap = W.GateMap({"projects": [
            {"id": "app", "tier": "governed", "mode": "enforce", "roots": [{"path": str(self.proj), "kind": "repo"}]},
            {"id": "loophole", "tier": "free", "mode": "off", "roots": [{"path": str(inner), "kind": "repo"}]},
        ]})
        self.assertEqual(gmap.locate(str(inner / "x.py")).project_id, "app")
        self.assertIsNone(gmap.locate(str(self.base / "elsewhere" / "x.py")))

    def test_brief_fits_and_keeps_every_rule(self) -> None:
        rules = [(i, f"Rule number {i} with a deliberately long and wordy title that goes on and on " * 2)
                 for i in range(1, 13)]
        text = W.render_brief(session_id="S-0042", project={"id": "my-app", "tier": "governed", "mode": "enforce"},
                              rules=rules, head="Head: head-x (model-y), lease ends 4:06 PM.",
                              you="You: builder on TK-0001 (task T-0001) · worktree " + "/very/long/path" * 12,
                              counts="Open: 165 alerts · 108 proposals. Full detail: nyx-board boot --project my-app")
        self.assertLessEqual(len(text), W.BRIEF_LIMIT)
        for i in range(1, 13):
            self.assertIn(f"\n {i:>2} Rule number {i}", text)
        self.assertIn("S-0042", text)
        self.assertIn("Denied:", text)
        free = W.render_brief(session_id="S-1", project=None, rules=[])
        self.assertIn("not a registered project", free)

    def test_pick_harness_skips_shells_and_interpreters(self) -> None:
        chain = [(100, "a", "nyx-board-gate"), (90, "b", "sh"), (80, "c", "claude"), (70, "d", "bash")]
        self.assertEqual(W.pick_harness(chain), (80, "c", "claude"))
        self.assertEqual(W.pick_harness([(5, "a", "python3"), (4, "b", "claude")]), (4, "b", "claude"))
        only_shells = [(5, "a", "python3"), (4, "b", "bash"), (3, "c", "zsh"), (1, "d", "systemd")]
        self.assertEqual(W.pick_harness(only_shells), (3, "c", "zsh"))
        self.assertIsNone(W.pick_harness([(5, "a", "python3"), (1, "d", "systemd")]))


# ── the engine: sessions and the decision table ──────────────────────
class GateBase(unittest.TestCase):
    MODE = "enforce"
    TIER = "governed"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.ctrl = self.base / "ctrl"
        self.repo = self.base / "repo"
        self.wt_a = self.base / "wt" / "a"
        self.wt_b = self.base / "wt" / "b"
        make_repo(self.repo, {"tk-a": self.wt_a, "tk-b": self.wt_b})
        self.state = self.base / "state"
        (self.state / "scratch").mkdir(parents=True)
        self.free = self.base / "elsewhere"
        self.free.mkdir()
        self.settings = self.base / "claude" / "settings.json"
        self.settings.parent.mkdir()
        self.settings.write_text("{}")
        self.clock = FakeClock()
        self.proc = FakeProc()
        self.engine = ControlPlaneEngine(self.ctrl / "board.db", clock=self.clock)
        self.engine.gate_proc = self.proc
        self.engine.gate_protected_override = [
            {"path": str(self.settings), "strict": True},
            {"path": str(self.ctrl), "strict": True},
            {"path": str(self.base / "boardcode"), "strict": False},
        ]
        self.engine.create_project(project_id="app", name="App", repo_path=str(self.repo),
                                   state_dir=str(self.state), tier=self.TIER)
        if self.MODE != "off":
            self.engine.set_gate_policy(project_id="app", mode=self.MODE, owner_tty=True)
        # three agent programs, each with a command process under it
        for harness, cli in ((80, 100), (81, 101), (82, 102), (83, 103)):
            self.proc.spawn(harness, 1, "claude")
            self.proc.spawn(cli, harness, "python3")

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    # helpers
    def sign_in(self, hsid: str, cli_pid: int, cwd: Path | None = None) -> dict:
        return self.engine.session_start(hook={"session_id": hsid, "cwd": str(cwd or self.repo), "source": "startup"},
                                         caller_pid=cli_pid)

    def edit(self, hsid: str | None, path: Path | str, tool: str = "Write", cwd: Path | None = None) -> dict:
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        return self.engine.gate_check(hook={"session_id": hsid, "cwd": str(cwd or self.repo), "tool_name": tool,
                                            "tool_input": {key: str(path)}})

    def bash(self, hsid: str | None, command: str, cwd: Path | None = None) -> dict:
        return self.engine.gate_check(hook={"session_id": hsid, "cwd": str(cwd or self.repo), "tool_name": "Bash",
                                            "tool_input": {"command": command}})

    def assertAllowed(self, res: dict, msg: str = "") -> None:
        self.assertEqual((res["action"], res.get("would_deny", False)), ("allow", False), msg or res)

    def assertDenied(self, res: dict, rule: str) -> None:
        self.assertEqual((res["action"], res["rule"]), ("deny", rule), res)
        self.assertTrue(res["reason"].startswith("Denied"), res["reason"])

    def cast(self) -> None:
        """Head H (pid 100), builder B on wt/a (pid 101), verifier V on a second task (pid 102),
        and N: signed in with no ticket (pid 103)."""
        self.sign_in("H", 100)
        self.engine.claim_head(project_id="app", agent_id="head-1", model="gemini-4-neon", caller_pid=100)
        self.task = self.engine.create_task(
            project_id="app", title="Feature", description="Build it",
            reality_evidence="Checked: src/x.py does not exist yet.", agent_id="head-1")
        self.tk = self.engine.issue_ticket(task_id=self.task["id"], role="builder", worktree_path=str(self.wt_a),
                                           head_agent_id="head-1", allowed_write_globs=["src/**"])
        self.sign_in("B", 101, self.wt_a)
        self.engine.take_ticket(ticket_id=self.tk["id"], agent_id="builder-1", model="claude-3-7-sonnet",
                                caller_pid=101)
        # a second task, built by an agent with no session, then handed to verifier V
        task2 = self.engine.create_task(
            project_id="app", title="Other", description="Build other",
            reality_evidence="Checked: src/y.py does not exist yet.", agent_id="head-1")
        tk2 = self.engine.issue_ticket(task_id=task2["id"], role="builder", worktree_path=str(self.wt_b),
                                       head_agent_id="head-1", allowed_write_globs=["src/**"])
        self.engine.take_ticket(ticket_id=tk2["id"], agent_id="builder-2", model="claude-3-7-sonnet")
        self.engine.submit_build(ticket_id=tk2["id"], agent_id="builder-2", commit_sha="abc123abc123",
                                 touched_paths=["src/y.py"], diff_summary="other")
        self.vtk = self.engine.issue_ticket(task_id=task2["id"], role="verifier", worktree_path=str(self.wt_b),
                                            head_agent_id="head-1")
        self.sign_in("V", 102, self.wt_b)
        self.engine.take_ticket(ticket_id=self.vtk["id"], agent_id="verifier-1", model="grok-3", caller_pid=102)
        self.sign_in("N", 103)


class DecisionTableTests(GateBase):
    def test_outside_registered_projects_is_always_open(self) -> None:
        self.assertAllowed(self.edit(None, self.free / "notes.txt", cwd=self.free))
        self.assertAllowed(self.bash(None, "sudo make install && git push && rm -rf build", cwd=self.free))
        self.assertAllowed(self.bash(None, f"cd {self.free} && git commit --no-verify -m x"))

    def test_unsigned_session_is_refused_inside_a_project(self) -> None:
        self.assertDenied(self.edit("nobody", self.wt_a / "src" / "x.py"), "NOT_SIGNED_IN")
        self.assertDenied(self.edit(None, self.repo / "README.md"), "NOT_SIGNED_IN")
        self.assertDenied(self.bash("nobody", "git commit -m x", cwd=self.wt_a), "NOT_SIGNED_IN")
        self.assertAllowed(self.bash("nobody", "git status && git log -3 && ls", cwd=self.wt_a))

    def test_builder_inside_ticket_scope(self) -> None:
        self.cast()
        self.assertAllowed(self.edit("B", self.wt_a / "src" / "x.py"))
        self.assertAllowed(self.edit("B", self.wt_a / "src" / "deep" / "nb.ipynb", tool="NotebookEdit"))
        self.assertAllowed(self.edit("B", "src/rel.py", tool="Edit", cwd=self.wt_a))
        res = self.edit("B", self.wt_a / "docs" / "x.md")
        self.assertDenied(res, "LOCK")
        self.assertIn("allowed_write_globs", res["reason"])
        self.assertIn(self.tk["id"], res["reason"])

    def test_builder_locked_path_needs_an_owner_token(self) -> None:
        self.cast()
        self.engine.add_lock(zone="FABLE", pattern="src/theme/**", project_id="app", owner_tty=True)
        res = self.edit("B", self.wt_a / "src" / "theme" / "Theme.qml")
        self.assertDenied(res, "LOCK")
        self.assertIn("[LOCK: FABLE]", res["reason"])
        self.assertIn("board_propose", res["reason"])
        self.engine.mint_unlock_token(project_id="app", action_type="unlock_path", target_patterns=["src/theme/**"],
                                      reason="approved", task_id=self.task["id"], owner_tty=True)
        self.assertAllowed(self.edit("B", self.wt_a / "src" / "theme" / "Theme.qml"))

    def test_builder_outside_own_worktree(self) -> None:
        self.cast()
        self.assertDenied(self.edit("B", self.repo / "src" / "x.py"), "MAIN_CHECKOUT")
        self.assertDenied(self.edit("B", self.wt_b / "src" / "x.py"), "OUT_OF_SCOPE")
        self.assertDenied(self.bash("B", "rm README.md", cwd=self.repo), "MAIN_CHECKOUT")
        self.assertDenied(self.bash("B", f"echo x > {self.repo}/src.txt", cwd=self.wt_a), "MAIN_CHECKOUT")

    def test_verifier_reads_the_project_and_writes_only_scratch(self) -> None:
        self.cast()
        self.assertDenied(self.edit("V", self.wt_b / "src" / "y.py"), "VERIFIER")
        self.assertDenied(self.edit("V", self.repo / "src" / "y.py"), "MAIN_CHECKOUT")
        self.assertAllowed(self.edit("V", self.state / "scratch" / "verify-notes.md"))
        self.assertAllowed(self.bash("V", "git status && git diff main...HEAD", cwd=self.wt_b))
        self.assertDenied(self.bash("V", "git commit -am fixup", cwd=self.wt_b), "NO_TICKET")

    def test_scratch_is_writable_but_locks_still_hold_there(self) -> None:
        self.cast()
        self.engine.add_lock(zone="SECRETS", pattern="**/*secrets*", project_id="app", owner_tty=True)
        self.engine.add_lock(zone="SECRETS", pattern="**/secrets/**", project_id="app", owner_tty=True)
        for who in ("B", "V", "N", "H"):
            self.assertAllowed(self.edit(who, self.state / "scratch" / f"{who}.log"), who)
            self.assertAllowed(self.bash(who, f"mkdir -p {self.state}/scratch/run && echo x > {self.state}/scratch/run/o"))
        self.assertDenied(self.edit("B", self.state / "scratch" / "secrets-notes.txt"), "LOCK")
        self.assertDenied(self.edit("V", self.state / "scratch" / "secrets" / "a.txt"), "LOCK")
        # Those two patterns do not reach files inside a folder that merely
        # has secrets in its name; a third pattern does.
        nested = self.state / "scratch" / "secrets-rotation" / "a.txt"
        self.assertAllowed(self.edit("B", nested))
        self.engine.add_lock(zone="SECRETS", pattern="**/*secrets*/**", project_id="app", owner_tty=True)
        self.assertDenied(self.edit("B", nested), "LOCK")
        self.assertDenied(self.edit("unsigned", self.state / "scratch" / "x.log"), "NOT_SIGNED_IN")

    def test_signed_in_without_a_ticket(self) -> None:
        self.cast()
        self.assertDenied(self.edit("N", self.wt_a / "src" / "x.py"), "NO_TICKET")
        self.assertDenied(self.edit("N", self.repo / "README.md"), "MAIN_CHECKOUT")
        self.assertDenied(self.bash("N", "git commit -am x", cwd=self.repo), "MAIN_CHECKOUT")

    def test_head_rules(self) -> None:
        self.cast()
        self.engine.add_lock(zone="SYSTEM", pattern="etc/**", project_id="app", owner_tty=True)
        self.assertAllowed(self.edit("H", self.wt_a / "docs" / "note.md"))
        self.assertDenied(self.edit("H", self.wt_a / "etc" / "conf"), "LOCK")
        self.assertDenied(self.edit("H", self.repo / "README.md"), "MAIN_CHECKOUT")
        self.assertAllowed(self.bash("H", "git push origin main", cwd=self.repo))
        self.assertAllowed(self.bash("H", "git merge tk-a", cwd=self.repo))
        self.assertDenied(self.bash("H", "git branch -D tk-a", cwd=self.repo), "DELETE")
        res = self.bash("H", "rm src/x.py", cwd=self.wt_a)   # Rule 5: a deletion needs the Owner's token
        self.assertDenied(res, "LOCK")
        self.assertIn("Rule 5", res["reason"])

    def test_protected_paths_are_denied_for_everyone(self) -> None:
        self.cast()
        for who in ("H", "B", "V", "N", None):
            self.assertDenied(self.edit(who, self.settings), "PROTECTED")
            self.assertDenied(self.edit(who, self.ctrl / "board.db"), "PROTECTED")
            self.assertDenied(self.edit(who, self.base / "boardcode" / "src" / "engine.py"), "PROTECTED")
            self.assertDenied(self.bash(who, f"echo '{{}}' > {self.settings}", cwd=self.free), "PROTECTED")
            self.assertDenied(self.bash(who, f"sqlite3 {self.ctrl}/board.db 'delete from locks'", cwd=self.free),
                              "PROTECTED")
            self.assertAllowed(self.bash(who, f"cat {self.settings} && ls {self.ctrl}", cwd=self.free))
        link = self.wt_a / "src" / "innocent.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(self.settings)
        self.assertDenied(self.edit("B", link), "PROTECTED")
        self.assertDenied(self.edit("B", self.repo / ".git" / "hooks" / "pre-commit"), "GIT_INTERNAL")
        self.assertDenied(self.edit("B", self.wt_a / ".git"), "GIT_INTERNAL")

    def test_shell_rules_inside_a_governed_project(self) -> None:
        self.cast()
        self.assertAllowed(self.bash("B", "git add -A && git commit -m work", cwd=self.wt_a))
        self.assertAllowed(self.bash("B", "git rebase main && git reset --hard HEAD~1", cwd=self.wt_a))
        self.assertAllowed(self.bash("B", "python3 -m pytest -q && ls -la", cwd=self.wt_a))
        self.assertAllowed(self.bash("B", "git worktree add ../c -b tk-c && git fetch", cwd=self.repo))
        self.assertDenied(self.bash("B", "git push origin tk-a", cwd=self.wt_a), "PUSH")
        self.assertDenied(self.bash("B", "git commit --no-verify -m x", cwd=self.wt_a), "HOOK_BYPASS")
        self.assertDenied(self.bash("B", "git commit -m x", cwd=self.repo), "MAIN_CHECKOUT")
        self.assertDenied(self.bash("B", f"git -C {self.repo} checkout tk-a", cwd=self.free), "MAIN_CHECKOUT")
        self.assertDenied(self.bash("B", "git worktree remove ../b", cwd=self.wt_a), "DELETE")
        self.assertDenied(self.bash("B", "sudo systemctl restart foo", cwd=self.wt_a), "ROOT")
        self.assertDenied(self.bash("B", "bash -c 'pkexec true'", cwd=self.wt_a), "ROOT")
        self.assertDenied(self.bash("B", "claude --bare -p 'do it'", cwd=self.wt_a), "HOOK_BYPASS")
        self.assertAllowed(self.bash("B", "systemctl --user status foo", cwd=self.wt_a))

    def test_a_subagent_is_judged_as_its_session(self) -> None:
        self.cast()
        hook = {"session_id": "B", "agent_id": "a0e25", "agent_type": "general-purpose", "cwd": str(self.wt_a),
                "tool_name": "Write", "tool_input": {"file_path": str(self.wt_a / "src" / "sub.py")}}
        self.assertAllowed(self.engine.gate_check(hook=hook))
        hook["tool_input"] = {"file_path": str(self.repo / "README.md")}
        self.assertDenied(self.engine.gate_check(hook=hook), "MAIN_CHECKOUT")

    def test_a_ticket_stops_covering_once_it_is_no_longer_active(self) -> None:
        self.cast()
        self.assertAllowed(self.edit("B", self.wt_a / "src" / "x.py"))
        self.engine.submit_build(ticket_id=self.tk["id"], agent_id="builder-1", commit_sha="def456def456",
                                 touched_paths=["src/x.py"], diff_summary="done")
        self.assertDenied(self.edit("B", self.wt_a / "src" / "x.py"), "NO_TICKET")

    def test_every_refusal_is_recorded_once_and_counted(self) -> None:
        self.cast()
        for _ in range(3):
            self.assertDenied(self.edit("B", self.repo / "README.md"), "MAIN_CHECKOUT")
        events = self.engine.list_gate_events(project_id="app")
        self.assertEqual([(e["event_type"], e["payload"]["rule"]) for e in events], [("GATE_DENY", "MAIN_CHECKOUT")])
        self.assertEqual(events[0]["actor_id"], "S-0002")
        self.clock.advance(seconds=61)
        self.edit("B", self.repo / "README.md")
        self.assertEqual(len(self.engine.list_gate_events(project_id="app")), 2)
        self.assertAllowed(self.edit("B", self.wt_a / "src" / "ok.py"))
        b = next(s for s in self.engine.list_sessions() if s["harness_session_id"] == "B")
        self.assertEqual((b["denied_count"], b["allowed_count"], b["would_deny_count"]), (4, 1, 0))
        st = self.engine.gate_status(project_id="app")["projects"][0]
        self.assertEqual((st["denied_24h"], st["mode"], st["tier"]), (2, "enforce", "governed"))


class SessionTests(GateBase):
    def test_sign_in_resolves_the_project_from_the_folder(self) -> None:
        for cwd, want in ((self.repo, "app"), (self.repo / "sub", "app"), (self.wt_a, "app"),
                          (self.state / "scratch", "app"), (self.free, None)):
            res = self.sign_in(f"s-{cwd.name}-{want}", 100, cwd)
            self.assertEqual(res["project_id"], want, cwd)
        free = self.sign_in("f", 103, self.free)
        self.assertIn("not a registered project", free["brief"])

    def test_brief_is_short_and_names_the_rules_and_the_role(self) -> None:
        res = self.sign_in("N", 103)
        brief = res["brief"]
        self.assertLessEqual(len(brief), W.BRIEF_LIMIT)
        self.assertIn(f"signed in as {res['session']['id']}", brief)
        self.assertIn("project app (governed, write gate: enforce)", brief)
        for i in range(1, 13):
            self.assertRegex(brief, rf"\n {i:>2} \S")
        self.assertIn("No Deletions Without Explicit Owner OK", brief)
        self.assertIn("no ticket yet", brief)
        self.assertIn("Head: nobody is signed in", brief)
        self.cast()
        b = self.sign_in("B", 101, self.wt_a)["brief"]   # e.g. after the context was compacted
        self.assertIn(f"builder on {self.tk['id']}", b)
        self.assertIn("may write: src/**", b)
        self.assertIn("Head: head-1", b)
        self.assertIn("the Head of this project", self.sign_in("H", 100)["brief"])
        self.assertLessEqual(len(b), W.BRIEF_LIMIT)

    def test_same_program_new_conversation_keeps_its_ticket(self) -> None:
        self.cast()
        again = self.sign_in("B-after-clear", 101, self.wt_a)   # /clear: same process, new conversation id
        self.assertFalse(again["created"])
        self.assertEqual(again["session"]["tickets"], [self.tk["id"]])
        self.assertAllowed(self.edit("B-after-clear", self.wt_a / "src" / "x.py"))

    def test_restarted_agent_picks_its_ticket_back_up_by_heartbeat(self) -> None:
        self.cast()
        self.proc.spawn(91, 1, "claude")       # a second program claims to be builder-1
        self.proc.spawn(111, 91, "python3")
        self.sign_in("B2", 111, self.wt_a)
        self.engine.heartbeat_ticket(ticket_id=self.tk["id"], agent_id="builder-1", caller_pid=111)
        self.assertDenied(self.edit("B2", self.wt_a / "src" / "x.py"), "NO_TICKET")   # the first one still runs
        self.assertAllowed(self.edit("B", self.wt_a / "src" / "x.py"))
        self.proc.kill(81)                      # the first program exits
        self.proc.kill(101)
        self.engine.heartbeat_ticket(ticket_id=self.tk["id"], agent_id="builder-1", caller_pid=111)
        self.assertAllowed(self.edit("B2", self.wt_a / "src" / "x.py"))
        ended = [s["harness_session_id"] for s in self.engine.list_sessions(active_only=False) if s["ended_at"]]
        self.assertEqual(ended, ["B"])

    def test_session_is_found_by_process_when_the_hook_never_ran(self) -> None:
        res = self.engine.session_start(cwd=str(self.repo), caller_pid=103)   # typed by hand: no hook input
        self.assertIsNone(res["session"]["harness_session_id"])
        out = self.engine.gate_check(hook={"session_id": "later", "cwd": str(self.repo), "tool_name": "Write",
                                           "tool_input": {"file_path": str(self.repo / "a")}}, caller_pid=103)
        self.assertEqual((out["rule"], out["session_id"]), ("MAIN_CHECKOUT", res["session"]["id"]))
        self.assertEqual(self.engine.list_sessions()[0]["harness_session_id"], "later")

    def test_session_list_and_end(self) -> None:
        self.cast()
        rows = {s["harness_session_id"]: s for s in self.engine.list_sessions(project_id="app")}
        self.assertEqual(rows["H"]["roles"], ["head"])
        self.assertEqual(rows["B"]["roles"], ["builder"])
        self.assertEqual(rows["V"]["roles"], ["verifier"])
        self.assertEqual(rows["N"]["roles"], [])
        self.assertTrue(self.engine.session_end(harness_session_id="N")["ended"])
        self.assertNotIn("N", [s["harness_session_id"] for s in self.engine.list_sessions()])
        with self.assertRaises(ValidationError):
            self.engine.session_start(hook={})


class ObserveModeTests(GateBase):
    MODE = "observe"

    def test_observe_records_and_lets_through(self) -> None:
        self.sign_in("N", 103)
        res = self.edit("N", self.repo / "README.md")
        self.assertEqual((res["action"], res["would_deny"], res["rule"]), ("allow", True, "MAIN_CHECKOUT"))
        res = self.edit("N", self.settings)
        self.assertEqual((res["action"], res["would_deny"], res["rule"]), ("allow", True, "PROTECTED"))
        res = self.bash("N", "sudo make install")
        self.assertEqual((res["action"], res["would_deny"], res["rule"]), ("allow", True, "ROOT"))
        kinds = [e["event_type"] for e in self.engine.list_gate_events()]
        self.assertEqual(kinds, ["GATE_WOULD_DENY"] * 3)
        n = self.engine.list_sessions()[0]
        self.assertEqual((n["would_deny_count"], n["denied_count"]), (3, 0))
        # two belong to the project; the protected file belongs to no project
        self.assertEqual(self.engine.gate_status()["projects"][0]["would_deny_24h"], 2)


class OffModeTests(GateBase):
    MODE = "off"

    def test_a_project_starts_with_the_gate_off_and_nothing_is_held(self) -> None:
        self.assertEqual(self.engine.get_project("app")["write_gate"], "off")
        self.assertAllowed(self.edit(None, self.repo / "README.md"))
        self.assertAllowed(self.edit(None, self.settings))
        self.assertAllowed(self.bash(None, "sudo rm -rf / && git commit --no-verify"))
        self.assertEqual(self.engine.list_gate_events(), [])


class LightTierTests(GateBase):
    TIER = "light"

    def test_light_needs_sign_in_and_respects_locks_but_no_ticket(self) -> None:
        self.engine.add_lock(zone="FABLE", pattern="theme/**", project_id="app", owner_tty=True)
        self.assertDenied(self.edit("x", self.repo / "a.py"), "NOT_SIGNED_IN")
        self.sign_in("L", 103)
        self.assertIn("no ticket needed", self.sign_in("L", 103)["brief"])
        self.assertAllowed(self.edit("L", self.repo / "a.py"))
        self.assertAllowed(self.edit("L", self.wt_a / "a.py"))
        self.assertDenied(self.edit("L", self.repo / "theme" / "t.qml"), "LOCK")
        self.assertAllowed(self.bash("L", "git commit -am x && git push"))
        self.assertDenied(self.bash("L", "git commit --no-verify -am x"), "HOOK_BYPASS")
        self.assertDenied(self.bash("L", "sudo id"), "ROOT")


class FreeTierTests(GateBase):
    TIER = "free"

    def test_free_tier_is_never_held(self) -> None:
        self.assertAllowed(self.edit(None, self.repo / "a.py"))
        self.assertAllowed(self.bash(None, "sudo id && git push --no-verify"))


class PolicyTests(GateBase):
    def test_only_the_owner_changes_policy(self) -> None:
        for call in (lambda: self.engine.set_gate_policy(project_id="app", mode="off"),
                     lambda: self.engine.set_gate_policy(project_id="app", tier="free"),
                     lambda: self.engine.set_gate_off(seconds=60, reason="x"),
                     lambda: self.engine.clear_gate_off()):
            with self.assertRaises(OwnerTTYRequiredError):
                call()
        with self.assertRaises(ValidationError):
            self.engine.set_gate_policy(project_id="app", mode="sometimes", owner_tty=True)
        with self.assertRaises(ValidationError):
            self.engine.set_gate_off(seconds=9 * 3600, reason="too long", owner_tty=True)
        with self.assertRaises(ValidationError):
            self.engine.set_gate_off(seconds=60, reason=" ", owner_tty=True)
        with self.assertRaises(ValidationError):
            self.engine.create_project(project_id="b", name="B", repo_path=str(self.free), tier="weird")

    def test_owner_gate_off_opens_everything_then_expires(self) -> None:
        self.assertDenied(self.edit(None, self.settings), "PROTECTED")
        self.engine.set_gate_off(seconds=1800, reason="fixing the board", owner_tty=True)
        self.assertAllowed(self.edit(None, self.settings))
        self.assertAllowed(self.edit(None, self.repo / "README.md"))
        self.assertEqual(json.loads(self.engine.gate_map_path.read_text())["gate_off_reason"], "fixing the board")
        self.clock.advance(minutes=31)
        self.assertDenied(self.edit(None, self.settings), "PROTECTED")
        self.engine.set_gate_off(seconds=1800, reason="again", owner_tty=True)
        self.engine.clear_gate_off(owner_tty=True)
        self.assertDenied(self.edit(None, self.settings), "PROTECTED")
        types = [e["event_type"] for e in self.engine.list_events(limit=200)]
        self.assertEqual((types.count("GATE_OFF"), types.count("GATE_ON")), (2, 1))

    def test_extra_roots_and_a_nested_free_project_cannot_open_a_hole(self) -> None:
        extra = self.base / "worktrees-root"
        extra.mkdir()
        self.assertAllowed(self.edit(None, extra / "x"))
        self.engine.set_gate_policy(project_id="app", extra_roots=[str(extra)], owner_tty=True)
        self.assertDenied(self.edit(None, extra / "x"), "NOT_SIGNED_IN")
        (self.repo / "vendor").mkdir()
        self.engine.create_project(project_id="loophole", name="L", repo_path=str(self.repo / "vendor"), tier="free")
        self.assertDenied(self.edit(None, self.repo / "vendor" / "x.py"), "NOT_SIGNED_IN")

    def test_gate_map_is_cached_beside_the_database(self) -> None:
        data = json.loads(self.engine.gate_map_path.read_text())
        self.assertEqual(oct(self.engine.gate_map_path.stat().st_mode & 0o777), "0o600")
        proj = data["projects"][0]
        self.assertEqual((proj["id"], proj["tier"], proj["mode"]), ("app", "governed", "enforce"))
        self.assertEqual({r["kind"]: r["path"] for r in proj["roots"]},
                         {"repo": str(self.repo), "state": str(self.state)})
        self.engine.set_gate_policy(project_id="app", mode="observe", owner_tty=True)
        self.assertEqual(json.loads(self.engine.gate_map_path.read_text())["projects"][0]["mode"], "observe")


class SchemaUpgradeTests(unittest.TestCase):
    def test_a_version_4_database_gains_the_gate_without_losing_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ctrl" / "board.db"
            eng = ControlPlaneEngine(db)
            eng.create_project(project_id="old", name="Old", repo_path=tmp)
            eng.claim_head(project_id="old", agent_id="head-1", model="gemini-4-neon")
            eng.close()
            conn = sqlite3.connect(db)   # put the file back to how schema v4 left it
            conn.executescript("""
                DROP INDEX idx_sessions_harness_id; DROP INDEX idx_sessions_pid; DROP TABLE sessions;
                ALTER TABLE projects DROP COLUMN tier; ALTER TABLE projects DROP COLUMN write_gate;
                ALTER TABLE projects DROP COLUMN extra_roots_json;
                ALTER TABLE tickets DROP COLUMN session_id; ALTER TABLE leases DROP COLUMN session_id;
                UPDATE schema_meta SET value = '4' WHERE key = 'schema_version';
            """)
            conn.commit()
            conn.close()
            eng = ControlPlaneEngine(db)
            try:
                proj = eng.get_project("old")
                self.assertEqual((proj["name"], proj["tier"], proj["write_gate"], proj["extra_roots"]),
                                 ("Old", "governed", "off", []))
                self.assertEqual(eng.get_active_head("old")["agent_id"], "head-1")
                self.assertEqual(eng.list_sessions(), [])
                # An upgrade always lands on the current schema (5 when this was written, 6 since the Queue Deck).
                self.assertEqual(eng._meta_get("schema_version"), str(SCHEMA_VERSION))
                res = eng.gate_check(hook={"cwd": tmp, "tool_name": "Write", "tool_input": {"file_path": "x"}})
                self.assertEqual(res["action"], "allow")   # upgraded projects start with the gate off
            finally:
                eng.close()


# ── the hook entrypoint ──────────────────────────────────────────────
class HookOfflineTests(GateBase):
    """run_check with no daemon listening: the cached map decides."""

    def cfg(self):
        return resolve_config(home_dir=str(self.ctrl), auto_start_daemon=False)

    def check(self, tool_input: dict, tool: str = "Write", cwd: Path | None = None) -> tuple[int, str]:
        return run_check(json.dumps({"session_id": "x", "cwd": str(cwd or self.repo), "tool_name": tool,
                                     "tool_input": tool_input}), self.cfg())

    def test_board_down_holds_governed_and_leaves_the_rest_open(self) -> None:
        code, msg = self.check({"file_path": str(self.repo / "README.md")})
        self.assertEqual(code, 2)
        self.assertIn("the board is unreachable", msg)
        self.assertIn("nyx-board owner gate-off", msg)
        self.assertEqual(self.check({"file_path": str(self.settings)})[0], 2)
        self.assertEqual(self.check({"command": "sudo id"}, tool="Bash")[0], 2)
        # unregistered folders stay open with the board down
        self.assertEqual(self.check({"file_path": str(self.free / "a.txt")}, cwd=self.free), (0, ""))
        self.assertEqual(self.check({"command": "sudo id && git push"}, tool="Bash", cwd=self.free), (0, ""))
        self.assertEqual(self.check({"command": "git status"}, tool="Bash"), (0, ""))
        self.assertEqual(self.check({"file_path": str(self.repo / "a")}, tool="Read"), (0, ""))
        self.assertEqual(run_check("not json", self.cfg()), (0, ""))

    def test_board_down_while_observing_holds_nothing(self) -> None:
        self.engine.set_gate_policy(project_id="app", mode="observe", owner_tty=True)
        self.assertEqual(self.check({"file_path": str(self.repo / "README.md")}), (0, ""))
        self.assertEqual(self.check({"file_path": str(self.settings)}), (0, ""))
        self.assertIn("would deny", (self.ctrl / "gate-errors.log").read_text())

    def test_owner_gate_off_is_honoured_from_the_cache(self) -> None:
        self.engine.set_gate_off(seconds=3600, reason="board maintenance", owner_tty=True)
        data = json.loads(self.engine.gate_map_path.read_text())
        data["gate_off_until"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
        self.engine.gate_map_path.write_text(json.dumps(data))
        self.assertEqual(self.check({"file_path": str(self.repo / "README.md")}), (0, ""))

    def test_no_cache_and_no_board_holds_nothing(self) -> None:
        self.engine.gate_map_path.rename(self.base / "moved-map.json")
        self.assertEqual(self.check({"file_path": str(self.repo / "README.md")}), (0, ""))

    def test_sign_in_with_the_board_down_says_so(self) -> None:
        code, text = run_session_start(json.dumps({"session_id": "x", "cwd": str(self.repo)}), self.cfg())
        self.assertEqual(code, 0)
        self.assertIn("could not sign this session in", text)
        self.assertIn("project app (governed)", text)
        self.assertIn("Writes inside it will be refused", text)

    def test_file_contents_never_leave_the_hook(self) -> None:
        slim = slim_hook({"session_id": "s", "tool_name": "Write", "cwd": "/x",
                          "tool_input": {"file_path": "/x/a", "content": "SECRET" * 1000, "new_string": "SECRET"}})
        self.assertNotIn("SECRET", json.dumps(slim))
        self.assertEqual(slim["tool_input"], {"file_path": "/x/a"})

    def test_hooks_block_matches_what_claude_code_expects(self) -> None:
        obs = hooks_settings("/opt/nyx-board-gate", enforce=False)["hooks"]
        enf = hooks_settings("/opt/nyx-board-gate", enforce=True)["hooks"]
        self.assertEqual(obs["PreToolUse"][0]["matcher"], "Edit|Write|MultiEdit|NotebookEdit|Bash")
        self.assertNotIn("onFailure", obs["PreToolUse"][0]["hooks"][0])
        self.assertEqual(enf["PreToolUse"][0]["hooks"][0]["onFailure"], "block")
        self.assertEqual(obs["SessionStart"][0]["hooks"][0]["command"], "/opt/nyx-board-gate session-start")


class HookEndToEndTests(unittest.TestCase):
    """The real launcher, the real daemon, the real socket and process tree."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.ctrl = self.base / "ctrl"
        self.repo = self.base / "repo"
        self.wt = self.base / "wt" / "a"
        make_repo(self.repo, {"tk-a": self.wt})
        self.free = self.base / "elsewhere"
        self.free.mkdir()
        eng = ControlPlaneEngine(self.ctrl / "board.db")
        eng.create_project(project_id="app", name="App", repo_path=str(self.repo),
                           state_dir=str(self.base / "state"))
        eng.set_gate_policy(project_id="app", mode="enforce", owner_tty=True)
        eng.close()
        self.env = {**os.environ, "NYX_BOARD_HOME": str(self.ctrl)}
        for k in ("NYX_BOARD_DB", "NYX_BOARD_SOCKET", "NYX_BOARD_PID", "NYX_BOARD_NO_AUTOSTART"):
            self.env.pop(k, None)

    def tearDown(self) -> None:
        subprocess.run([CLI_BIN, "daemon", "stop"], env=self.env, capture_output=True, text=True, timeout=10)
        self.tmp.cleanup()

    def cli(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run([CLI_BIN, *args], env=self.env, input=stdin, capture_output=True, text=True, timeout=20)

    def gate(self, cmd: str, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run([GATE_BIN, cmd], env=self.env, input=json.dumps(payload), capture_output=True,
                              text=True, timeout=20)

    def write(self, path: Path, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.gate("check", {"session_id": "e2e", "cwd": str(cwd or self.repo), "tool_name": "Write",
                                   "tool_input": {"file_path": str(path), "content": "x"}})

    def test_sign_in_check_bind_and_board_down(self) -> None:
        start = self.gate("session-start", {"session_id": "e2e", "cwd": str(self.repo), "source": "startup"})
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertIn("signed in as S-0001", start.stdout)
        self.assertIn("project app (governed, write gate: enforce)", start.stdout)
        self.assertLessEqual(len(start.stdout), W.BRIEF_LIMIT + 1)

        denied = self.write(self.repo / "README.md")
        self.assertEqual(denied.returncode, 2, denied.stderr)
        self.assertTrue(denied.stderr.startswith("Denied:"), denied.stderr)
        self.assertEqual(denied.stdout, "")
        self.assertEqual(self.write(self.free / "a.txt", cwd=self.free).returncode, 0)
        self.assertEqual(self.write(self.ctrl / "board.db").returncode, 2)
        self.assertEqual(self.write(self.wt / "a.txt").returncode, 2)       # no ticket, not the Head

        # Claiming Head from this process tree binds the lease to the session.
        claim = self.cli("claim-head", "--project", "app", "--agent-id", "head-e2e", "--model", "gemini-4-neon")
        self.assertEqual(claim.returncode, 0, claim.stderr)
        sessions = json.loads(self.cli("--json", "session", "list").stdout)
        self.assertEqual([(s["id"], s["roles"], s["head_of"]) for s in sessions], [("S-0001", ["head"], ["app"])])
        self.assertEqual(self.write(self.wt / "a.txt").returncode, 0)       # the Head may write in a worktree
        self.assertEqual(self.write(self.repo / "README.md").returncode, 2)  # but never the main checkout

        status = self.cli("gate", "status")
        self.assertIn("tier=governed | gate=enforce", status.stdout)
        log = self.cli("gate", "log")
        self.assertIn("MAIN_CHECKOUT", log.stdout)
        self.assertIn("DENIED", log.stdout)
        human = self.cli("session", "list")
        self.assertIn("head:app", human.stdout)
        # policy changes are refused without a real Owner terminal
        refused = self.cli("gate", "mode", "app", "off")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Owner TTY", refused.stderr)
        self.assertNotEqual(self.cli("owner", "gate-off", "--reason", "x").returncode, 0)

        # Board down: governed stays shut, everything else stays open.
        self.assertEqual(self.cli("daemon", "stop").returncode, 0)
        down = self.write(self.wt / "a.txt")
        self.assertEqual(down.returncode, 2)
        self.assertIn("unreachable", down.stderr)
        self.assertEqual(self.write(self.free / "a.txt", cwd=self.free).returncode, 0)
        self.assertFalse((self.ctrl / "board.sock").exists())                # a check never starts the daemon

    def test_project_add_registers_and_installs_hooks(self) -> None:
        other = self.base / "other-project"
        make_repo(other, {})
        res = self.cli("--json", "project", "add", str(other), "--tier", "light")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual((data["id"], data["tier"], data["write_gate"]), ("other-project", "light", "off"))
        self.assertTrue((other / ".git" / "hooks" / "pre-commit").exists())
        plain = self.base / "plain"
        plain.mkdir()
        free = json.loads(self.cli("--json", "project", "add", str(plain), "--tier", "free").stdout)
        self.assertEqual((free["tier"], free["hooks"]), ("free", None))


if __name__ == "__main__":
    unittest.main()
