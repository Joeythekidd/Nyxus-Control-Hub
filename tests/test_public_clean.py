#!/usr/bin/env python3
"""Unit tests for nyxus_board32.privlocks and public-release repo hygiene.

    python3 -m unittest tests/test_public_clean.py [-v]

Verifies:
  1. privlocks.py behavior (empty default, env var parsing, locked-words.list
     parsing, symlink resolution, and text/path matching);
  2. repository public hygiene across all tracked non-binary files:
     - zero hardcoded /home/<user> paths,
     - zero "tailscale funnel" references in non-test scripts/docs,
     - zero hits against NYXUS_REFUSE_LIST or ~/.config/nyxus/bake-refuse.list
       when that external refuse list is present.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nyxus_board32 import privlocks  # noqa: E402

HOME_USER_RE = re.compile(r"/home/[A-Za-z0-9._-]+")
BINARY_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".woff", ".woff2"})


def _tracked_text_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True)
    files: list[str] = []
    for rel in out.splitlines():
        if not rel:
            continue
        _, ext = os.path.splitext(rel.lower())
        if ext in BINARY_EXTS:
            continue
        full = os.path.join(ROOT, rel)
        if not os.path.isfile(full):
            continue
        with open(full, "rb") as fh:
            head = fh.read(4096)
        if b"\x00" in head:
            continue
        files.append(rel)
    return files


def _load_refuse_entries(path: str | None = None) -> list[str]:
    target = path if path is not None else (
        os.environ.get("NYXUS_REFUSE_LIST") or os.path.expanduser("~/.config/nyxus/bake-refuse.list")
    )
    if not target or not os.path.isfile(target):
        return []
    entries: list[str] = []
    with open(target, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s and not s.startswith("#"):
                entries.append(s.lower())
    return entries


class PrivlocksUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = dict(os.environ)
        self.tmp = tempfile.mkdtemp(prefix="nyxus-privlocks-test-")
        self.xdg = os.path.join(self.tmp, "xdg-config")
        os.makedirs(self.xdg, mode=0o700)
        os.environ["XDG_CONFIG_HOME"] = self.xdg
        os.environ.pop("NYXUS_BOARD32_LOCKED_WORDS", None)
        os.environ.pop("NYXUS_BOARD32_LOCKED_WORDS_FILE", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_default_when_no_file_or_env(self) -> None:
        expected = os.path.join(self.xdg, "nyxus-board-32", "locked-words.list")
        self.assertEqual(privlocks.locked_words_path(), expected)
        self.assertEqual(privlocks.locked_words(), ())
        self.assertEqual(privlocks.locked_vault_names(), ())
        self.assertFalse(privlocks.is_locked_text("anything"))
        self.assertIsNone(privlocks.matched_lock_word("anything"))
        self.assertFalse(privlocks.is_locked_path(self.tmp))

    def test_env_var_parsing_separators_case_and_dedup(self) -> None:
        os.environ["NYXUS_BOARD32_LOCKED_WORDS"] = "  Vault-Secret , PRIVATE-HOLD : alpha-lock\nvault-secret ,, "
        self.assertEqual(privlocks.locked_words(), ("vault-secret", "private-hold", "alpha-lock"))
        self.assertTrue(privlocks.is_locked_text("My VAULT-SECRET folder"))
        self.assertEqual(privlocks.matched_lock_word("my private-hold data"), "private-hold")
        self.assertFalse(privlocks.is_locked_text("public-project"))
        self.assertIsNone(privlocks.matched_lock_word(""))

        os.environ["NYXUS_BOARD32_LOCKED_WORDS"] = ""
        self.assertEqual(privlocks.locked_words(), ())

    def test_file_parsing_comments_blank_lines_and_override(self) -> None:
        cfg_file = privlocks.locked_words_path()
        os.makedirs(os.path.dirname(cfg_file), mode=0o700, exist_ok=True)
        with open(cfg_file, "w", encoding="utf-8") as fh:
            fh.write("# Private lock list\n\n  Vault-Secret \n# another comment\nPrivate-Hold\nvault-secret\n")
        self.assertEqual(privlocks.locked_words(), ("vault-secret", "private-hold"))

        os.environ["NYXUS_BOARD32_LOCKED_WORDS"] = "env-first,private-hold"
        self.assertEqual(privlocks.locked_words(), ("env-first", "private-hold", "vault-secret"))

        custom = os.path.join(self.tmp, "custom.list")
        with open(custom, "w", encoding="utf-8") as fh:
            fh.write("Custom-Lock\n")
        os.environ["NYXUS_BOARD32_LOCKED_WORDS_FILE"] = custom
        os.environ.pop("NYXUS_BOARD32_LOCKED_WORDS", None)
        self.assertEqual(privlocks.locked_words_path(), custom)
        self.assertEqual(privlocks.locked_words(), ("custom-lock",))

    def test_symlink_realpath_lock_detection(self) -> None:
        os.environ["NYXUS_BOARD32_LOCKED_WORDS"] = "vault-secret"
        real_locked = os.path.join(self.tmp, "vault-secret")
        real_public = os.path.join(self.tmp, "public-app")
        os.makedirs(real_locked)
        os.makedirs(real_public)

        abs_link = os.path.join(self.tmp, "innocent-abs")
        rel_link = os.path.join(self.tmp, "innocent-rel")
        ok_link = os.path.join(self.tmp, "innocent-ok")
        os.symlink(real_locked, abs_link)
        os.symlink("vault-secret", rel_link)
        os.symlink(real_public, ok_link)

        self.assertTrue(privlocks.is_locked_path(real_locked))
        self.assertTrue(privlocks.is_locked_path(os.path.join(real_locked, "nested.txt")))
        self.assertTrue(privlocks.is_locked_path(abs_link))
        self.assertTrue(privlocks.is_locked_path(os.path.join(abs_link, "nested.txt")))
        self.assertTrue(privlocks.is_locked_path(rel_link))
        self.assertFalse(privlocks.is_locked_path(real_public))
        self.assertFalse(privlocks.is_locked_path(ok_link))
        self.assertFalse(privlocks.is_locked_path(""))


class PublicHygieneAuditTest(unittest.TestCase):
    def test_no_hardcoded_home_user_paths(self) -> None:
        hits: list[str] = []
        for rel in _tracked_text_files():
            with open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    m = HOME_USER_RE.search(line)
                    if m:
                        hits.append(f"{rel}:{lineno}: {m.group(0)}")
        self.assertEqual(hits, [], "Hardcoded /home/<user> paths found:\n" + "\n".join(hits))

    def test_no_tailscale_funnel_in_non_test_files(self) -> None:
        hits: list[str] = []
        for rel in _tracked_text_files():
            if rel.startswith("tests/"):
                continue
            with open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if "tailscale funnel" in line.lower():
                        hits.append(f"{rel}:{lineno}")
        self.assertEqual(hits, [], "Unexpected 'tailscale funnel' references outside tests/:\n" + "\n".join(hits))

    def test_external_refuse_list_has_zero_hits(self) -> None:
        refuse = _load_refuse_entries()
        if not refuse:
            return
        hits: list[str] = []
        for rel in _tracked_text_files():
            with open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace") as fh:
                low = fh.read().lower()
            for idx, entry in enumerate(refuse):
                if entry in low:
                    hits.append(f"{rel} matched refuse entry #{idx + 1}")
        self.assertEqual(hits, [], "External refuse-list matches found:\n" + "\n".join(hits))


if __name__ == "__main__":
    unittest.main(verbosity=2)
