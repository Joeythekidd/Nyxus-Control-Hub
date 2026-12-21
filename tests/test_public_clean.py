#!/usr/bin/env python3
"""Unit tests for nyxus_board32.privlocks and public-release repo hygiene.

    python3 -m unittest tests/test_public_clean.py [-v]

Verifies:
  1. privlocks.py behavior (empty default, env var parsing, locked-words.list
     parsing, symlink resolution, and text/path matching);
  2. repository public hygiene across every tracked (and not-yet-committed,
     not-ignored) non-binary file, INCLUDING the bundled engine (engine/**),
     install.sh and bin/nyx-hub-init:
     - zero hardcoded /home/<user> or /Users/<user> paths,
     - zero "tailscale funnel" references in non-test scripts/docs,
     - zero personal webmail addresses, Tailscale CGNAT addresses or real
       *.ts.net host names (tests may use the documented placeholders only),
     - zero API keys or private-key blocks,
     - zero occurrences of this machine's own identity words (the login name
       and the hostname's parts, derived at run time so that the words
       themselves never have to be written into the repository),
     - zero hits against private word lists kept OUTSIDE the repository:
       NYXUS_REFUSE_LIST or ~/.config/nyxus/bake-refuse.list,
       NYXUS_PRIVATE_WORDS (comma separated) and
       ~/.config/nyxus-board/private-words.list (one per line).
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
import socket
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
    """Tracked files plus new files not yet committed (but not git-ignored ones)."""
    out = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                                  cwd=ROOT, text=True)
    files: list[str] = []
    for rel in sorted(set(out.splitlines())):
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


# Placeholders that real accounts, machines and tailnets never use.
WEBMAIL_DOMAINS = ("gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
                   "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.net")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
MAC_HOME_RE = re.compile(r"/Users/(?!Shared\b)[A-Za-z0-9._-]+")
CGNAT_RE = re.compile(r"\b100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.\d{1,3}\.\d{1,3}\b")
TS_HOST_RE = re.compile(r"\b[a-z0-9-]+\.([a-z0-9-]+)\.ts\.net\b", re.I)
TEST_PLACEHOLDER_IPS = frozenset({"100.64.0.1"})
TEST_PLACEHOLDER_TAILNETS = frozenset({"tail1234"})
SECRET_RES = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{32,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
# Identity parts too generic to mean anything (CI runners, stock hostnames).
GENERIC_IDENTITY = frozenset({
    "root", "user", "users", "runner", "runneradmin", "admin", "ubuntu", "debian", "fedora", "arch", "linux",
    "localhost", "local", "localdomain", "home", "build", "builder", "test", "tests", "dev", "devbox", "box",
    "host", "server", "desktop", "laptop", "macbook", "macbook-pro", "imac", "mac", "github", "gitlab", "docker",
    "container", "codespaces", "vscode", "nyxus", "suxyn", "lan", "internal", "pro", "air", "mini",
})


def _identity_words() -> list[str]:
    """This machine's own identity words, so a leak is caught without naming them in the repo."""
    raw: list[str] = []
    try:
        raw.append(getpass.getuser())
    except (KeyError, OSError):
        pass
    raw.append(os.path.basename(os.path.expanduser("~").rstrip(os.sep)))
    try:
        raw.extend(re.split(r"[-._]+", socket.gethostname()))
    except OSError:
        pass
    words: list[str] = []
    for w in raw:
        w = (w or "").strip().lower()
        if len(w) >= 4 and not w.isdigit() and w not in GENERIC_IDENTITY and w not in words:
            words.append(w)
    return words


def _private_words() -> list[str]:
    """Extra private words kept outside the repo (env or config file); never committed."""
    words: list[str] = []
    for part in re.split(r"[,\n]+", os.environ.get("NYXUS_PRIVATE_WORDS", "")):
        if part.strip():
            words.append(part.strip().lower())
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(cfg, "nyxus-board", "private-words.list")
    if os.path.isfile(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if s and not s.startswith("#"):
                    words.append(s.lower())
    return words


def _scan(pattern_check, *, skip_tests: bool = False) -> list[str]:
    hits: list[str] = []
    for rel in _tracked_text_files():
        if skip_tests and (rel.startswith("tests/") or "/tests/" in rel):
            continue
        with open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                for found in pattern_check(rel, line):
                    hits.append(f"{rel}:{lineno}: {found}")
    return hits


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
    def test_scan_covers_the_bundled_engine_and_installer(self) -> None:
        files = set(_tracked_text_files())
        for must in ("install.sh", "bin/nyx-hub-init", "engine/README.md", "engine/pyproject.toml",
                     "engine/bin/nyx-board", "engine/bin/nyx-board-mcp", "engine/bin/nyx-board-wait",
                     "engine/src/nyxus_board/cli.py", "engine/src/nyxus_board/config.py",
                     "engine/src/nyxus_board/constitution.py", "engine/src/nyxus_board/locks.py",
                     "engine/src/nyxus_board/default_locks.py", "engine/docs/write-gate.md",
                     "engine/contrib/hyprland-nyx-board.conf", "engine/tests/test_writegate.py"):
            self.assertIn(must, files, f"{must} is not covered by the hygiene scan")
        self.assertGreater(sum(1 for f in files if f.startswith("engine/")), 50)

    def test_no_mac_home_paths(self) -> None:
        hits = _scan(lambda rel, line: [m.group(0) for m in MAC_HOME_RE.finditer(line)])
        self.assertEqual(hits, [], "Hardcoded /Users/<user> paths found:\n" + "\n".join(hits))

    def test_no_personal_webmail_addresses(self) -> None:
        def check(rel: str, line: str) -> list[str]:
            return [m.group(0) for m in EMAIL_RE.finditer(line)
                    if m.group(1).lower() in WEBMAIL_DOMAINS]
        hits = _scan(check)
        self.assertEqual(hits, [], "Personal e-mail addresses found:\n" + "\n".join(hits))

    def test_no_tailnet_addresses_or_host_names(self) -> None:
        def check(rel: str, line: str) -> list[str]:
            in_tests = rel.startswith("tests/") or "/tests/" in rel
            found = [ip for ip in CGNAT_RE.findall(line) if not (in_tests and ip in TEST_PLACEHOLDER_IPS)]
            found += [m.group(0) for m in TS_HOST_RE.finditer(line)
                      if not (in_tests and m.group(1).lower() in TEST_PLACEHOLDER_TAILNETS)]
            return found
        hits = _scan(check)
        self.assertEqual(hits, [], "Tailscale addresses or host names found:\n" + "\n".join(hits))

    def test_no_api_keys_or_private_keys(self) -> None:
        hits = _scan(lambda rel, line: [m.group(0)[:12] + "..." for rx in SECRET_RES for m in rx.finditer(line)])
        self.assertEqual(hits, [], "Secrets found:\n" + "\n".join(hits))

    def test_no_identity_words_of_this_machine(self) -> None:
        words = _identity_words()
        if not words:
            self.skipTest("no distinctive login or host name on this machine to check for")
        def check(rel: str, line: str) -> list[str]:
            low = line.lower()
            return [f"identity word #{i + 1}" for i, w in enumerate(words) if w in low]
        hits = _scan(check)
        self.assertEqual(hits, [], "This machine's login or host name appears in the repo:\n" + "\n".join(hits))

    def test_no_private_words_from_outside_the_repo(self) -> None:
        words = _private_words()
        if not words:
            self.skipTest("no NYXUS_PRIVATE_WORDS or ~/.config/nyxus-board/private-words.list on this machine")
        def check(rel: str, line: str) -> list[str]:
            low = line.lower()
            return [f"private word #{i + 1}" for i, w in enumerate(words) if w in low]
        hits = _scan(check)
        self.assertEqual(hits, [], "Private words found:\n" + "\n".join(hits))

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
