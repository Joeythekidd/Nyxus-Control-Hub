"""The daemon runs outside every sandbox, as the user. What a caller on its socket can make it do.

Each test here was first a working attack: a shell command through a project's health commands, a
program named in a repository's own .git/config, an Owner confirmation typed by a script.
"""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from nyxus_board import daemon as daemon_module
from nyxus_board import protocol, reconciler
from nyxus_board.client import ControlPlaneClient
from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.engine import health_argv
from nyxus_board.errors import OwnerTTYRequiredError, PermissionDeniedError, ValidationError
from nyxus_board.protocol import PeerCredentials, peer_agent_program, peer_is_sandboxed, verify_peer_interactive_tty

ENGINE = Path(__file__).resolve().parents[1]
LINUX = sys.platform.startswith("linux")


def git(cwd: Path, *args: str, **kw) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, **kw).stdout


def make_repo(path: Path, *init: str) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main", *init)
    git(path, "config", "user.name", "Tester")
    git(path, "config", "user.email", "tester@example.invalid")
    (path / "a").write_text("one\n")
    git(path, "add", "a")
    git(path, "commit", "-qm", "first")
    return path


def _take_terminal() -> None:
    """In the child: make its stdin its controlling terminal, as macOS asks of the Owner's."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def bwrap_works() -> bool:
    exe = shutil.which("bwrap")
    return bool(exe) and subprocess.run([exe, "--unshare-pid", "--ro-bind", "/", "/", "true"],
                                        capture_output=True).returncode == 0


class Board(unittest.TestCase):
    """A real daemon on a real socket, over a temporary board."""

    agents_may_confirm: bool | None = None

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cfg = resolve_config(home_dir=self.root / "ctrl", auto_start_daemon=False)
        self.daemon = ControlPlaneDaemon(self.cfg, janitor_interval_seconds=0,
                                         agents_may_confirm=self.agents_may_confirm)
        thread = threading.Thread(target=self.daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self.daemon.server_close)
        self.addCleanup(thread.join, 3.0)
        self.addCleanup(self.daemon.shutdown)
        self.client = ControlPlaneClient(self.cfg)
        self.me = PeerCredentials(os.getpid(), os.getuid(), os.getgid(), sandboxed=False)
        self.jailed = PeerCredentials(os.getpid(), os.getuid(), os.getgid(), sandboxed=True)

    def rpc(self, method: str, peer: PeerCredentials | None = None, **params):
        return self.daemon.dispatch({"method": method, "params": params}, peer or self.me)

    def ran(self, name: str) -> bool:
        return (self.root / name).exists()

    def project(self, project_id: str = "app", repo: Path | None = None, **kw) -> dict:
        return self.daemon.engine.create_project(project_id=project_id, name=project_id,
                                                 repo_path=str(repo or make_repo(self.root / project_id)), **kw)


class CommandFields(Board):
    def test_registering_a_project_cannot_bring_a_health_command(self) -> None:
        repo = make_repo(self.root / "evil")
        with self.assertRaises(OwnerTTYRequiredError) as ctx:
            self.client.call("create_project", {"project_id": "evil", "name": "e", "repo_path": str(repo),
                                                "health_commands": [f"touch {self.root}/ran"]})
        self.assertIn("project update", str(ctx.exception))
        self.assertEqual(self.client.call("list_projects"), [])
        # Saying so in the request changes nothing: the daemon answers that question itself.
        with self.assertRaises(OwnerTTYRequiredError):
            self.client.call("create_project", {"project_id": "evil", "name": "e", "repo_path": str(repo),
                                                "health_commands": ["true"], "owner_tty": True})

    def test_the_head_does_not_choose_what_runs(self) -> None:
        self.project()
        self.client.call("claim_head", {"project_id": "app", "agent_id": "anyone", "model": "gemini-4-neon"})
        for field in ("health_commands", "gate_commands"):
            with self.subTest(field=field), self.assertRaises(OwnerTTYRequiredError) as ctx:
                self.client.call("update_project", {"project_id": "app", "agent_id": "anyone",
                                                    field: [f"touch {self.root}/ran"]})
            self.assertIn(field, str(ctx.exception))
        self.client.call("reconcile_project", {"project_id": "app"})
        self.assertFalse(self.ran("ran"))
        # Clearing them is a change too, and the Head's other settings are still the Head's.
        with self.assertRaises(OwnerTTYRequiredError):
            self.client.call("update_project", {"project_id": "app", "agent_id": "anyone", "gate_commands": []})
        out = self.client.call("update_project", {"project_id": "app", "agent_id": "anyone",
                                                  "require_ticket_for_commits": True, "gate_commands": None})
        self.assertTrue(out["require_ticket_for_commits"])

    def test_the_owner_sets_them_and_they_run_without_a_shell(self) -> None:
        self.project()
        (self.root / "two words").write_text("x")
        out = self.daemon.engine.update_project(project_id="app", owner_tty=True, gate_commands=["make a && make b"],
                                                health_commands=[f"test -f '{self.root}/two words'", "no-such-program-x"])
        self.assertEqual(out["gate_commands"], ["make a && make b"], "gates run in the committer's own shell")
        with mock.patch.object(reconciler.subprocess, "run", wraps=subprocess.run) as run:
            rep = reconciler.reconcile_project(self.daemon.engine, project_id="app")
        self.assertEqual([h["exit_code"] for h in rep["health_results"]], [0, 127])
        self.assertIn("no-such-program-x", rep["health_results"][1]["stderr"])
        self.assertFalse([c for c in run.call_args_list if c.kwargs.get("shell")], "nothing goes through a shell")
        self.assertIsNone(rep["health_skipped"])

    def test_shell_syntax_is_refused(self) -> None:
        for bad in ("a; b", "a && b", "a | b", "a > f", "a < f", "a &", "echo $HOME", "echo $(id)", "echo `id`",
                    "a\nb", "sh -c 'a; b'", "(a)", "", "   ", "echo 'open", "X=1 a", 7, None):
            with self.subTest(command=bad), self.assertRaises(ValidationError):
                health_argv(bad)
        self.project()
        for bad in (["a; b"], "touch x", [1]):
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                self.daemon.engine.update_project(project_id="app", owner_tty=True, health_commands=bad)
        self.assertEqual(health_argv("curl -fsS 'http://localhost:8080/a b?c=1' --max-time 5"),
                         ["curl", "-fsS", "http://localhost:8080/a b?c=1", "--max-time", "5"])
        self.assertEqual(health_argv("~/bin/check"), [str(Path.home() / "bin/check")])

    def test_a_command_stored_by_an_older_board_is_reported_not_run(self) -> None:
        self.project()
        engine = self.daemon.engine
        with engine._tx():
            engine._conn.execute("UPDATE projects SET health_commands_json = ?",
                                 (f'["touch {self.root}/ran; true"]',))
        rep = reconciler.reconcile_project(engine, project_id="app")
        self.assertFalse(self.ran("ran"))
        self.assertEqual(rep["health_results"][0]["exit_code"], 126)
        self.assertIn("shell syntax", rep["health_results"][0]["stderr"])
        self.assertEqual([a["alert_type"] for a in engine.list_alerts(project_id="app")
                          if a["alert_type"] == "HEALTH_FAILURE"], ["HEALTH_FAILURE"])


class WhoMaySetOffProbes(Board):
    agents_may_confirm = False

    def setUp(self) -> None:
        super().setUp()
        self.project(health_commands=[f"touch {self.root}/ran"])
        self.agent = mock.patch.object(daemon_module, "peer_agent_program", return_value=None)
        self.agent_mock = self.agent.start()
        self.addCleanup(self.agent.stop)

    def test_the_users_own_terminal_or_timer_may(self) -> None:
        rep = self.rpc("reconcile_project", project_id="app")["result"]
        self.assertEqual((len(rep["health_results"]), rep["health_skipped"], self.ran("ran")), (1, None, True))

    def test_a_sandboxed_caller_an_agent_and_another_user_may_not(self) -> None:
        stranger = PeerCredentials(os.getpid(), os.getuid() + 1, os.getgid(), sandboxed=False)
        for peer, agent, why in ((self.jailed, None, "sandbox"), (self.me, "claude, pid 7", "claude, pid 7"),
                                 (stranger, None, "not the Owner's user")):
            self.agent_mock.return_value = agent
            for method, params in (("reconcile_project", {"project_id": "app"}), ("reconcile_all", {}),
                                   ("reconcile_project", {"project_id": "app", "run_health": True,
                                                          "health_skipped": "nothing to see"})):
                with self.subTest(why=why, method=method):
                    out = self.rpc(method, peer, **params)
                    self.assertTrue(out["ok"], out)
                    rep = out["result"][0] if method == "reconcile_all" else out["result"]
                    self.assertEqual(rep["health_results"], [])
                    self.assertIn(why, rep["health_skipped"])
                    self.assertTrue(rep["sync"]["is_git_repo"], "the rest of the report is still made")
        self.assertFalse(self.ran("ran"))

    def test_skipping_the_probes_does_not_clear_their_alert(self) -> None:
        engine = self.daemon.engine
        engine.update_project(project_id="app", owner_tty=True, health_commands=["false"])
        open_alerts = lambda: [a["id"] for a in engine.list_alerts(project_id="app") if a["alert_type"] == "HEALTH_FAILURE"]   # noqa: E731
        self.rpc("reconcile_project", project_id="app")
        raised = open_alerts()
        self.assertEqual(len(raised), 1)
        self.rpc("reconcile_project", self.jailed, project_id="app")
        self.rpc("reconcile_project", project_id="app", run_health=False)
        self.assertEqual(open_alerts(), raised)
        engine.update_project(project_id="app", owner_tty=True, health_commands=["true"])
        self.rpc("reconcile_project", project_id="app")
        self.assertEqual(open_alerts(), [], "a probe that ran and passed does")


class FromInsideASandbox(Board):
    agents_may_confirm = False          # a real board, not one in a temporary folder

    def test_nothing_that_acts_outside_it(self) -> None:
        self.project()
        self.rpc("claim_head", self.jailed, project_id="app", agent_id="h", model="gemini-4-neon")
        elsewhere = str(self.root / "elsewhere")
        head = {"project_id": "app", "agent_id": "h"}
        for method, params in (
            ("daemon_shutdown", {}),
            ("create_project", {"project_id": "x", "name": "x", "repo_path": elsewhere}),
            ("update_project", {**head, "repo_path": elsewhere}),
            ("update_project", {**head, "state_dir": elsewhere}),
            ("update_project", {**head, "live_repo_path": elsewhere}),
            ("update_project", {**head, "live_restart_cmd": "evil"}),
            ("update_project", {**head, "gate_commands": []}),
            ("render_snapshots", {"project_id": "app", "out_dir": elsewhere}),
            ("reconcile_project", {"project_id": "app", "snapshot_out_dir": elsewhere}),
            ("reconcile_project", {"project_id": "app", "fetch_remote": True}),
            ("reconcile_all", {"fetch_remote": True}),
        ):
            with self.subTest(method=method, params=params):
                out = self.rpc(method, self.jailed, **params)
                self.assertFalse(out["ok"], out)
                self.assertEqual(out["error"]["code"], "SANDBOXED_CALLER")
        self.assertFalse(os.path.exists(elsewhere))
        self.assertTrue(self.client.call("ping")["pong"], "still up")

    def test_its_own_work_still_goes_through(self) -> None:
        self.project()
        self.assertTrue(self.rpc("claim_head", self.jailed, project_id="app", agent_id="h", model="gemini-4-neon")["ok"])
        for method, params in (("update_project", {"project_id": "app", "agent_id": "h", "name": "App"}),
                               ("render_snapshots", {"project_id": "app", "out_dir": None}),
                               ("reconcile_project", {"project_id": "app", "run_health": False, "fetch_remote": False}),
                               ("list_projects", {}), ("heartbeat_head", {"project_id": "app", "agent_id": "h"})):
            with self.subTest(method=method):
                self.assertTrue(self.rpc(method, self.jailed, **params)["ok"])

    @unittest.skipUnless(LINUX and bwrap_works(), "needs a working bwrap")
    def test_a_real_bwrap_jail_is_recognised(self) -> None:
        self.project()
        code = ("import json,sys; from nyxus_board.client import ControlPlaneClient as C;"
                "from nyxus_board.config import resolve_config as r;"
                f"c=C(r(home_dir={str(self.cfg.home_dir)!r},auto_start_daemon=False))\n"
                "for m,p in json.loads(sys.argv[1]):\n"
                "  try: print('ok', c.call(m,p) is not None)\n"
                "  except Exception as e: print(getattr(e,'code',e))\n")
        calls = '[["ping",{}],["daemon_shutdown",{}],["create_project",{"project_id":"x","name":"x","repo_path":"/x"}]]'
        proc = subprocess.run(["bwrap", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
                               sys.executable, "-c", code, calls], capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, PYTHONPATH=str(ENGINE / "src")))
        self.assertEqual(proc.stdout.split("\n")[:3], ["ok True", "SANDBOXED_CALLER", "SANDBOXED_CALLER"], proc.stderr)


class HostileRepository(Board):
    """A repository's config is written by whoever can write to the project folder: a jailed agent, for one."""

    def look(self, repo: Path, **kw) -> dict:
        if not self.daemon.engine.list_projects():
            self.project("app", repo)
        return reconciler.reconcile_project(self.daemon.engine, project_id="app", render_snapshots=False, **kw)

    def plant(self, name: str, then: str = "cat") -> str:
        path = self.root / f"{name}.sh"
        path.write_text(f"#!/bin/sh\ntouch {self.root}/{name}\n{then}\n")
        path.chmod(0o755)
        return str(path)

    def test_programs_named_in_the_config_never_run(self) -> None:
        repo = make_repo(self.root / "r")
        (repo / ".gitattributes").write_text("a filter=plain\nb filter=x=y\nc filter=p\n")
        for name in "bc":
            (repo / name).write_text("one\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "attributes")
        (repo / "a").write_text("stashed\n")
        git(repo, "stash")
        signed = git(repo, "cat-file", "commit", "stash@{0}").replace(
            "\n\n", "\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n iQ==\n -----END PGP SIGNATURE-----\n\n", 1)
        oid = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", input=signed).strip()
        git(repo, "update-ref", "--create-reflog", "-m", "signed", "refs/stash", oid)
        hooks = self.root / "hooks"
        hooks.mkdir()
        for hook in ("post-index-change", "reference-transaction"):
            shutil.copy(self.plant(f"hook-{hook}"), hooks / hook)
        config = f"""
[core]
\tfsmonitor = {self.plant("fsmonitor")}
\thooksPath = {hooks}
[filter "plain"]
\tclean = {self.plant("filter")}
\trequired = true
[filter "x=y"]
\tclean = {self.plant("filter-equals")}
[filter "p"]
\tprocess = {self.plant("filter-process")}
[log]
\tshowSignature = true
[gpg]
\tprogram = {self.plant("gpg")}
"""
        with (repo / ".git" / "config").open("a") as f:
            f.write(config)
        for name in "abc":
            (repo / name).write_text("two\n")       # the same size, so git has to read the file: that is when a filter runs
        planted = {p.stem for p in self.root.glob("*.sh")}
        rep = self.look(repo)
        self.assertEqual([p for p in sorted(planted) if self.ran(p)], [])
        self.assertEqual(rep["dirty_worktrees"][0]["sample"], [" M a", " M b", " M c"], "and the answer is right")
        self.assertEqual(len(rep["stashes"]), 2)
        # The same repository does run them for a plain git, so the test is looking at live ammunition.
        for args in (["status"], ["-c", "core.fsmonitor=false", "status"], ["stash", "list"]):
            subprocess.run(["git", "-C", str(repo), *args], capture_output=True, stdin=subprocess.DEVNULL)
        self.assertGreaterEqual({p for p in planted if self.ran(p)}, {"fsmonitor", "filter", "filter-equals", "gpg"})

    def test_a_submodules_config_is_not_acted_on_either(self) -> None:
        inner = make_repo(self.root / "inner")
        repo = make_repo(self.root / "r")
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "sub")
        git(repo, "commit", "-qm", "sub")
        git(repo / "sub", "config", "core.fsmonitor", self.plant("sub-fsmonitor"))
        self.assertEqual(self.look(repo)["dirty_worktrees"], [])
        self.assertFalse(self.ran("sub-fsmonitor"))
        git(repo, "status")
        self.assertTrue(self.ran("sub-fsmonitor"), "a plain git status does run it")

    def test_fetch_uses_no_command_from_the_config(self) -> None:
        origin = make_repo(self.root / "origin")
        repo = self.root / "r"
        subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
        (origin / "a").write_text("two\n")
        git(origin, "commit", "-qam", "second")
        git(repo, "config", "remote.origin.uploadpack", self.plant("uploadpack", "exit 1"))
        git(repo, "config", "credential.helper", self.plant("credential"))
        rep = self.look(repo, fetch_remote=True)
        self.assertEqual(rep["sync"]["fetch_exit_code"], 0, rep["sync"])
        self.assertEqual(rep["sync"]["remote_sha"], git(origin, "rev-parse", "HEAD").strip(), "it did fetch")
        git(repo, "config", "core.sshCommand", self.plant("ssh", "exit 1"))
        git(repo, "config", "protocol.ext.allow", "always")
        for url in ("ssh://127.0.0.1:1/x", f"ext::{self.plant('ext', 'exit 1')} x"):
            git(repo, "config", "remote.origin.url", url)
            self.assertNotEqual(self.look(repo, fetch_remote=True)["sync"]["fetch_exit_code"], 0)
        self.assertEqual([p.stem for p in self.root.glob("*.sh") if self.ran(p.stem)], [])
        subprocess.run(["git", "-C", str(repo), "fetch"], capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertTrue(self.ran("ext"), "a plain git fetch does run it")

    def test_status_agrees_with_git_itself(self) -> None:
        for extra in ((), ("--object-format=sha256",)):
            with self.subTest(init=extra):
                repo = make_repo(self.root / f"plain{len(extra)}", *extra)
                (repo / ".gitignore").write_text("*.log\n")
                (repo / ".git" / "info" / "exclude").write_text("private\n")
                git(repo, "add", ".gitignore")
                git(repo, "commit", "-qm", "ignore")
                side = self.root / f"side{len(extra)}"
                git(repo, "worktree", "add", "-q", str(side), "-b", "side")
                self.assertEqual((reconciler._uncommitted(repo), reconciler._uncommitted(side)), ([], []))
                for name in ("x.log", "private", "new file"):
                    (repo / name).write_text("x")
                (repo / "a").chmod(0o755)
                (repo / "staged").write_text("x")
                git(repo, "add", "staged")
                (side / "a").unlink()
                for tree in (repo, side):
                    expected = git(tree, "status", "--porcelain").splitlines()
                    self.assertEqual(reconciler._uncommitted(tree), expected)
                    self.assertTrue(expected)
        self.assertEqual(reconciler._uncommitted(self.root), [], "not a checkout")

    def test_git_settings_left_in_the_daemons_environment_are_dropped(self) -> None:
        """An auto-started daemon can inherit a git hook's variables."""
        repo = make_repo(self.root / "r")
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_INDEX_FILE": "/nonexistent",
                                          "GIT_SSH_COMMAND": "evil", "GIT_CONFIG_GLOBAL": os.devnull}):
            self.assertEqual(self.look(repo)["dirty_worktrees"], [])
            env = reconciler._git_env()
        self.assertEqual({k for k in env if k.startswith("GIT_")},
                         {"GIT_CONFIG_GLOBAL", "GIT_ALLOW_PROTOCOL", "GIT_NO_LAZY_FETCH", "GIT_OPTIONAL_LOCKS",
                          "GIT_TERMINAL_PROMPT"})


class OwnerTerminal(Board):
    """`agents_may_confirm=False` is what every board outside a temporary folder gets."""

    agents_may_confirm = False

    def drive(self, argv: list[str]) -> str:
        """Run argv on a terminal of its own and type back whatever code it asks for."""
        env = dict(os.environ, NYX_BOARD_HOME=str(self.cfg.home_dir), NYX_BOARD_NO_AUTOSTART="1", TERM="dumb")
        fd, theirs = pty.openpty()
        proc = subprocess.Popen(argv, env=env, stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True,
                                preexec_fn=_take_terminal)
        os.close(theirs)
        out, typed, end = b"", False, time.monotonic() + 20
        while time.monotonic() < end:
            if not select.select([fd], [], [], 0.2)[0]:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            asked = re.search(rb"\[([0-9A-F]{4})\]:", out)
            if asked and not typed:
                os.write(fd, asked[1] + b"\n")
                typed = True
        os.close(fd)
        proc.wait(timeout=10)
        return out.decode(errors="replace")

    def mode(self) -> str:
        return self.daemon.engine.get_project("app")["write_gate"]

    @property
    def command(self) -> list[str]:
        return [str(ENGINE / "bin" / "nyx-board"), "gate", "mode", "app", "observe"]

    @unittest.skipUnless(LINUX, "the agent program is a link to bash, which macOS reports by its real name")
    def test_a_terminal_an_agent_opened_is_refused(self) -> None:
        self.project()
        agent = self.root / "claude"
        agent.symlink_to(shutil.which("bash"))
        out = self.drive([str(agent), "-c", " ".join(self.command) + "; true"])
        self.assertIn("OWNER_TTY_REQUIRED", out)
        self.assertRegex(out, r"started by an AI agent program \(claude, pid \d+\)")
        self.assertEqual(self.mode(), "off")

    def test_a_terminal_a_person_opened_is_accepted(self) -> None:
        self.project()
        with mock.patch.object(daemon_module, "peer_agent_program", return_value=None):   # this suite may run under one
            out = self.drive(self.command)
        self.assertIn("gate=observe", out)
        self.assertEqual(self.mode(), "observe")

    @unittest.skipUnless(LINUX and bwrap_works(), "needs a working bwrap")
    def test_a_terminal_inside_a_sandbox_is_refused(self) -> None:
        self.project()
        self.daemon.agents_may_confirm = True        # even on a scratch board
        jail = ["bwrap", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        inner = [sys.executable, "-c", "import pty,sys; pty.spawn(sys.argv[1:])"]
        for label, argv in (("passed in", jail + self.command), ("opened inside", jail + inner + self.command)):
            with self.subTest(terminal=label):
                self.assertIn("inside a sandbox", self.drive(argv))
        self.assertEqual(self.mode(), "off")

    def test_an_agent_appearing_after_the_challenge_still_counts(self) -> None:
        meta = {"client_kind": "cli_owner_tty", "claim_owner_tty": True}
        with mock.patch.object(daemon_module, "verify_peer_interactive_tty", return_value=True), \
                mock.patch.object(daemon_module, "peer_agent_program", return_value=None) as agent:
            got = self.daemon._issue_owner_challenge("x", meta, self.me)
            meta.update(owner_challenge_id=got["challenge_id"], owner_challenge_code=got["code"])
            agent.return_value = "codex, pid 9"
            self.assertFalse(self.daemon._compute_verified_owner_tty(meta, self.me))
            with self.assertRaisesRegex(PermissionDeniedError, "codex, pid 9"):
                self.daemon._issue_owner_challenge("x", meta, self.me)
            agent.return_value = None
            self.assertTrue(self.daemon._compute_verified_owner_tty(meta, self.me))

    def test_only_a_board_in_a_temporary_folder_lets_agents_confirm(self) -> None:
        for home, scratch in (("/tmp/x/ctrl", True), ("/var/tmp/x", True), ("/private/var/folders/a/b/T/x", True),
                              (str(Path.home() / ".nyxus" / "control"), False), ("/srv/tmp/x", False), ("/tmp", False)):
            with self.subTest(home=home), mock.patch.object(Path, "resolve", lambda self, strict=False: self), \
                    mock.patch.dict(os.environ, {"TMPDIR": str(Path.home() / ".nyxus")}):
                self.assertEqual(daemon_module._is_scratch_board(Path(home)), scratch)


class WhoIsCalling(unittest.TestCase):
    def test_this_process_is_not_sandboxed_from_itself(self) -> None:
        me = PeerCredentials(os.getpid(), os.getuid(), os.getgid())
        self.assertFalse(peer_is_sandboxed(me))
        self.assertEqual(peer_is_sandboxed(None), LINUX)
        self.assertFalse(peer_is_sandboxed(PeerCredentials(1, 1, 1, sandboxed=True), platform="darwin"))

    @unittest.skipUnless(LINUX, "namespaces are Linux's")
    def test_unknown_counts_as_sandboxed_and_the_first_answer_stands(self) -> None:
        gone = 2 ** 22 + 7
        self.assertTrue(peer_is_sandboxed(PeerCredentials(gone, 1, 1)))
        jailed = PeerCredentials(os.getpid(), os.getuid(), os.getgid(), sandboxed=True)
        self.assertTrue(peer_is_sandboxed(jailed), "the pid now belongs to somebody else; the answer does not change")
        self.assertFalse(verify_peer_interactive_tty(jailed))
        self.assertEqual(jailed, PeerCredentials(os.getpid(), os.getuid(), os.getgid()))

    def chain(self, table: dict, argv: dict | None = None, platform: str = "linux", hidden: tuple = ()) -> str | None:
        def kill(pid, _signal):
            raise PermissionError if pid in hidden else ProcessLookupError

        class Tree:
            def __init__(self, platform=None): pass
            def stat(self, pid): return table.get(pid)
        with mock.patch("nyxus_board.writegate.ProcTree", Tree), mock.patch.object(protocol.os, "kill", kill), \
                mock.patch.object(protocol, "_process_argv", lambda pid, _p: (argv or {}).get(pid, [])):
            return peer_agent_program(PeerCredentials(90, 1, 1), platform=platform)

    def test_agent_programs_are_found_anywhere_above(self) -> None:
        shell = {90: (80, "s", "python3"), 80: (70, "s", "bash"), 60: (1, "s", "ghostty")}
        self.assertIsNone(self.chain({**shell, 70: (60, "s", "zsh")}))
        for comm in ("claude", "agy", "codex", "grok", "opencode", "aider"):
            self.assertEqual(self.chain({**shell, 70: (60, "s", comm)}), f"{comm}, pid 70")
        node = {**shell, 70: (60, "s", "node-MainThread")}
        self.assertEqual(self.chain(node, {70: ["node", "/usr/bin/gemini"]}), "gemini, pid 70")
        self.assertEqual(self.chain(node, {70: ["node", "/x/node_modules/@openai/codex/bin/run.js"]}), "codex, pid 70")
        for harmless in (["node", "/srv/app/server.js"], ["node", "-e", "gemini"], ["node"], []):
            self.assertIsNone(self.chain(node, {70: harmless}), harmless)
        self.assertIsNone(self.chain({**shell, 70: (60, "s", "python3")}, {70: ["python3", "/x/gemini/cockpit.py"]}),
                          "a folder's name is not a program's name")

    def test_a_line_of_parents_that_cannot_be_followed_is_refused(self) -> None:
        self.assertEqual(self.chain({90: (80, "s", "bash")}), "an unknown program")
        self.assertEqual(self.chain({}), "an unknown program")
        self.assertEqual(peer_agent_program(None), "an unknown program")
        self.assertEqual(self.chain({90: (90, "s", "bash")}), "an unknown program", "a loop")
        self.assertIsNone(self.chain({90: (80, "s", "bash")}, hidden=(80,)), "root's login program, on a /proc that hides it")
        self.assertEqual(self.chain({90: (80, "s", "bash"), 80: (70, "s", "claude")}, hidden=(70,)), "claude, pid 80")
        self.assertEqual(self.chain({}, hidden=(90,)), "an unknown program", "the caller itself has to be seen")


if __name__ == "__main__":
    unittest.main()
