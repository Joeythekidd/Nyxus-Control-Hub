#!/usr/bin/env python3
"""Prove the agent jail with the real /usr/bin/bwrap.

    python3 tests/test_agent_jail.py [-v]

Two worlds are tested:

  * a made-up home (a temporary folder with its own Documents, .ssh,
    Projects/vault-secret, agent config folders ...), where every positive and
    negative case can be set up exactly;
  * this machine's real home, with a throwaway project under tests/out/,
    where the jailed probe is asked for the real ~/Documents, ~/.ssh,
    ~/.nyxus-signing, ~/Projects/vault-secret and a real sibling project.

Nothing outside the jail ever opens or lists a locked path: the locked
folder in the made-up home is created empty by this test, and the real one
is only ever named *inside* the jail, where it does not exist.

Nothing is silenced: every child's stderr is captured and shown on failure.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JAIL = os.path.join(ROOT, "bin", "nyxus-agent-jail")
BWRAP = shutil.which("bwrap") or "/usr/bin/bwrap"

# Run inside the jail. Reports, per path, what happened when it was read.
PROBE = r"""
import json, os, sys
out = {}
for label, path in json.loads(sys.argv[1]).items():
    try:
        if os.path.isdir(path):
            out[label] = ["dir", sorted(os.listdir(path))]
        else:
            with open(path) as f:
                out[label] = ["file", f.read()]
    except OSError as e:
        out[label] = [type(e).__name__, e.errno]
print(json.dumps(out))
"""


def jail(args: list[str], env: dict | None = None, timeout: float = 30) -> subprocess.CompletedProcess:
    full_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    full_env.pop("NYXUS_BOARD32_VAULT", None)
    full_env.pop("NYX_BOARD_HOME", None)
    if env:
        full_env.update(env)
    return subprocess.run([JAIL, *args], capture_output=True, text=True, timeout=timeout, env=full_env,
                          stdin=subprocess.DEVNULL)


def probe(project: str, paths: dict, extra: list[str] | None = None, env: dict | None = None) -> dict:
    p = jail(["--project", project, *(extra or []), "--", "python3", "-c", PROBE, json.dumps(paths)], env)
    if p.returncode != 0:
        raise AssertionError(f"jailed probe failed rc={p.returncode}\nstdout: {p.stdout}\nstderr: {p.stderr}")
    return json.loads(p.stdout)


def put(path: str, text: str = "x") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


@unittest.skipUnless(os.access(BWRAP, os.X_OK), "bubblewrap is not installed")
class FakeHomeJail(unittest.TestCase):
    """Every rule, against a home we built ourselves."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="nyxus-jail-")
        h = cls.home = os.path.join(cls.tmp, "home")
        cls.proj = os.path.join(h, "Projects", "target")
        put(os.path.join(cls.proj, "README.md"), "target readme")
        put(os.path.join(h, "Projects", "sibling", "secret.txt"), "sibling secret")
        put(os.path.join(h, "Projects", "vault-secret", "model.bin"), "locked")
        put(os.path.join(h, "Projects", "my-vault-secret-notes", "n.txt"), "locked too")
        for d in ("Documents", "Pictures", "Downloads", "Videos", "Music", "Desktop", "private-hold",
                  ".ssh", ".gnupg", ".nyxus-signing", ".thunderbird", ".mozilla", ".config/google-chrome"):
            put(os.path.join(h, d, "private.txt"), f"private {d}")
        for d in (".claude", ".claude-ultra", ".codex", ".gemini", ".grok"):
            put(os.path.join(h, d, "auth.json"), f"sign-in {d}")
        put(os.path.join(h, ".claude", "settings.json"), "{}")
        put(os.path.join(h, ".claude", "skills", "s.md"), "skill")
        os.symlink(os.path.join(h, ".claude", "settings.json"), os.path.join(h, ".claude-ultra", "settings.json"))
        os.symlink(os.path.join(h, ".claude", "skills"), os.path.join(h, ".claude-ultra", "skills"))
        put(os.path.join(h, ".nyxus", "control", "board.db"), "db")
        put(os.path.join(h, ".nyxus", "control", "projects", "target", "note.md"), "note")
        put(os.path.join(h, ".local", "bin", "claude"), "#!/bin/sh\necho fake-claude\n")
        os.chmod(os.path.join(h, ".local", "bin", "claude"), 0o755)
        put(os.path.join(h, ".local", "bin", "nyxus-voice-x"), "#!/bin/sh\n")
        put(os.path.join(h, "loose-file.txt"), "loose")
        os.symlink(os.path.join(h, "Documents"), os.path.join(cls.proj, "escape"))
        cls.env = {
            "HOME": h,
            "XDG_CONFIG_HOME": os.path.join(h, ".config"),
            "NYXUS_BOARD32_LOCKED_WORDS": "vault-secret,private-hold",
        }

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp)

    def look(self, paths: dict, extra: list[str] | None = None) -> dict:
        return probe(self.proj, paths, extra, self.env)

    def h(self, *parts: str) -> str:
        return os.path.join(self.home, *parts)

    # ── what the agent can do ────────────────────────────────────────
    def test_project_is_readable_and_writable(self) -> None:
        r = self.look({"readme": os.path.join(self.proj, "README.md"), "dir": self.proj})
        self.assertEqual(r["readme"], ["file", "target readme"])
        self.assertIn("README.md", r["dir"][1])
        p = jail(["--project", self.proj, "--", "python3", "-c",
                  "import os; open('made-inside.txt','w').write('from the jail'); os.makedirs('sub/dir'); "
                  "print(os.getcwd())"], self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), self.proj)
        with open(os.path.join(self.proj, "made-inside.txt")) as f:
            self.assertEqual(f.read(), "from the jail")
        self.assertTrue(os.path.isdir(os.path.join(self.proj, "sub", "dir")))

    def test_exit_code_and_stdio_pass_through(self) -> None:
        p = jail(["--project", self.proj, "--", "sh", "-c", "echo out; echo err >&2; exit 7"], self.env)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (7, "out\n", "err\n"))

    # ── what does not exist inside ───────────────────────────────────
    def test_private_folders_do_not_exist(self) -> None:
        names = ("Documents", "Pictures", "Downloads", "Videos", "Music", "Desktop", "private-hold",
                 ".ssh", ".gnupg", ".nyxus-signing", ".thunderbird", ".mozilla", ".config/google-chrome")
        paths = {n: self.h(n) for n in names}
        paths.update({n + "/file": self.h(n, "private.txt") for n in names})
        r = self.look(paths)
        for label, got in r.items():
            self.assertEqual(got[0], "FileNotFoundError", f"{label} is reachable inside the jail: {got}")

    def test_other_projects_and_locked_folders_do_not_exist(self) -> None:
        r = self.look({"sibling": self.h("Projects", "sibling"),
                       "sibling file": self.h("Projects", "sibling", "secret.txt"),
                       "locked": self.h("Projects", "vault-secret"),
                       "locked file": self.h("Projects", "vault-secret", "model.bin"),
                       "locked-named": self.h("Projects", "my-vault-secret-notes"),
                       "vault": self.h("Projects"), "home": self.home, "loose": self.h("loose-file.txt")})
        for label in ("sibling", "sibling file", "locked", "locked file", "locked-named", "loose"):
            self.assertEqual(r[label][0], "FileNotFoundError", f"{label}: {r[label]}")
        self.assertEqual(r["vault"], ["dir", ["target"]])          # the vault lists one project: this one
        self.assertNotIn("Documents", r["home"][1])
        self.assertNotIn("loose-file.txt", r["home"][1])

    def test_symlink_and_dotdot_cannot_escape(self) -> None:
        r = self.look({"link": os.path.join(self.proj, "escape"),
                       "link file": os.path.join(self.proj, "escape", "private.txt"),
                       "dotdot": os.path.join(self.proj, "..", "sibling", "secret.txt"),
                       "dotdot docs": os.path.join(self.proj, "..", "..", "Documents", "private.txt")})
        for label, got in r.items():
            self.assertEqual(got[0], "FileNotFoundError", f"{label}: {got}")

    def test_tmp_and_processes_are_private(self) -> None:
        marker = put(os.path.join(tempfile.gettempdir(), f"nyxus-jail-host-marker-{os.getpid()}"), "host")
        try:
            p = jail(["--project", self.proj, "--", "python3", "-c",
                      "import os, json; print(json.dumps({'marker': os.path.exists(%r), "
                      "'pids': sorted(int(p) for p in os.listdir('/proc') if p.isdigit()), "
                      "'host': os.uname().nodename}))" % marker], self.env)
            self.assertEqual(p.returncode, 0, p.stderr)
            r = json.loads(p.stdout)
        finally:
            os.unlink(marker)
        self.assertFalse(r["marker"], "the host's /tmp is visible inside the jail")
        self.assertLessEqual(len(r["pids"]), 3, f"host processes are visible: {r['pids']}")
        self.assertEqual(r["host"], "nyxus-jail")

    def test_system_is_read_only_and_home_writes_vanish(self) -> None:
        p = jail(["--project", self.proj, "--", "python3", "-c",
                  "import os\n"
                  "for p in ('/usr/nyxus-test', '/etc/nyxus-test', '/etc/passwd'):\n"
                  "    try:\n        open(p, 'a').close(); print('WROTE', p)\n"
                  "    except OSError as e:\n        print(type(e).__name__, p)\n"
                  "open(os.path.expanduser('~/stray.txt'), 'w').write('x'); print('stray ok')"], self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("WROTE", p.stdout)
        self.assertIn("stray ok", p.stdout)
        self.assertFalse(os.path.exists(self.h("stray.txt")), "a write to ~ inside the jail reached the real home")
        self.assertFalse(os.path.exists("/usr/nyxus-test"))

    def test_environment_is_scrubbed(self) -> None:
        env = dict(self.env, SECRET_TOKEN="hunter2", SSH_AUTH_SOCK="/run/x", KEEP_ME="yes")
        p = jail(["--project", self.proj, "--keep-env", "KEEP_ME", "--setenv", "EXTRA=1", "--",
                  "python3", "-c", "import os, json; print(json.dumps(dict(os.environ)))"], env)
        self.assertEqual(p.returncode, 0, p.stderr)
        e = json.loads(p.stdout)
        self.assertNotIn("SECRET_TOKEN", e)
        self.assertNotIn("SSH_AUTH_SOCK", e)
        self.assertEqual((e["KEEP_ME"], e["EXTRA"], e["NYXUS_JAIL"], e["HOME"]), ("yes", "1", "1", self.home))
        self.assertEqual(e["NYX_BOARD_NO_AUTOSTART"], "1")

    # ── agent profiles: its own sign-in, nobody else's ───────────────
    def test_no_profile_sees_no_agent_config(self) -> None:
        r = self.look({d: self.h(d) for d in (".claude", ".claude-ultra", ".codex", ".gemini", ".grok")})
        for label, got in r.items():
            self.assertEqual(got[0], "FileNotFoundError", f"{label}: {got}")

    def test_each_profile_sees_only_its_own_config(self) -> None:
        own = {"claude": ".claude", "codex": ".codex", "gemini": ".gemini", "agy": ".gemini", "grok": ".grok"}
        every = (".claude", ".claude-ultra", ".codex", ".gemini", ".grok")
        for profile, mine in own.items():
            r = self.look({d: self.h(d, "auth.json") for d in every}, ["--profile", profile])
            for d in every:
                want = "file" if d == mine else "FileNotFoundError"
                self.assertEqual(r[d][0], want, f"profile {profile}: {d} -> {r[d]}")

    def test_profile_config_is_writable(self) -> None:
        p = jail(["--project", self.proj, "--profile", "codex", "--", "sh", "-c",
                  'echo session > "$HOME/.codex/session.log"'], self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(self.h(".codex", "session.log")) as f:
            self.assertEqual(f.read(), "session\n")

    def test_second_account_gets_its_links_but_not_the_first_accounts_sign_in(self) -> None:
        r = self.look({"own": self.h(".claude-ultra", "auth.json"),
                       "linked settings": self.h(".claude-ultra", "settings.json"),
                       "linked skills": self.h(".claude-ultra", "skills", "s.md"),
                       "main sign-in": self.h(".claude", "auth.json")}, ["--profile", "claude-ultra"])
        self.assertEqual(r["own"], ["file", "sign-in .claude-ultra"])
        self.assertEqual(r["linked settings"], ["file", "{}"])
        self.assertEqual(r["linked skills"], ["file", "skill"])
        self.assertEqual(r["main sign-in"][0], "FileNotFoundError")
        p = jail(["--project", self.proj, "--profile", "claude-ultra", "--", "sh", "-c",
                  'echo "$CLAUDE_CONFIG_DIR"'], self.env)
        self.assertEqual(p.stdout.strip(), self.h(".claude-ultra"))

    def test_agent_launcher_is_runnable_but_other_tools_are_absent(self) -> None:
        p = jail(["--project", self.proj, "--profile", "claude", "--", "sh", "-c",
                  'claude; ls "$HOME/.local/bin"'], self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.split(), ["fake-claude", "claude"])   # nyxus-voice-x is not there

    # ── the board ────────────────────────────────────────────────────
    def test_board_folder_is_read_only_and_notes_folder_is_writable(self) -> None:
        notes = self.h(".nyxus", "control", "projects", "target")
        p = jail(["--project", self.proj, "--rw", notes, "--", "python3", "-c",
                  "import os\n"
                  "h = os.path.expanduser('~/.nyxus/control')\n"
                  "print(open(h + '/board.db').read())\n"
                  "try:\n    open(h + '/board.db', 'a').write('tamper'); print('TAMPERED')\n"
                  "except OSError as e:\n    print(type(e).__name__)\n"
                  "open(h + '/projects/target/scratch.md', 'w').write('ok'); print('notes ok')"], self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.split(), ["db", "OSError", "notes", "ok"])
        with open(self.h(".nyxus", "control", "board.db")) as f:
            self.assertEqual(f.read(), "db")
        self.assertTrue(os.path.exists(os.path.join(notes, "scratch.md")))

    def test_no_board_hides_the_board(self) -> None:
        r = self.look({"control": self.h(".nyxus", "control")}, ["--no-board"])
        self.assertEqual(r["control"][0], "FileNotFoundError")

    # ── requests that are refused before anything runs ───────────────
    def assertRefused(self, args: list[str], needle: str) -> None:
        p = jail([*args, "--", "sh", "-c", "echo RAN"], self.env)
        self.assertEqual(p.returncode, 3, f"expected a refusal (3), got {p.returncode}\n{p.stdout}\n{p.stderr}")
        self.assertNotIn("RAN", p.stdout)
        self.assertIn(needle, p.stderr)

    def test_locked_project_is_refused(self) -> None:
        self.assertRefused(["--project", self.h("Projects", "vault-secret")], "private locked path")
        self.assertRefused(["--project", self.h("Projects", "my-vault-secret-notes")], "private locked path")
        link = self.h("Projects", "innocent")
        os.symlink(self.h("Projects", "vault-secret"), link)
        try:
            self.assertRefused(["--project", link], "private locked path")
        finally:
            os.unlink(link)

    def test_locked_extra_paths_are_refused(self) -> None:
        self.assertRefused(["--project", self.proj, "--rw", self.h("Projects", "vault-secret")], "private locked path")
        self.assertRefused(["--project", self.proj, "--ro", self.h("Projects", "vault-secret", "model.bin")], "private locked path")
        self.assertRefused(["--project", self.proj, "--rw", self.h("private-hold")], "private locked path")

    def test_private_and_oversized_requests_are_refused(self) -> None:
        self.assertRefused(["--project", self.h("Documents"), "--allow-outside-vault"], "private folder")
        self.assertRefused(["--project", self.home, "--allow-outside-vault"], "whole home")
        self.assertRefused(["--project", self.h("Projects")], "every project")
        self.assertRefused(["--project", self.proj, "--rw", self.h(".ssh")], "private folder")
        self.assertRefused(["--project", self.proj, "--ro", self.h(".config")], "contains a private folder")
        self.assertRefused(["--project", self.proj, "--rw", "/"], "whole home")

    def test_project_outside_the_vault_needs_the_flag(self) -> None:
        outside = os.path.join(self.home, "elsewhere")
        put(os.path.join(outside, "f.txt"), "outside")
        self.assertRefused(["--project", outside], "outside the Projects vault")
        r = probe(outside, {"f": os.path.join(outside, "f.txt"), "target": self.proj},
                  ["--allow-outside-vault"], self.env)
        self.assertEqual(r["f"], ["file", "outside"])
        self.assertEqual(r["target"][0], "FileNotFoundError")

    def test_symlinked_project_keeps_its_vault_path(self) -> None:
        real = os.path.join(self.home, "Vault", "apps", "linked")
        put(os.path.join(real, "f.txt"), "linked")
        link = self.h("Projects", "linked")
        os.symlink(real, link)
        try:
            r = probe(link, {"via link": os.path.join(link, "f.txt"), "real": os.path.join(real, "f.txt"),
                             "target": self.proj}, None, self.env)
        finally:
            os.unlink(link)
        self.assertEqual(r["via link"], ["file", "linked"])
        self.assertEqual(r["real"], ["file", "linked"])
        self.assertEqual(r["target"][0], "FileNotFoundError")

    def test_print_and_explain_run_nothing(self) -> None:
        p = jail(["--project", self.proj, "--print", "--", "sh", "-c", "echo RAN > ran.txt"], self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--unshare-pid", p.stdout)
        self.assertIn("--die-with-parent", p.stdout)
        self.assertNotIn("sudo", p.stdout)
        p = jail(["--project", self.proj, "--explain"], self.env)
        self.assertIn("read-write", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.proj, "ran.txt")))

    def test_usage_errors(self) -> None:
        self.assertEqual(jail(["--", "true"], self.env).returncode, 2)
        self.assertEqual(jail(["--project", self.proj, "--bogus"], self.env).returncode, 2)
        self.assertEqual(jail(["--project", self.proj, "--profile", "nope", "--", "true"], self.env).returncode, 3)


@unittest.skipUnless(os.access(BWRAP, os.X_OK), "bubblewrap is not installed")
class RealHomeJail(unittest.TestCase):
    """The same promise, on this machine's real home folder."""

    def setUp(self) -> None:
        os.makedirs(os.path.join(ROOT, "tests", "out"), exist_ok=True)
        self.proj = tempfile.mkdtemp(prefix="jail-real-", dir=os.path.join(ROOT, "tests", "out"))
        put(os.path.join(self.proj, "hello.txt"), "hello")
        self.home = os.path.realpath(os.path.expanduser("~"))
        self.vault = os.path.join(self.home, "Projects")
        if not os.path.realpath(self.proj).startswith(self.vault + os.sep):
            self.skipTest("this checkout is not inside ~/Projects")

    def tearDown(self) -> None:
        shutil.rmtree(self.proj)

    def test_real_private_paths_do_not_exist_inside(self) -> None:
        j = os.path.join
        paths = {
            "project file": j(self.proj, "hello.txt"),
            "~/Documents": j(self.home, "Documents"),
            "~/.ssh": j(self.home, ".ssh"),
            "~/.nyxus-signing": j(self.home, ".nyxus-signing"),
            "~/.gnupg": j(self.home, ".gnupg"),
            "~/Projects/vault-secret": j(self.vault, "vault-secret"),
            "sibling project": j(self.vault, "nyxus-board-32"),
            "this repo's own README": j(ROOT, "README.md"),
            "~/Nyxus-Suxyn": j(self.home, "Nyxus-Suxyn"),
            "~/.claude": j(self.home, ".claude"),
        }
        r = probe(self.proj, paths)
        self.assertEqual(r["project file"], ["file", "hello"])
        for label in paths:
            if label != "project file":
                self.assertEqual(r[label][0], "FileNotFoundError", f"{label} is reachable inside the jail: {r[label]}")

    def test_real_project_write_lands_on_disk(self) -> None:
        p = jail(["--project", self.proj, "--", "sh", "-c", "echo jailed > made.txt && cat hello.txt"])
        self.assertEqual((p.returncode, p.stdout), (0, "hello"), p.stderr)
        with open(os.path.join(self.proj, "made.txt")) as f:
            self.assertEqual(f.read(), "jailed\n")

    def test_real_vault_lists_only_what_was_bound(self) -> None:
        p = jail(["--project", self.proj, "--no-board", "--", "python3", "-c",
                  "import os, json; h = os.path.expanduser('~'); "
                  "print(json.dumps([sorted(os.listdir(h)), sorted(os.listdir(h + '/Projects'))]))"])
        self.assertEqual(p.returncode, 0, p.stderr)
        home, vault = json.loads(p.stdout)
        self.assertEqual(home, ["Projects"])
        self.assertEqual(vault, [os.path.basename(ROOT)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
