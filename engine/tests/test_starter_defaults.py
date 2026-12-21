"""Starter path locks, the user's locked-paths.list, and the hostname machine default.

These are the defaults a fresh install gets: generic (no person, machine or
private project named anywhere), overridable from the user's own config file,
and applied atomically with the project that asked for them.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nyxus_board.config import default_machine_name
from nyxus_board.default_locks import (
    GENERIC_DEFAULT_LOCKS,
    default_project_locks,
    locked_paths_file,
    parse_lock_line,
)
from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import ValidationError

ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = str(ROOT / "bin" / "nyx-board")

_ENV_KEYS = (
    "XDG_CONFIG_HOME",
    "NYXUS_BOARD_LOCKED_PATHS",
    "NYXUS_BOARD_LOCKED_PATHS_FILE",
    "NYXUS_BOARD_NO_BUILTIN_LOCKS",
    "NYXUS_MACHINE",
)


class _IsolatedEnv(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.xdg = self.base / "xdg"
        self.xdg.mkdir()
        patched = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
        patched["XDG_CONFIG_HOME"] = str(self.xdg)
        self._env = mock.patch.dict(os.environ, patched, clear=True)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self.tmp.cleanup()

    def write_user_list(self, text: str) -> Path:
        path = locked_paths_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class StarterLockListTests(_IsolatedEnv):
    def test_builtin_set_is_generic_and_conservative(self) -> None:
        patterns = {lk.pattern for lk in GENERIC_DEFAULT_LOCKS}
        for must in ("secrets/**", "security/**", "infra/**", "protected/**", "**/.env"):
            self.assertIn(must, patterns)
        for lk in GENERIC_DEFAULT_LOCKS:
            self.assertRegex(lk.zone, r"^[A-Z0-9][A-Z0-9_-]*$")
            self.assertNotIn("~", lk.pattern, "starter locks are repo-relative, never home paths")
            self.assertFalse(lk.pattern.startswith("/"), lk.pattern)
        self.assertEqual([lk.as_params() for lk in default_project_locks()],
                         [lk.as_params() for lk in GENERIC_DEFAULT_LOCKS])

    def test_default_config_path_follows_xdg(self) -> None:
        self.assertEqual(locked_paths_file(), self.xdg / "nyxus-board" / "locked-paths.list")
        custom = self.base / "elsewhere.list"
        os.environ["NYXUS_BOARD_LOCKED_PATHS_FILE"] = str(custom)
        self.assertEqual(locked_paths_file(), custom)

    def test_line_format(self) -> None:
        self.assertIsNone(parse_lock_line(""))
        self.assertIsNone(parse_lock_line("   # just a comment"))
        bare = parse_lock_line("vault/**")
        self.assertEqual((bare.zone, bare.pattern, bare.requires_flagship), ("PROTECTED", "vault/**", False))
        zoned = parse_lock_line("PERSONAL  notes/private/**  # my diary")
        self.assertEqual((zoned.zone, zoned.pattern, zoned.description), ("PERSONAL", "notes/private/**", "my diary"))
        system = parse_lock_line("SYSTEM boot/**")
        self.assertTrue(system.requires_flagship)
        self.assertTrue(system.as_params()["requires_flagship"])
        lower = parse_lock_line("lowercase pattern")
        self.assertEqual((lower.zone, lower.pattern), ("PROTECTED", "lowercase pattern"))

    def test_user_file_and_env_come_first_and_dedupe(self) -> None:
        self.write_user_list("# mine\nPERSONAL vault/**\nsecrets/**  # already built in\n\n")
        os.environ["NYXUS_BOARD_LOCKED_PATHS"] = "CLIENT clients/**;vault/**"
        locks = default_project_locks()
        self.assertEqual([lk.pattern for lk in locks[:3]], ["clients/**", "vault/**", "secrets/**"])
        self.assertEqual(locks[0].zone, "CLIENT")
        # The env entry for vault/** comes first and has no zone, so it beats the file's PERSONAL one.
        self.assertEqual(locks[1].zone, "PROTECTED")
        # The user's bare secrets/** line shadows the built-in SECRETS entry for the same pattern.
        self.assertEqual(locks[2].zone, "PROTECTED")
        self.assertEqual(len([lk for lk in locks if lk.pattern == "secrets/**"]), 1)
        self.assertEqual(len(locks), 2 + len(GENERIC_DEFAULT_LOCKS))

    def test_builtin_set_can_be_switched_off(self) -> None:
        os.environ["NYXUS_BOARD_NO_BUILTIN_LOCKS"] = "1"
        self.assertEqual(default_project_locks(), [])
        self.write_user_list("PERSONAL vault/**\n")
        self.assertEqual([lk.pattern for lk in default_project_locks()], ["vault/**"])


class MachineNameTests(_IsolatedEnv):
    def test_env_then_hostname_never_hardcoded(self) -> None:
        os.environ["NYXUS_MACHINE"] = "bench-7"
        self.assertEqual(default_machine_name(), "bench-7")
        del os.environ["NYXUS_MACHINE"]
        with mock.patch.object(socket, "gethostname", return_value="devbox.example.lan"):
            self.assertEqual(default_machine_name(), "devbox")
        with mock.patch.object(socket, "gethostname", return_value=""):
            self.assertEqual(default_machine_name(), "localhost")
        self.assertEqual(default_machine_name(), socket.gethostname().split(".", 1)[0] or "localhost")


class EngineStarterLockTests(_IsolatedEnv):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.engine = ControlPlaneEngine(self.base / "board.db")

    def tearDown(self) -> None:
        self.engine.close()
        super().tearDown()

    def test_create_project_applies_starter_locks_atomically(self) -> None:
        params = [lk.as_params() for lk in default_project_locks()]
        proj = self.engine.create_project(project_id="demo", name="Demo", repo_path=str(self.repo),
                                          default_locks=params)
        self.assertEqual(len(proj["starter_locks"]), len(GENERIC_DEFAULT_LOCKS))
        locks = self.engine.list_locks(project_id="demo")
        self.assertEqual({lk["pattern"] for lk in locks}, {lk.pattern for lk in GENERIC_DEFAULT_LOCKS})
        infra = next(lk for lk in locks if lk["pattern"] == "infra/**")
        self.assertTrue(infra["requires_flagship"])

        blocked = self.engine.check_locks(project_id="demo", paths=["secrets/api.txt", "app/.env", "infra/main.tf"])
        self.assertFalse(blocked["allowed"])
        self.assertEqual({v["zone"] for v in blocked["violations"]}, {"SECRETS", "INFRA"})
        ok = self.engine.check_locks(project_id="demo", paths=["src/app.py", "README.md"])
        self.assertTrue(ok["allowed"], ok)

    def test_bad_starter_lock_rolls_back_the_whole_project(self) -> None:
        with self.assertRaises(ValidationError):
            self.engine.create_project(project_id="bad", name="Bad", repo_path=str(self.repo),
                                       default_locks=[{"zone": "not valid!", "pattern": "x/**"}])
        self.assertEqual([p["id"] for p in self.engine.list_projects()], [])

    def test_no_starter_locks_unless_asked(self) -> None:
        self.engine.create_project(project_id="plain", name="Plain", repo_path=str(self.repo))
        self.assertEqual(self.engine.list_locks(project_id="plain"), [])


class CLIStarterLockTests(_IsolatedEnv):
    def setUp(self) -> None:
        super().setUp()
        self.env = dict(os.environ)
        self.env["NYX_BOARD_HOME"] = str(self.base / "ctrl")
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def tearDown(self) -> None:
        subprocess.run([CLI_BIN, "daemon", "stop"], env=self.env, capture_output=True, text=True, timeout=10)
        super().tearDown()

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([CLI_BIN, *args], env=self.env, capture_output=True, text=True, timeout=20)

    def test_locks_defaults_lists_builtin_and_user_entries(self) -> None:
        r = self.cli("--json", "locks", "defaults")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertFalse(data["config_file_exists"])
        self.assertTrue(data["config_file"].endswith(os.path.join("nyxus-board", "locked-paths.list")))
        self.assertIn("secrets/**", [lk["pattern"] for lk in data["locks"]])
        text = self.cli("locks", "defaults")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("[LOCK: SECRETS] secrets/**", text.stdout)

    def test_project_add_registers_with_starter_locks_and_hostname(self) -> None:
        repo = self.base / "my-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, text=True)
        self.env["NYXUS_MACHINE"] = "ci-runner-1"
        self.env["NYXUS_BOARD_LOCKED_PATHS"] = "PERSONAL notes/**"
        r = self.cli("--json", "project", "add", str(repo), "--no-hooks")
        self.assertEqual(r.returncode, 0, r.stderr)
        proj = json.loads(r.stdout)
        self.assertEqual((proj["id"], proj["target_machine"]), ("my-repo", "ci-runner-1"))
        locks = json.loads(self.cli("--json", "locks", "list", "--project", "my-repo").stdout)
        patterns = [lk["pattern"] for lk in locks]
        self.assertIn("notes/**", patterns)
        self.assertIn("secrets/**", patterns)

        other = self.base / "bare-folder"
        other.mkdir()
        r2 = self.cli("--json", "project", "add", str(other), "--tier", "free", "--no-default-locks")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(self.cli("--json", "locks", "list", "--project", "bare-folder").stdout), [])

    def test_project_create_keeps_starter_locks_opt_in(self) -> None:
        repo = self.base / "r"
        repo.mkdir()
        r = self.cli("--json", "project", "create", "plain", "--name", "Plain", "--repo", str(repo))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.cli("--json", "locks", "list", "--project", "plain").stdout), [])
        r = self.cli("--json", "project", "create", "guarded", "--name", "Guarded", "--repo", str(repo),
                     "--default-locks", "--machine", "lab-2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["target_machine"], "lab-2")
        self.assertTrue(json.loads(self.cli("--json", "locks", "list", "--project", "guarded").stdout))


if __name__ == "__main__":
    unittest.main(verbosity=2)
