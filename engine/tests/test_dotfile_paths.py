"""Dotfiles and dot-directories are matched like any other path (locks and ticket write globs).

Regression: normalize_path() used to end with `lstrip("./")`, which strips every
leading "." as well as a "./" prefix. ".env" became "env" and ".github/x" became
"github/x", so the SECRETS starter lock `**/.env` did not protect a repo-root
.env, `.ssh/**` style locks never fired, and a ticket allowed to write
`.github/workflows/**` was refused for `.github/workflows/ci.yml`.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import ValidationError
from nyxus_board.locks import evaluate_locks_and_deletions, glob_match, normalize_path, path_allowed_by_globs


class NormalizePath(unittest.TestCase):
    def test_leading_dots_are_kept(self) -> None:
        for raw, want in ((".env", ".env"), (".env.local", ".env.local"), (".github/workflows/ci.yml",
                          ".github/workflows/ci.yml"), ("..hidden", "..hidden"), ("src/.secret", "src/.secret"),
                          (".ssh/id_ed25519", ".ssh/id_ed25519")):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_path(raw), want)

    def test_dot_slash_prefixes_still_go(self) -> None:
        for raw, want in (("./src/a.py", "src/a.py"), ("././src/a.py", "src/a.py"), ("./.env", ".env"),
                          (".//.github//workflows/ci.yml", ".github/workflows/ci.yml"), ("src/./a.py", "src/a.py"),
                          (".", "."), ("./", ".")):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_path(raw), want)

    def test_traversal_is_still_refused(self) -> None:
        for raw in ("..", "../x", "./../x", "src/../../x"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValidationError):
                    normalize_path(raw)

    def test_globs(self) -> None:
        cases = (
            (".env", "**/.env", True), (".env", ".env", True), (".env.prod", "**/.env.*", True),
            ("config/.env", "**/.env", True), (".ssh/id_rsa", ".ssh/**", True),
            (".github/workflows/ci.yml", ".github/workflows/**", True), ("./.github/workflows/ci.yml",
                                                                         ".github/workflows/**", True),
            ("env", "**/.env", False), ("github/workflows/ci.yml", ".github/workflows/**", False),
            (".github/workflows/ci.yml", "github/**", False), (".envrc", "**/.env", False),
        )
        for path, pat, want in cases:
            with self.subTest(path=path, pattern=pat):
                self.assertEqual(glob_match(path, pat), want)
        self.assertTrue(path_allowed_by_globs(".github/workflows/ci.yml", ["engine/**", ".github/workflows/**"]))
        self.assertFalse(path_allowed_by_globs(".github/dependabot.yml", ["engine/**", ".github/workflows/**"]))


class EngineDotfiles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "repo").mkdir()
        self.engine = ControlPlaneEngine(root / "board.db")
        self.engine.create_project(project_id="dot", name="Dot", repo_path=str(root / "repo"))
        self.engine.claim_head(project_id="dot", agent_id="head-1", model="claude-opus-4-6")
        self.engine.add_lock(project_id="dot", zone="SECRETS", pattern="**/.env", description="env files",
                             agent_id="head-1")

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_root_env_is_locked(self) -> None:
        for path in (".env", "./.env", "app/.env"):
            with self.subTest(path=path):
                res = self.engine.check_locks(project_id="dot", paths=[path])
                self.assertFalse(res["allowed"], f"{path} must hit the **/.env SECRETS lock")
                self.assertTrue(any(v.get("type") != "WRITE_BOUNDARY" for v in res["violations"]))
        self.assertTrue(self.engine.check_locks(project_id="dot", paths=[".envrc", "src/env.py"])["allowed"])

    def test_dot_dir_write_glob_is_honoured(self) -> None:
        res = evaluate_locks_and_deletions(
            paths=[".github/workflows/ci.yml", "engine/x.py"], deleted_paths=[], locks=[], unlock_tokens=[],
            allowed_write_globs=["engine/**", ".github/workflows/**"])
        self.assertTrue(res["allowed"], res["violations"])
        res = evaluate_locks_and_deletions(
            paths=[".github/CODEOWNERS"], deleted_paths=[], locks=[], unlock_tokens=[],
            allowed_write_globs=["engine/**", ".github/workflows/**"])
        self.assertFalse(res["allowed"])
        self.assertEqual(res["violations"][0]["type"], "WRITE_BOUNDARY")


if __name__ == "__main__":
    unittest.main()
