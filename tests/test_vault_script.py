#!/usr/bin/env python3
"""The Owner's vault script: its plan, its refusals, and that a dry run changes nothing.

    python3 tests/test_vault_script.py [-v]

Only --dry-run and --status are ever run here, plus --apply / --undo WITHOUT
root to see them refuse. Nothing is mounted, created or moved: applying the
script is the Owner's job, by hand, with sudo.
"""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "owner-setup-projects-vault.sh")


LOCK_WORDS = "vault-secret,private-hold"


def run(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ) if env is None else dict(env)
    full_env.setdefault("NYXUS_BOARD32_LOCKED_WORDS", LOCK_WORDS)
    return subprocess.run([SCRIPT, *args], capture_output=True, text=True, timeout=60, env=full_env)


def fstype(path: str) -> str:
    return subprocess.run(["findmnt", "-no", "FSTYPE", "-T", path], capture_output=True, text=True).stdout.strip()


def tree(path: str) -> list:
    out = []
    for base, dirs, files in os.walk(path):
        for n in sorted(dirs + files):
            st = os.lstat(os.path.join(base, n))
            out.append((os.path.relpath(os.path.join(base, n), path), st.st_mode, st.st_mtime_ns, st.st_size))
    return sorted(out)


class VaultScript(unittest.TestCase):
    def test_it_parses_and_explains_itself(self) -> None:
        p = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        p = run("--help")
        self.assertEqual(p.returncode, 0)
        for needle in ("OWNER SCRIPT", "--dry-run", "--apply", "--undo", "never deleted", "Locked folders"):
            self.assertIn(needle, p.stdout)
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_bad_arguments_are_usage_errors(self) -> None:
        for args in (("--frobnicate",), ("--name", "projects"), ("--quota", "lots"), ("--projects", "relative/path"),
                     ("--user", "no-such-user-zz")):
            p = run(*args)
            self.assertEqual(p.returncode, 2, (args, p.stdout, p.stderr))

    def test_a_locked_path_is_refused_outright(self) -> None:
        p = run("--dry-run", "--projects", "/tmp/projects/vault-secret")
        self.assertEqual(p.returncode, 3)
        self.assertIn("locked", p.stderr)

    def test_not_btrfs_is_refused(self) -> None:
        d = tempfile.mkdtemp(dir="/dev/shm")
        try:
            p = run("--dry-run", "--projects", d)
            self.assertEqual(p.returncode, 3)
            self.assertIn("not Btrfs", p.stderr)
        finally:
            shutil.rmtree(d)

    @unittest.skipUnless(fstype(os.path.expanduser("~")) == "btrfs", "the home folder is not on Btrfs")
    def test_dry_run_prints_the_whole_plan_and_changes_nothing(self) -> None:
        base = tempfile.mkdtemp(prefix="nyxus-vault-test-", dir=os.path.expanduser("~/.cache"))
        try:
            proj = os.path.join(base, "Projects")
            for name in ("alpha", "beta gamma", ".hidden-tool", "vault-secret", "my-VAULT-SECRET-notes"):
                os.makedirs(os.path.join(proj, name))
                with open(os.path.join(proj, name, "file.txt"), "w") as f:
                    f.write(name)
            fstab = os.path.join(base, "fstab")
            with open(fstab, "w") as f:
                f.write("# test fstab\n")
            before, fstab_before = tree(base), "# test fstab\n"
            env = dict(os.environ, NYXUS_VAULT_FSTAB=fstab, NYXUS_BOARD32_LOCKED_WORDS=LOCK_WORDS)
            p = run("--dry-run", "--projects", proj, "--user", getpass.getuser(), "--quota", "50G", "--snapper", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stderr, "")
            out = p.stdout
            self.assertIn("Nothing will be changed", out)
            self.assertIn("DRY RUN: nothing was changed", out)
            self.assertIn("btrfs subvolume create", out)
            self.assertIn("/@nyxus-projects", out)
            for name in ("alpha", "beta\\ gamma", ".hidden-tool"):
                self.assertIn(f"cp -a --reflink=always -- {proj}/{name} ", out)
            for name in ("vault-secret", "my-VAULT-SECRET-notes"):
                self.assertNotIn(f"cp -a --reflink=always -- {proj}/{name}", out, "a locked folder would be copied")
                self.assertIn(f"locked, not copied and not opened: {name}", out)
                self.assertIn(f"/{name}  {proj}/{name}  none  bind", out)
            self.assertIn(f"mv -T -- {proj} {proj}.pre-vault-", out)
            self.assertIn("subvol=/@nyxus-projects", out)
            self.assertIn("# nyxus-projects-vault", out)
            self.assertIn("btrfs qgroup limit 50G", out)
            self.assertIn("snapper -c nyxus-projects create-config", out)
            self.assertNotIn(" rm ", out)
            self.assertNotIn("subvolume delete", out, "applying must never delete anything")
            self.assertEqual(tree(base), before, "the dry run changed something on disk")
            with open(fstab) as f:
                self.assertEqual(f.read(), fstab_before)
            # status names locked folders and nothing more
            s = run("--status", "--projects", proj, env=env)
            self.assertEqual(s.returncode, 0, s.stderr)
            self.assertIn("a plain folder", s.stdout)
            self.assertIn("locked, by name only: 2", s.stdout)
            # the real thing refuses without root, and so does undo
            a = run("--apply", "--projects", proj, env=env)
            self.assertEqual(a.returncode, 3)
            self.assertIn("needs root", a.stderr)
            u = run("--undo", "--projects", proj, env=env)
            self.assertEqual(u.returncode, 3)
            self.assertEqual(tree(base), before)
        finally:
            shutil.rmtree(base)

    @unittest.skipUnless(shutil.which("strace"), "strace is not installed")
    @unittest.skipUnless(fstype(os.path.expanduser("~")) == "btrfs", "the home folder is not on Btrfs")
    def test_dry_run_never_looks_inside_a_locked_folder(self) -> None:
        base = tempfile.mkdtemp(prefix="nyxus-vault-test-", dir=os.path.expanduser("~/.cache"))
        try:
            proj = os.path.join(base, "Projects")
            for name in ("alpha", "vault-secret"):
                os.makedirs(os.path.join(proj, name, "inner"))
            trace = os.path.join(base, "trace")
            # A bare environment: a shell otherwise looks at whatever folder the caller came from.
            env = {
                "PATH": os.environ["PATH"],
                "HOME": os.path.expanduser("~"),
                "USER": getpass.getuser(),
                "NYXUS_BOARD32_LOCKED_WORDS": LOCK_WORDS,
            }
            p = subprocess.run(["strace", "-f", "-qq", "-e", "trace=%file", "-o", trace, SCRIPT, "--dry-run", "--projects", proj],
                               capture_output=True, text=True, timeout=120, env=env, cwd="/")
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(trace) as f:
                lines = f.read().splitlines()
            self.assertTrue(any(f'"{proj}"' in ln for ln in lines), "the folder itself should have been listed")
            locked = os.path.join(proj, "vault-secret")
            hits = [ln for ln in lines if locked in ln or '"vault-secret' in ln]
            self.assertEqual(hits, [], "the dry run touched a locked folder:\n" + "\n".join(hits[:8]))
        finally:
            shutil.rmtree(base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
