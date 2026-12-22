#!/usr/bin/env python3
"""The 60-second drop-in install, end to end, in a throwaway prefix.

    python3 -m unittest tests/test_dropin_install.py [-v]
    pytest tests/test_dropin_install.py

What it proves, on a real copy of this checkout:

  1. ``./install.sh --prefix <tmp>`` installs with zero sudo and zero network:
     ``sudo``/``pkexec``/``doas`` are stubs that record any call, proxies point
     at a closed port, pip may not use an index, and where the kernel allows
     unprivileged namespaces the installer and the onboarding run inside a
     network namespace that has no network at all;
  2. ``nyx-board --help``, ``nyx-hub-init --help`` and ``nyxus-board-32
     --help`` (and the other installed commands) exit 0;
  3. in a fresh git repo, with the board home set through
     ``NYXUS_BOARD_HOME=<tmp>/board-home``, ``nyx-hub-init`` registers the repo
     (starter locks, hostname-style machine name, no git hooks unless asked),
     ``nyx-board boot`` reports it, a second run is a no-op, and ``--dry-run``
     registers nothing;
  4. ``./install.sh --check`` passes, a second install is idempotent, foreign
     commands are never overwritten (``--force`` moves them aside, it never
     deletes), ``--link`` mode works, and ``./install.sh --uninstall`` removes
     exactly what it created while the board data stays.

Nothing here touches the real board (~/.nyxus), ~/.config or ~/.claude: HOME
and XDG_CONFIG_HOME point into the temporary folder for every command.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"
COMMANDS = (
    "nyx-board", "nyx-board-mcp", "nyx-board-wait", "nyx-board-daemon", "nyx-board-gate", "nyx-board-ui",
    "nyx-board-ui-toggle", "nyxus-board-32", "nyxus-statusline", "nyxus-pocket", "nyx-hub-init",
)
PRIVILEGE_TOOLS = ("sudo", "pkexec", "doas", "su")
LIVE_BOARD = os.path.realpath(os.path.expanduser("~/.nyxus/control"))


def _netns_prefix() -> list[str]:
    """`unshare` into a user + network namespace if this kernel allows it (no root needed)."""
    tool = shutil.which("unshare")
    if not tool:
        return []
    probe = subprocess.run([tool, "--user", "--map-current-user", "--net", "true"],
                           capture_output=True, text=True, timeout=10)
    return [tool, "--user", "--map-current-user", "--net"] if probe.returncode == 0 else []


NETNS = _netns_prefix()


class Sandbox:
    """A temporary HOME, prefix, board home, privilege-tool stubs and a clean environment."""

    def __init__(self, label: str) -> None:
        # The real path: on macOS /tmp is a link to /private/tmp, and the installer's links are compared with it below.
        self.tmp = Path(tempfile.mkdtemp(prefix=f"nyxhub-{label}-")).resolve()
        self.home = self.tmp / "home"
        self.prefix = self.tmp / "prefix"
        self.bin = self.prefix / "bin"
        self.share = self.prefix / "share" / "nyxus-control-hub"
        self.board_home = self.tmp / "board-home"
        self.stubs = self.tmp / "stubs"
        self.priv_log = self.tmp / "privilege-calls.log"
        for d in (self.home, self.stubs, self.tmp / "xdg-config", self.tmp / "run"):
            d.mkdir(parents=True)
        for tool in PRIVILEGE_TOOLS:
            stub = self.stubs / tool
            stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{self.priv_log}"\nexit 1\n', encoding="utf-8")
            stub.chmod(0o755)
        assert not str(self.board_home).startswith(LIVE_BOARD), "never the live board"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("NYX_BOARD_", "NYXUS_BOARD", "NYX_HUB_", "PIP_", "VIRTUAL_ENV"))
               and k.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}}
        env.update({
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "XDG_RUNTIME_DIR": str(self.tmp / "run"),
            "NYXUS_BOARD_HOME": str(self.board_home),
            "NYXUS_MACHINE": "dropin-test-box",
            "PATH": os.pathsep.join([str(self.stubs), str(self.bin), env.get("PATH", "/usr/bin:/bin")]),
            "PYTHONDONTWRITEBYTECODE": "1",
            # Any attempt to reach the network fails fast instead of silently working.
            "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
            "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
            "PIP_NO_INDEX": "1", "PIP_CONFIG_FILE": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Drop-in Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Drop-in Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        })
        self.env = env

    def run(self, *cmd: str | Path, cwd: Path | None = None, isolated: bool = True,
            timeout: float = 120) -> subprocess.CompletedProcess[str]:
        argv = [*(NETNS if isolated else []), *map(str, cmd)]
        return subprocess.run(argv, cwd=str(cwd or self.tmp), env=self.env, capture_output=True,
                              text=True, timeout=timeout)

    def install(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.run(INSTALL, "--prefix", self.prefix, *extra)

    def git_repo(self, name: str) -> Path:
        repo = self.tmp / "work" / name
        repo.mkdir(parents=True)
        for args in (("init", "-q", "-b", "main"), ("commit", "-q", "--allow-empty", "-m", "init")):
            r = subprocess.run(["git", *args], cwd=repo, env=self.env, capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
        return repo

    def privilege_calls(self) -> str:
        return self.priv_log.read_text(encoding="utf-8") if self.priv_log.exists() else ""

    def close(self) -> None:
        nb = self.bin / "nyx-board"
        if not nb.exists():
            nb = ROOT / "engine" / "bin" / "nyx-board"
        subprocess.run([str(nb), "daemon", "stop"], env=self.env, capture_output=True, text=True, timeout=15)
        shutil.rmtree(self.tmp, ignore_errors=True)


def _ok(tc: unittest.TestCase, proc: subprocess.CompletedProcess[str], what: str) -> None:
    tc.assertEqual(proc.returncode, 0, f"{what} exited {proc.returncode}\n--- stdout\n{proc.stdout}\n--- stderr\n{proc.stderr}")


class DropInInstallFlow(unittest.TestCase):
    """The whole story in order: install, run, onboard, check, reinstall, uninstall."""

    def setUp(self) -> None:
        self.sb = Sandbox("flow")

    def tearDown(self) -> None:
        self.sb.close()

    def test_install_onboard_boot_uninstall(self) -> None:
        sb = self.sb
        # Static: nothing in install.sh runs a privilege or download tool (in command position).
        called = re.compile(r"(?:^|[;&|(]|\$\()\s*(sudo|pkexec|doas|su|curl|wget)\s")
        for lineno, line in enumerate(INSTALL.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            self.assertIsNone(called.search(line), f"install.sh:{lineno} runs a forbidden tool: {line.strip()}")

        # 1. install: zero sudo, zero network, into a throwaway prefix.
        r = sb.install()
        _ok(self, r, "install.sh")
        self.assertIn("Smoke test passed", r.stdout)
        self.assertNotIn("pip", r.stdout + r.stderr)
        self.assertEqual(sb.privilege_calls(), "", "the installer tried to gain privileges")
        for name in COMMANDS:
            link = sb.bin / name
            self.assertTrue(link.is_symlink(), f"{name} is not installed as a link")
            self.assertTrue(os.path.realpath(link).startswith(str(sb.share) + os.sep), f"{name} points outside the install")
            self.assertTrue(os.access(link, os.X_OK), f"{name} is not executable")
        self.assertTrue((sb.share / ".nyxus-control-hub-install").is_file())
        manifest = (sb.share / "installed-commands.txt").read_text(encoding="utf-8").split()
        self.assertEqual(sorted(manifest), sorted(str(sb.bin / n) for n in COMMANDS))
        self.assertFalse((sb.share / "engine" / "tests").exists(), "engine tests are not shipped into the prefix")
        self.assertEqual(list(sb.share.rglob("__pycache__")), [], "no bytecode caches are copied")
        self.assertFalse(sb.board_home.exists(), "installing must not create or touch any board")

        # 2. every installed command starts.
        for cmd in (("nyx-board", "--help"), ("nyx-hub-init", "--help"), ("nyxus-board-32", "--help"),
                    ("nyx-board-wait", "--help"), ("nyx-board-daemon", "--help")):
            _ok(self, sb.run(sb.bin / cmd[0], *cmd[1:]), " ".join(cmd))
        self.assertIn("nyxus-board-32 --here", sb.run(sb.bin / "nyxus-board-32", "--help").stdout)
        pocket = (sb.share / "libexec" / "nyxus-pocket").read_text(encoding="utf-8")
        self.assertIn("--pocket", pocket)
        self.assertIn(str(sb.share / "bin" / "nyxus-board-32"), pocket)

        # 3. onboarding in a fresh git repo, board home via NYXUS_BOARD_HOME.
        repo = sb.git_repo("demo-app")
        dry = sb.run(sb.bin / "nyx-hub-init", "--dry-run", "--json", cwd=repo)
        _ok(self, dry, "nyx-hub-init --dry-run")
        dry_out = json.loads(dry.stdout)
        self.assertEqual(dry_out["status"], "would-register")
        self.assertIn("project add", dry_out["would_run"])
        self.assertFalse(sb.board_home.exists(), "--dry-run must not create a board")

        init = sb.run(sb.bin / "nyx-hub-init", "--json", cwd=repo)
        _ok(self, init, "nyx-hub-init")
        out = json.loads(init.stdout)
        self.assertEqual(out["status"], "registered")
        self.assertEqual(out["project"]["id"], "demo-app")
        self.assertEqual(out["project"]["repo_path"], str(repo.resolve()))
        self.assertEqual(out["project"]["target_machine"], "dropin-test-box")
        patterns = {lk["pattern"] for lk in out["starter_locks"]}
        self.assertTrue({"secrets/**", "security/**", "infra/**", "protected/**"} <= patterns, patterns)
        self.assertEqual(out["git_hooks"], "skipped")
        self.assertFalse((repo / ".git" / "nyxus-board.json").exists(), "no git hooks unless --git-hooks")
        self.assertTrue((sb.board_home / "board.db").is_file(), "NYXUS_BOARD_HOME was not honoured")
        snippet = out["gate_hooks"][0]
        self.assertEqual(snippet["harness"], "claude-code")
        self.assertIn(str(sb.share / "engine" / "bin" / "nyx-board-gate"), json.dumps(snippet["config"]))
        self.assertEqual(out["mcp"]["mcpServers"]["nyxus-board"]["command"],
                         str(sb.share / "engine" / "bin" / "nyx-board-mcp"))
        launch = [x["command"] for x in out["launch"]]
        # Run inside the repo: the Cockpit and Pocket find the project by themselves (PRP-0130).
        self.assertEqual(launch, ["nyxus-board-32 --here", "nyxus-pocket", "nyx-board boot --project demo-app"])

        text_report = sb.run(sb.bin / "nyx-hub-init", cwd=repo)
        _ok(self, text_report, "nyx-hub-init (text, second run)")
        self.assertIn("already registered", text_report.stdout)
        self.assertRegex(text_report.stdout, r"(?m)^   nyxus-board-32 --here$")
        again = json.loads(sb.run(sb.bin / "nyx-hub-init", "--json", cwd=repo).stdout)
        self.assertEqual(again["status"], "already-registered")
        # From another folder, the printed commands name the project.
        away = json.loads(sb.run(sb.bin / "nyx-hub-init", "--json", "--repo", repo, cwd=sb.tmp).stdout)
        self.assertEqual([x["command"] for x in away["launch"]][:2],
                         ["nyxus-board-32 --here --project demo-app", "nyxus-pocket --project demo-app"])

        # What `nyxus-board-32 --here` will open, with no --project: this repo from inside it
        # (also from a subfolder), and the only registered project from anywhere else.
        (repo / "src").mkdir()
        for cwd, how in ((repo, "cwd"), (repo / "src", "cwd"), (sb.tmp, "recent")):
            which = sb.run(sb.bin / "nyxus-board-32", "--which-project", cwd=cwd)
            _ok(self, which, f"nyxus-board-32 --which-project in {cwd}")
            self.assertEqual(json.loads(which.stdout)["project"], "demo-app")
            self.assertEqual(json.loads(which.stdout)["how"], how)

        boot = sb.run(sb.bin / "nyx-board", "boot", "--project", "demo-app")
        _ok(self, boot, "nyx-board boot")
        self.assertIn("demo-app", boot.stdout)
        self.assertIn("Machine: dropin-test-box", boot.stdout)
        self.assertIn("[SECRETS] secrets/**", boot.stdout)
        projects = json.loads(sb.run(sb.bin / "nyx-board", "--json", "project", "list").stdout)
        self.assertEqual([p["id"] for p in projects], ["demo-app"])

        clash = sb.run(sb.bin / "nyx-hub-init", "--project", "other-name", cwd=repo)
        self.assertNotEqual(clash.returncode, 0)
        self.assertIn("already registered as project 'demo-app'", clash.stderr)
        plain = sb.tmp / "work" / "not-a-repo"
        plain.mkdir()
        refused = sb.run(sb.bin / "nyx-hub-init", "--repo", plain)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not inside a git repo", refused.stderr)

        # 4. check, idempotent reinstall, uninstall.
        check = sb.install("--check")
        _ok(self, check, "install.sh --check")
        self.assertIn("ok       nyx-board ->", check.stdout)
        self.assertIn("nyx-hub-init", check.stdout)
        _ok(self, sb.install(), "second install.sh run")
        self.assertEqual(sorted(p.name for p in sb.bin.iterdir()), sorted(COMMANDS))

        _ok(self, sb.run(sb.bin / "nyx-board", "daemon", "stop"), "nyx-board daemon stop")
        un = sb.install("--uninstall")
        _ok(self, un, "install.sh --uninstall")
        self.assertEqual(list(sb.bin.iterdir()), [], "uninstall left commands behind")
        self.assertFalse(sb.share.exists(), "uninstall left the install folder")
        self.assertTrue((sb.board_home / "board.db").is_file(), "uninstall must keep the board data")
        self.assertTrue(repo.is_dir(), "uninstall must not touch registered repos")
        again_un = sb.install("--uninstall")
        _ok(self, again_un, "second --uninstall")
        self.assertIn("Nothing to uninstall", again_un.stdout)
        self.assertEqual(sb.privilege_calls(), "")


class DropInInstallSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.sb = Sandbox("safety")

    def tearDown(self) -> None:
        self.sb.close()

    def test_foreign_commands_are_never_overwritten(self) -> None:
        sb = self.sb
        sb.bin.mkdir(parents=True)
        foreign = sb.bin / "nyx-board"
        foreign.write_text("#!/bin/sh\necho someone else's nyx-board\n", encoding="utf-8")
        foreign.chmod(0o755)

        r = sb.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("belong to something else", r.stdout)
        self.assertIn("nothing was changed", r.stderr)
        self.assertEqual(sorted(p.name for p in sb.bin.iterdir()), ["nyx-board"])
        self.assertFalse(sb.share.exists())

        forced = sb.install("--force")
        _ok(self, forced, "install.sh --force")
        backups = [p for p in sb.bin.iterdir() if p.name.startswith("nyx-board.bak-")]
        self.assertEqual(len(backups), 1, "the foreign command must be moved aside, not deleted")
        self.assertIn("someone else's nyx-board", backups[0].read_text(encoding="utf-8"))
        self.assertTrue(os.path.realpath(sb.bin / "nyx-board").startswith(str(sb.share)))

        _ok(self, sb.install("--uninstall"), "install.sh --uninstall")
        self.assertEqual([p.name for p in sb.bin.iterdir()], [backups[0].name], "uninstall keeps what it moved aside")

    def test_dry_run_changes_nothing(self) -> None:
        sb = self.sb
        r = sb.install("--dry-run")
        _ok(self, r, "install.sh --dry-run")
        self.assertIn("Dry run: nothing was changed.", r.stdout)
        self.assertFalse(sb.prefix.exists())

    def test_check_reports_a_missing_install(self) -> None:
        r = self.sb.install("--check")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not found", r.stdout)
        self.assertIn("missing  nyx-board", r.stdout)

    def test_link_mode_points_at_the_checkout(self) -> None:
        sb = self.sb
        _ok(self, sb.install("--link"), "install.sh --link")
        for name in COMMANDS:
            target = os.path.realpath(sb.bin / name)
            if name == "nyxus-pocket":
                self.assertTrue(target.startswith(str(sb.share)), target)
            else:
                self.assertTrue(target.startswith(str(ROOT) + os.sep), f"{name} -> {target}")
        self.assertFalse((sb.share / "engine").exists(), "--link copies nothing")
        _ok(self, sb.run(sb.bin / "nyx-hub-init", "--help"), "nyx-hub-init --help (linked)")
        _ok(self, sb.install("--uninstall"), "install.sh --uninstall (linked)")
        self.assertEqual(list(sb.bin.iterdir()), [])
        self.assertTrue((ROOT / "engine" / "bin" / "nyx-board").is_file(), "uninstall must never touch the checkout")

    def test_rejects_unknown_options_and_old_python(self) -> None:
        sb = self.sb
        bad = sb.install("--frobnicate")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("unknown option", bad.stderr)
        fake_py = sb.stubs / "python-too-old"
        fake_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        fake_py.chmod(0o755)
        old = sb.install("--python", str(fake_py))
        self.assertNotEqual(old.returncode, 0)
        self.assertIn("need Python 3.11", old.stderr)
        self.assertFalse(sb.prefix.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
