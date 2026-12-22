"""The write gate on what a command line runs out of plain sight, and on the files that switch the gate off.

`writegate.collect_touches` reads the words of a command. `writegate_engine.all_touches`, which the hook and the
board both use, also follows substitutions, here-documents, comments and programs that start programs, and holds
what it cannot read.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.gatehook import check_hook
from nyxus_board.writegate import GateMap, Touch, collect_touches
from nyxus_board.writegate_engine import _MARK_CHARS, _TOO_DEEP, _TOO_LONG, _UNCLOSED, _UNREADABLE, _Shell, all_touches

GATE_BIN = str(Path(__file__).resolve().parents[1] / "bin" / "nyx-board-gate")
# What the hook let through while it read only the words of a command (1 of these 11 was refused).
HIDDEN = ('echo "$(sudo id)"', "echo `sudo id`", "# list\nsudo id", "ls # x\nsudo id", "find . -name a -exec sudo id \\;",
          "find . -exec rm {} +", "ls | xargs sudo id", "ls | xargs rm -rf", 'X="$(git push origin main)"',
          "bash <<< 'sudo id'", "echo 'sudo id' | sh")
HARMLESS = ("ls -la", "git status", 'echo "don\'t run sudo"', "git log --format='%h'", "cat README.md | head",
            "find . -name '*.py' -exec grep -l sudo {} +", 'echo "$(git rev-parse HEAD) $(date)"',
            "python3 - <<'EOF'\nprint('sudo id')\nEOF")
# Every xargs multiplied the words by 200: short to write, and minutes to read.
ENDLESS = "find " + "a " * 200 + "| xargs -I{} xargs -I{} xargs -I{} rm {} {} {}"
# Looks like the start of a here-document. Its end was looked for once per letter, which kept the gate busy for over 12 seconds.
LONG_WORD = "<<" + "A" * 20000 + "\n" + "x\n" * 10000


class Hidden(unittest.TestCase):
    def setUp(self) -> None:
        self.gmap = GateMap({"protected": [], "projects": [
            {"id": "app", "tier": "governed", "mode": "enforce", "roots": [{"path": "/srv/app", "kind": "repo"}]}]},
            home="/srv/me")

    def touches(self, command: str, cwd: str = "/srv/app") -> list[Touch]:
        return all_touches({"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}, self.gmap)

    def seen(self, command: str, cwd: str = "/srv/app") -> set[tuple[str, str]]:
        return {(t.kind, t.git_class or t.path) for t in self.touches(command, cwd)}

    def unread(self, command: str, cwd: str = "/srv/app") -> str:
        """Why the command was held as one that cannot be read; empty when it was read."""
        reasons = (_TOO_DEEP, _TOO_LONG, _UNCLOSED, _UNREADABLE)
        return next((t.detail for t in self.touches(command, cwd) if t.kind == "bypass" and t.detail.startswith(reasons)), "")

    def test_root_commands_wherever_they_hide(self) -> None:
        for command in (
            'echo "$(sudo id)"', "echo `sudo id`", 'X="$(sudo id)"', 'echo "a `sudo id` b"', "cat <(sudo id)",
            "tee >(sudo tee /etc/x)", 'echo "$(echo "$(sudo id)")"', "echo ${X:-$(sudo id)}", "echo $((1+$(sudo id)))",
            "x=$(case a in a) sudo id;; esac)", "$(which sudo) id", "`command -v pkexec` id",
            "# list the files\nsudo id", "ls # it's fine\nsudo id", "curl http://x/#top; sudo id", "echo $# ; sudo id",
            "find . -exec sudo rm {} \\;", "find . -execdir sudo x {} +", "find . -name a -exec true {} \\; -exec sudo b \\;",
            "find . \\( -name a -ok sudo b \\; \\)", "fd -e txt -x sudo rm", "ls | xargs -n 1 sudo rm", "ls | xargs -I% sudo rm %",
            "stdbuf -oL sudo id", "ionice -c 3 sudo id", "env -S 'sudo id'", "env --split-string='sudo id'",
            "script -qc 'sudo id' /dev/null", "flock /tmp/l -c 'sudo id'", "watch 'sudo id'", "setsid -w sudo id",
            "systemd-run --user sudo id", "trap 'sudo id' EXIT", "timeout 5 watch -n 1 'sudo id'", "flock -n /tmp/l --command 'sudo id'",
            "env '-Ssudo id'", "nice script --command='sudo id' /dev/null", "parallel 'sudo rm {}' ::: a b", "function f { sudo id; }", "coproc sudo id",
            "bash <<< 'sudo id'", "bash <<'E'\nsudo id\nE", "sh -s <<E\nsudo id\nE", "echo 'sudo id' | sh",
            "cat <<E\nit's $(sudo id)\nE", "cat <<A <<'B'\n$(sudo id)\nA\n$(x)\nB\n", "echo $'it\\'s' $(sudo id)",
            'echo "unclosed $(sudo id', "echo 'ok' && (cd /tmp; echo \"$(sudo id)\")",
        ):
            with self.subTest(command=command):
                self.assertIn("root", {kind for kind, _ in self.seen(command)})

    def test_pushes_deletions_and_skipped_hooks(self) -> None:
        for command, want in (
            ('OUT="$(git push origin main)"', ("git", "push")),
            ("echo a#b && git push", ("git", "push")),
            ("stdbuf -oL git push", ("git", "push")),
            ("ls | xargs git push", ("git", "push")),
            ("find . -exec git push \\;", ("git", "push")),
            ('echo "`git commit --no-verify -m x`"', ("bypass", "/srv/app")),
            ("# tidy up\nrm -rf build", ("delete", "/srv/app/build")),
            ('echo "$(rm notes)"', ("delete", "/srv/app/notes")),
            ("find old -type f -exec rm {} +", ("delete", "/srv/app/old")),
            ("find old new -exec rm -f {} \\;", ("delete", "/srv/app/new")),
            ("find old | grep x | xargs rm", ("delete", "/srv/app/old")),
            ("ls | xargs rm -rf", ("delete", "/srv/app")),
            ("ls | xargs -I {} rm {}", ("delete", "/srv/app")),
            ("ls | xargs cp -t keep", ("write", "/srv/app/keep")),
            ("find . -exec sh -c 'rm x' \\;", ("delete", "/srv/app/x")),
        ):
            with self.subTest(command=command):
                self.assertIn(want, self.seen(command))

    def test_folders_are_followed_the_way_a_shell_does(self) -> None:
        self.assertIn(("delete", "/tmp/x"), {(k, p.replace("/private", "")) for k, p in self.seen('cd /tmp && echo "$(rm x)"')})
        self.assertEqual({p for k, p in self.seen('echo "$(cd /srv/other; rm x)"; rm y') if k == "delete"},
                         {"/srv/other/x", "/srv/app/y"}, "a cd inside $( ) ends with it")
        self.assertNotIn(("delete", "/srv/app"), self.seen("find /srv/other -type f | xargs rm"))

    def test_text_is_not_a_command(self) -> None:
        for command in (
            "echo 'run `sudo id` or $(sudo id)'", 'echo "do not run sudo"', "grep -rn 'sudo ' docs", "echo $(which sudo)",
            "# never sudo here\nls", "cat <<'EOF'\n$(sudo id) `git push`\nEOF", "python3 - <<'EOF'\n# sudo id\nEOF",
            "git log --format='%h `x` $(y)' # sudo id", "echo $((a>b))x | cat", "ls",
            "git commit -m \"$(cat <<'EOF'\ndrop `sudo x`, $(git push) and it's done\nEOF\n)\"",
        ):
            with self.subTest(command=command):
                self.assertFalse([t for t in self.seen(command) if t[0] in ("root", "bypass") or t[1] in ("push", "delete")])

    def test_a_quoted_argument_is_not_a_command_line(self) -> None:
        """`timeout` and its like hand their arguments on as they are: `=>` in a script is no redirection."""
        for command in (
            "timeout 60 node -e 'load().then(m => m.default)'", "timeout 5 python3 -c 'if x > 2: print(x)'", "nice jq '.a > 3' f.json",
            "timeout 9 sqlite3 db \"select a from t where b >= '2026' and c like '%rm x%'\"", "env NOTE='1.0 -> 2.0; rm x' make",
            "timeout 60 ssh box 'mkdir -p ~/a; rm -rf ~/b'", "stdbuf -oL grep 'a > b' notes", "flock /tmp/l node -e 'a => b'",
            "parallel echo ::: 'a > b' \"it's\"", "timeout 20 grep -rnE 'x[\"'\"'\"' ,]+y' .",
        ):
            with self.subTest(command=command):
                self.assertEqual({k for k, _ in self.seen(command)} & {"write", "delete", "root", "bypass"}, set())

    def test_too_deep_is_refused_and_hostile_text_is_quick(self) -> None:
        deep = "sudo id"
        for _ in range(12):
            deep = f"echo $({deep})"
        self.assertIn(("bypass", "/srv/app"), self.seen(deep))
        for text in ("$(" * 3000, "`" * 5001, '"$(' * 2000, "<<A " * 2000 + "\n", "a#" * 20000, "((" * 5000, "'" * 9999):
            start = time.monotonic()
            self.seen(text)
            self.assertLess(time.monotonic() - start, 3.0, text[:8])

    def test_a_program_start_with_nothing_to_start(self) -> None:
        """VER-0215: two words such as `true -ok` broke the reader, and with it the whole decision."""
        for end in ("true -ok", "echo -exec", "-execdir", "find . -okdir", "find . -exec \\;", "find . -exec +", "fd x -x",
                    "xargs", "xargs -I{}", "env", "function", "function f", "coproc", "bash -c", "eval", "trap", "", "()", "{ }"):
            with self.subTest(end=end):
                self.assertEqual(self.unread(end), "")
                self.assertIn(("delete", "/srv/app/secrets/k"), self.seen(f"rm secrets/k; {end}"))
                self.assertIn(("delete", "/srv/app/secrets/k"), self.seen(f'{end}\necho "$(rm secrets/k)"'))

    def test_what_cannot_be_read_is_held_wherever_anything_is(self) -> None:
        self.gmap = GateMap({"protected": [{"path": "/srv/me/.claude/settings.json", "strict": True}], "projects": [
            {"id": name, "tier": tier, "mode": "enforce", "roots": [{"path": f"/srv/{name}", "kind": "repo"}]}
            for name, tier in (("app", "governed"), ("notes", "light"), ("toys", "free"))]}, home="/srv/me")
        everywhere = {("bypass", "/tmp"), ("bypass", "/srv/app"), ("bypass", "/srv/notes"), ("mention", "/srv/me/.claude/settings.json")}
        for broken in ("run", "_simple", "_open_up", "_follow"):
            with self.subTest(broken=broken), mock.patch.object(_Shell, broken, side_effect=KeyError("no such thing")):
                self.assertLessEqual(everywhere, self.seen("ls", "/tmp"))
                self.assertEqual(self.unread("ls", "/tmp"), f"{_UNREADABLE} (KeyError)")
        with mock.patch("nyxus_board.writegate_engine.collect_touches", side_effect=IndexError("words")):
            self.assertLessEqual(everywhere, self.seen("ls", "/tmp"))
        deep = "rm /srv/app/secrets/k"
        for _ in range(9):
            deep = f"echo $({deep})"
        for command, why in (("rm secrets/k\necho 'oops", _UNCLOSED), ('cd /srv/app && rm k\necho "', _UNCLOSED), (deep, _TOO_DEEP),
                             ("bash -c \"rm k\necho 'oops\"", _UNCLOSED), ('echo "$(rm k\necho \')"', _UNCLOSED)):
            with self.subTest(command=command):
                self.assertEqual(self.unread(command, "/tmp"), why)
                self.assertLessEqual(everywhere, self.seen(command, "/tmp"))
        self.assertEqual({t.root.tier for t in self.touches("echo '", "/srv/toys") if t.path == "/srv/toys"}, {"free"})

    def test_quotes_that_only_look_unclosed(self) -> None:
        """All of this is valid shell. It is read to the end, and so is what follows it."""
        modern = subprocess.run(["bash", "-c", "((BASH_VERSINFO[0] >= 5))"]).returncode == 0      # macOS ships 3.2, which trips itself
        for command in (
            "git commit -m \"$(cat <<'EOF'\nit's done, don't (really\nEOF\n)\"", "x=$(cat <<E\nit's\nE)", 'echo "$(grep -c case notes.txt)"',
            'x=$(case $1 in a) echo "it\'s";; b|c) :;; esac; case y in (y) echo b;; esac)', "x=$(echo hi # it's a note\n)",
            "x=$(if true; then case a in a) echo ')';; esac; fi)", "x=$(echo $'it\\'s')", "echo it\\'s $'don\\'t' \"it's\"", "((1<<x))",
            "timeout 20 grep -rnE 'x[\"'\"'\"' ,]+y' .", "timeout 5 grep 'sh -c \"it' docs", "nice grep \"it's a\" notes",
            "echo \"${x:-$(echo \"it's\")}\"", "cat <<'A B'\nplain\nA B", "echo done \\", "cat <<< \"it's\"", "echo \"a\\\"b\" 'c\"d'",
        ):
            with self.subTest(command=command):
                if modern:
                    self.assertEqual(subprocess.run(["bash", "-n", "-c", command], capture_output=True).returncode, 0)
                self.assertEqual(self.unread(command), "")
                self.assertIn(("delete", "/srv/app/notes"), self.seen(command + '\necho "$(rm notes)"'))

    def test_the_readers_own_marks_cannot_be_typed(self) -> None:
        for command in ("echo '\ue0009\ue001'", "echo \ue0000\ue001", 'echo "$(echo \ue0000\ue001 \ue0000\ue001)"', "\ue0000\ue001 $(ls)"):
            with self.subTest(command=ascii(command)):
                self.assertEqual(self.unread(command), "")
                self.assertIn("root", {kind for kind, _ in self.seen(command + "; echo $(sudo id)")})

    def test_no_command_keeps_the_hook_busy(self) -> None:
        """An agent program stops a hook after 5 seconds, and most of them then let the call through."""
        for text in (ENDLESS, "$(case x in " + ")" * 90000, "env " * 900 + "rm x", "xargs " * 900 + "rm x", "cd a; " * 15000,
                     "rm " + "a " * 60000, "`` " * 40000, "<<A " * 25000 + "\n", "cat " + "<<a <<b <<c\n" * 8000,
                     "find " + "a " * 3000 + "| xargs -I{} rm " + "{} " * 3000, "env " * 8 + "$(env env env $(echo " + "w " * 50000 + "))",
                     f"echo '{LONG_WORD}'", "cat <<\\E\n" + "cd a; " * 7000 + "\nE", "cat <<\\E\n" + "xargs " * 7000 + "\nE",
                     "echo '" + ">" * 40000 + "\n'", "echo '\U0001f600" + "x" * 300000 + "'", "{ " * 60000,
                     "cd " + "a/" * 66 + "; rm " + "x " * 30000):
            with self.subTest(text=text[:40]):
                start = time.monotonic()
                self.assertIn(self.unread("sudo id; " + text), (_TOO_LONG, _TOO_DEEP, ""))
                self.assertLess(time.monotonic() - start, 3.0)
        self.assertEqual(self.unread(ENDLESS), _TOO_LONG)
        script = "test -f a && echo yes || touch b\n" * 1500
        for text in (f"bash -c '{script}'", f"timeout 60 bash -c '{script}'", f"bash <<'E'\n{script}E", "cat > f <<'E'\n" + "it's\n" * 20000 + "E",
                     "cat > f <<E\n" + "it's $(date)\n" * 5000 + "E", "python3 -c '" + "x = 1\n" * 12000 + "'", "git add " + "src/file.py " * 4000):
            with self.subTest(text=text[:40]):
                self.assertEqual(self.unread(text), "", "long, but ordinary")

    def test_random_commands_never_break_the_reader(self) -> None:
        words = ("find . -exec -ok -execdir + \\; ; | && & xargs -I -I{} -n env -S bash -c sh -s <<< <<E <<'E' $( ) ( ` ' \" # echo sudo rm {} a "
                 "function coproc x=1 <( >( $' \\ $(( )) case in a) ;; esac stdbuf timeout 5 -x fd git push < > 2> eval trap - -- { } ${x $# "
                 "\ue0000\ue001 \ue00099\ue001 \ue000 \x00 \ud800 cd /tmp secrets/k ~").split(" ") + ["\n", "\nE\n", "\t"]
        rng = random.Random(215)
        for _ in range(4000):
            command = rng.choice(("", " ")).join(rng.choice(words) for _ in range(rng.randint(1, rng.choice((6, 14, 40)))))
            why = self.unread(command)
            self.assertFalse(why.startswith(_UNREADABLE), f"{why}: {command!a}")
            if not why:
                old = collect_touches({"tool_name": "Bash", "cwd": "/srv/app", "tool_input": {"command": command}}, self.gmap)
                self.assertLessEqual({(t.kind, t.git_class or t.path) for t in old}, self.seen(command), ascii(command))
        self.assertEqual(_MARK_CHARS.sub("", "\ue0001\ue001"), "1")


class EnforcedByTheBoard(unittest.TestCase):
    """The decision, and what of it a real hook call reaches."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.repo = self.root / "app"
        self.repo.mkdir()
        for folder in (".claude", ".claude-work", ".codex", ".gemini/config", ".grok/hooks", ".config/nyxus-board-32"):
            (self.home / folder).mkdir(parents=True)
        env = {"HOME": str(self.home)}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("XDG_CONFIG_HOME", "NYXUS_BOARD32_POCKET"):
            os.environ.pop(name, None)
        self.cfg = resolve_config(home_dir=self.root / "ctrl", auto_start_daemon=False)
        self.cfg.ensure_dirs()
        self.engine = ControlPlaneEngine(self.cfg.db_path)
        self.addCleanup(self.engine.close)
        self.engine.create_project(project_id="app", name="app", repo_path=str(self.repo))
        self.engine.set_gate_policy(project_id="app", mode="enforce", owner_tty=True)
        self.engine.session_start(hook={"session_id": "s1", "cwd": str(self.repo)}, caller_pid=os.getpid())

    def hook(self, tool: str, cwd: Path | None = None, **given) -> dict:
        return {"session_id": "s1", "tool_name": tool, "cwd": str(cwd or self.repo), "tool_input": given}

    def owned(self) -> list[Path]:
        h = self.home
        return [h / ".claude/settings.json", h / ".claude/settings.local.json", h / ".claude-work/settings.json",
                h / ".codex/hooks.json", h / ".codex/config.toml", h / ".gemini/settings.json",
                h / ".gemini/config/hooks.json", h / ".grok/hooks/nyx-board-gate.json",
                h / ".config/nyxus-board-32/pocket.json", h / ".config/nyxus-board-32/locked-words.list",
                h / ".config/nyxus-board/locked-paths.list"]

    def test_hidden_commands_are_denied(self) -> None:
        for command, rule in (('echo "$(sudo id)"', "ROOT"), ("# look\nsudo id", "ROOT"),
                              ("find . -exec sudo rm {} \\;", "ROOT"), ("echo `git push`", None),
                              ("echo \"$(git commit --no-verify -m x)\"", "HOOK_BYPASS"), ("find . -exec rm {} +", None)):
            with self.subTest(command=command):
                out = self.engine.gate_check(hook=self.hook("Bash", command=command), caller_pid=os.getpid())
                self.assertEqual(out["action"], "deny", out)
                if rule:
                    self.assertEqual(out["rule"], rule)
        out = self.engine.gate_check(hook=self.hook("Bash", command="echo 'sudo id'; ls"), caller_pid=os.getpid())
        self.assertEqual(out["action"], "allow")

    def serve(self) -> None:
        daemon = ControlPlaneDaemon(self.cfg, engine=self.engine, janitor_interval_seconds=0)
        thread = threading.Thread(target=daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        for step in (daemon.server_close, lambda: thread.join(3), daemon.shutdown):
            self.addCleanup(step)

    def test_no_agent_edits_another_agents_hooks_or_pockets_pin(self) -> None:
        self.serve()
        outside = self.root / "elsewhere"
        outside.mkdir()
        for path in self.owned():
            for hook in (self.hook("Write", outside, file_path=str(path)), self.hook("Edit", file_path=str(path)),
                         self.hook("Bash", outside, command=f"echo x > {path}"),
                         self.hook("Bash", command=f"cp /tmp/x '{path}'"),
                         self.hook("Bash", outside, command=f"python3 rewrite.py {path}")):
                with self.subTest(path=path.name, hook=hook["tool_name"], given=hook["tool_input"]):
                    code, why = check_hook(hook, self.cfg)          # the program agents really run
                    self.assertEqual(code, 2)
                    self.assertIn("enforcement", why)
            self.assertEqual(check_hook(self.hook("Bash", command=f"cat {path}"), self.cfg)[0], 0, "reading is fine")
        for name in (".codex/notes.md", ".gemini/GEMINI.md", ".config/nyxus-board-32/scenes/rain.py"):
            self.assertEqual(check_hook(self.hook("Write", outside, file_path=str(self.home / name)), self.cfg)[0], 0)

    def test_pocket_kept_elsewhere_is_protected_there(self) -> None:
        with mock.patch.dict(os.environ, {"NYXUS_BOARD32_POCKET": str(self.root / "p.json"), "XDG_CONFIG_HOME": str(self.root / "cfg")}):
            paths = {p["path"] for p in self.engine._gate_protected()}
        self.assertLessEqual({str(self.root / "p.json"), str(self.root / "cfg/nyxus-board-32/locked-words.list")}, paths)

    def gate(self, command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        """The program an agent runs before every command, as its own process."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("NYX_BOARD_")}
        return subprocess.run([GATE_BIN, "check"], env={**env, "NYX_BOARD_HOME": str(self.root / "ctrl")}, capture_output=True,
                              text=True, timeout=30, input=json.dumps(self.hook("Bash", cwd, command=command)))

    def test_the_live_hook_refuses_hidden_commands(self) -> None:
        self.serve()
        for command in HIDDEN:
            with self.subTest(command=command):
                self.assertEqual(check_hook(self.hook("Bash", command=command), self.cfg)[0], 2)
        for command in HARMLESS:
            with self.subTest(command=command):
                self.assertEqual(check_hook(self.hook("Bash", command=command), self.cfg), (0, ""))
        refused = self.gate(HIDDEN[0], self.repo)
        self.assertEqual((refused.returncode, refused.stdout), (2, ""), refused.stderr)
        self.assertIn("Rule 7", refused.stderr)
        self.assertEqual(self.gate(HARMLESS[0], self.repo).returncode, 0)

    def test_hidden_commands_are_held_with_the_board_down(self) -> None:
        for command in HIDDEN:
            with self.subTest(command=command):
                code, why = check_hook(self.hook("Bash", command=command), self.cfg)
                self.assertEqual(code, 2)
                self.assertIn("the board is unreachable", why)
        for command in HARMLESS:
            self.assertEqual(check_hook(self.hook("Bash", command=command), self.cfg), (0, ""), command)
        self.engine.set_gate_policy(project_id="app", tier="light", owner_tty=True)
        self.assertEqual(check_hook(self.hook("Bash", command="rm notes"), self.cfg), (0, ""), "a light project is left open")
        self.assertEqual(check_hook(self.hook("Bash", command="rm notes\necho 'oops"), self.cfg)[0], 2, "but nothing is let through unread")

    def test_no_ending_opens_a_lock_in_a_light_project(self) -> None:
        """VER-0215, through the real program: the board broke on the ending, and the hook then let the call through."""
        notes = self.root / "notes"
        notes.mkdir()
        self.engine.set_gate_policy(project_id="app", mode="off", owner_tty=True)
        self.engine.create_project(project_id="notes", name="notes", repo_path=str(notes), tier="light",
                                   default_locks=[{"zone": "SECRETS", "pattern": "secrets/**", "reason": "keys"}])
        self.engine.set_gate_policy(project_id="notes", mode="enforce", owner_tty=True)
        self.serve()
        for command, why in (
            ("echo y > secrets/k; echo -exec", "[LOCK: SECRETS]"), ("rm secrets/k; true -ok", "[LOCK: SECRETS]"),
            ("rm secrets/k; find . -exec \\;", "[LOCK: SECRETS]"), ("rm secrets/k; " + ENDLESS, "[LOCK: SECRETS]"),
            (ENDLESS + "; rm secrets/k", "[LOCK: SECRETS]"), (ENDLESS + '; echo "$(rm secrets/k)"', _TOO_LONG),
            (f"rm secrets/k; echo '{LONG_WORD}'", _TOO_LONG), ("rm secrets/k\necho 'oops", _UNCLOSED),
        ):
            with self.subTest(command=command[:40]):
                out = self.gate(command, notes)
                self.assertEqual(out.returncode, 2, out.stderr)
                self.assertIn(why, out.stderr)
        self.assertEqual(self.gate("rm notes.txt; true -ok", notes).returncode, 0, "nothing locked is touched")
        self.assertFalse((self.root / "ctrl" / "gate-errors.log").exists(), "and nothing broke on the way")


if __name__ == "__main__":
    unittest.main()
