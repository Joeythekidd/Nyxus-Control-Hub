#!/usr/bin/env python3
"""Tests for share/nyxus-pocket.service and scripts/install-pocket-service.sh.

    python3 -m unittest tests/test_pocket_service.py [-v]

All installer runs use an isolated temporary HOME and --no-systemctl so the
real user's ~/.config/systemd/user/ and live systemd session are never touched.
"""

from __future__ import annotations

import configparser
import getpass
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNIT = os.path.join(ROOT, "share", "nyxus-pocket.service")
SCRIPT = os.path.join(ROOT, "scripts", "install-pocket-service.sh")


def _external_refuse_words() -> list[str]:
    path = os.environ.get("NYXUS_REFUSE_LIST") or os.path.expanduser("~/.config/nyxus/bake-refuse.list")
    if not path or not os.path.isfile(path):
        return []
    out: list[str] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if s and not s.startswith("#"):
                    out.append(s.lower())
    except OSError:
        return []
    return out


def isolated_env(home: str, xdg_config_home: str | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home,
        "USER": os.environ.get("USER", "testuser"),
        "LC_ALL": "C",
    }
    if xdg_config_home is not None:
        env["XDG_CONFIG_HOME"] = xdg_config_home
    return env


def run_installer(*args: str, home: str, xdg_config_home: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [SCRIPT, *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=isolated_env(home, xdg_config_home=xdg_config_home),
    )


def tree_snapshot(path: str) -> list[tuple[str, int, int, int]]:
    out = []
    for base, dirs, files in os.walk(path):
        for name in sorted(dirs + files):
            full = os.path.join(base, name)
            st = os.lstat(full)
            out.append((os.path.relpath(full, path), st.st_mode, st.st_mtime_ns, st.st_size))
    return sorted(out)


class PocketUnitTest(unittest.TestCase):
    def test_unit_exists_parses_and_meets_security_rules(self) -> None:
        self.assertTrue(os.path.isfile(UNIT), f"missing unit file: {UNIT}")
        with open(UNIT, encoding="utf-8") as f:
            raw = f.read()

        lower = raw.lower()
        self.assertNotIn(getpass.getuser().lower(), lower, "unit must not hardcode current username")
        self.assertNotIn("/home/", lower, "unit must use %h instead of hardcoded /home/")
        self.assertNotIn("tailscale funnel", lower, "unit must never reference tailscale funnel")
        for word in _external_refuse_words():
            self.assertNotIn(word, lower, "unit matched an external refuse-list entry")

        self.assertIn("%h/.local/bin/nyxus-board-32 --pocket", raw)
        self.assertIn("ConditionPathExists=%h/.config/nyxus-board-32/pocket.json", raw)
        self.assertIn("127.0.0.1:8377", raw)
        self.assertIn("WantedBy=default.target", raw)

        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str  # preserve systemd key casing
        cp.read_string(raw)

        for section in ("Unit", "Service", "Install"):
            self.assertTrue(cp.has_section(section), f"missing [{section}] section")

        self.assertEqual(
            cp.get("Unit", "ConditionPathExists"),
            "%h/.config/nyxus-board-32/pocket.json",
        )
        exec_start = cp.get("Service", "ExecStart")
        self.assertIn("%h/.local/bin/nyxus-board-32 --pocket", exec_start)
        self.assertIn("127.0.0.1:8377", exec_start)
        self.assertEqual(cp.get("Service", "Restart"), "on-failure")
        self.assertEqual(cp.get("Service", "RestartSec"), "3")
        self.assertEqual(cp.get("Install", "WantedBy"), "default.target")


class PocketInstallerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="nyxus-pocket-svc-test-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home, mode=0o700)
        self.dest_dir = os.path.join(self.home, ".config", "systemd", "user")
        self.dest_unit = os.path.join(self.dest_dir, "nyxus-pocket.service")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_script_syntax_permissions_and_hygiene(self) -> None:
        self.assertTrue(os.path.isfile(SCRIPT))
        self.assertTrue(os.access(SCRIPT, os.X_OK), "installer must be executable")

        chk = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True, timeout=15)
        self.assertEqual((chk.returncode, chk.stderr), (0, ""))

        shellcheck = shutil.which("shellcheck")
        if shellcheck:
            sc = subprocess.run([shellcheck, SCRIPT], capture_output=True, text=True, timeout=30)
            self.assertEqual(sc.returncode, 0, sc.stdout + sc.stderr)

        with open(SCRIPT, encoding="utf-8") as f:
            raw = f.read()
        lower = raw.lower()
        self.assertNotIn(getpass.getuser().lower(), lower, "installer must not hardcode current username")
        self.assertNotIn("/home/", lower, "installer must use $HOME, not hardcoded /home/")
        self.assertNotIn("tailscale funnel", lower, "installer must never reference tailscale funnel")
        self.assertNotIn("sudo", lower, "installer must never use sudo")
        for word in _external_refuse_words():
            self.assertNotIn(word, lower, "installer matched an external refuse-list entry")
        self.assertIn("EUID", raw, "installer must check EUID to refuse root")

        h = run_installer("--help", home=self.home)
        self.assertEqual(h.returncode, 0, h.stderr)
        for needle in ("--dry-run", "--apply", "--undo", "--no-systemctl"):
            self.assertIn(needle, h.stdout)

        bad = run_installer("--not-a-real-flag", home=self.home)
        self.assertEqual(bad.returncode, 2)

    def test_dry_run_default_and_explicit_make_zero_changes(self) -> None:
        before = tree_snapshot(self.tmp)

        for args in ((), ("--dry-run",), ("--dry-run", "--no-systemctl")):
            res = run_installer(*args, home=self.home)
            self.assertEqual(res.returncode, 0, (args, res.stderr))
            self.assertIn("DRY RUN", res.stdout)
            self.assertIn(self.dest_unit, res.stdout)
            self.assertFalse(os.path.exists(self.dest_unit))
            self.assertEqual(tree_snapshot(self.tmp), before)

    def test_apply_installs_unit_with_permissions_and_is_idempotent(self) -> None:
        with open(UNIT, encoding="utf-8") as f:
            expected = f.read()

        first = run_installer("--apply", "--no-systemctl", home=self.home)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(os.path.isfile(self.dest_unit))
        with open(self.dest_unit, encoding="utf-8") as f:
            self.assertEqual(f.read(), expected)
        mode = stat.S_IMODE(os.stat(self.dest_unit).st_mode)
        self.assertEqual(mode, 0o644)

        backups = [n for n in os.listdir(self.dest_dir) if n.startswith("nyxus-pocket.service.bak-")]
        self.assertEqual(backups, [])

        second = run_installer("--apply", "--no-systemctl", home=self.home)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("idempotent", second.stdout)
        with open(self.dest_unit, encoding="utf-8") as f:
            self.assertEqual(f.read(), expected)
        backups = [n for n in os.listdir(self.dest_dir) if n.startswith("nyxus-pocket.service.bak-")]
        self.assertEqual(backups, [])

        status = run_installer("--status", "--no-systemctl", home=self.home)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("matches source", status.stdout)

        undo = run_installer("--undo", "--no-systemctl", home=self.home)
        self.assertEqual(undo.returncode, 0, undo.stderr)
        self.assertFalse(os.path.exists(self.dest_unit))

        # Undoing again when nothing is installed is clean and exits 0.
        undo_again = run_installer("--undo", "--no-systemctl", home=self.home)
        self.assertEqual(undo_again.returncode, 0, undo_again.stderr)

    def test_apply_backs_up_modified_unit_and_undo_restores_exact_prior_file(self) -> None:
        os.makedirs(self.dest_dir, mode=0o755, exist_ok=True)
        prior_content = "[Unit]\nDescription=Custom prior unit\n\n[Service]\nExecStart=/bin/true\n"
        with open(self.dest_unit, "w", encoding="utf-8") as f:
            f.write(prior_content)
        os.chmod(self.dest_unit, 0o600)

        with open(UNIT, encoding="utf-8") as f:
            expected = f.read()

        applied = run_installer("--apply", "--no-systemctl", home=self.home)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("saved backup:", applied.stdout)
        with open(self.dest_unit, encoding="utf-8") as f:
            self.assertEqual(f.read(), expected)
        self.assertEqual(stat.S_IMODE(os.stat(self.dest_unit).st_mode), 0o644)

        backups = sorted(n for n in os.listdir(self.dest_dir) if n.startswith("nyxus-pocket.service.bak-"))
        self.assertEqual(len(backups), 1)
        with open(os.path.join(self.dest_dir, backups[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), prior_content)

        undone = run_installer("--undo", "--no-systemctl", home=self.home)
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertIn("restored prior unit from backup:", undone.stdout)
        self.assertTrue(os.path.isfile(self.dest_unit))
        with open(self.dest_unit, encoding="utf-8") as f:
            self.assertEqual(f.read(), prior_content)
        self.assertEqual(stat.S_IMODE(os.stat(self.dest_unit).st_mode), 0o600)

        remaining_backups = [n for n in os.listdir(self.dest_dir) if n.startswith("nyxus-pocket.service.bak-")]
        self.assertEqual(remaining_backups, [])

    def test_respects_xdg_config_home(self) -> None:
        xdg = os.path.join(self.tmp, "custom-xdg")
        res = run_installer("--apply", "--no-systemctl", home=self.home, xdg_config_home=xdg)
        self.assertEqual(res.returncode, 0, res.stderr)
        custom_unit = os.path.join(xdg, "systemd", "user", "nyxus-pocket.service")
        self.assertTrue(os.path.isfile(custom_unit))
        self.assertFalse(os.path.exists(self.dest_unit))

        undo = run_installer("--undo", "--no-systemctl", home=self.home, xdg_config_home=xdg)
        self.assertEqual(undo.returncode, 0, undo.stderr)
        self.assertFalse(os.path.exists(custom_unit))

    def test_systemctl_user_invocations_via_stub(self) -> None:
        fakebin = os.path.join(self.tmp, "fakebin")
        os.makedirs(fakebin, mode=0o755)
        log_path = os.path.join(self.tmp, "systemctl.log")
        stub = os.path.join(fakebin, "systemctl")
        with open(stub, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{log_path}"\n'
                'if [ "${2:-}" = "is-enabled" ] || [ "${2:-}" = "is-active" ]; then exit 0; fi\n'
                "exit 0\n"
            )
        os.chmod(stub, 0o755)

        env = isolated_env(self.home)
        env["PATH"] = fakebin + os.pathsep + env["PATH"]

        applied = subprocess.run([SCRIPT, "--apply"], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertTrue(os.path.isfile(self.dest_unit))

        undone = subprocess.run([SCRIPT, "--undo"], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertFalse(os.path.exists(self.dest_unit))

        with open(log_path, encoding="utf-8") as f:
            calls = [line.strip() for line in f if line.strip()]
        self.assertIn("--user daemon-reload", calls)
        self.assertIn("--user enable --now nyxus-pocket.service", calls)
        self.assertIn("--user disable --now nyxus-pocket.service", calls)
        for call in calls:
            self.assertTrue(call.startswith("--user "), f"unexpected non-user systemctl call: {call}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
