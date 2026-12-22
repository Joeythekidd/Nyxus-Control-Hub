#!/usr/bin/env python3
"""Cockpit v2, proven against a temporary board. Never the live one.

    python3 tests/test_cockpit_v2.py [-v]

Every test runs inside tests/cockpit_env.World: a throwaway nyxus-board
(its own SQLite database and daemon under a temp folder), a made-up vault,
private XDG folders, and stand-ins for hyprctl / gh / notify-send. The
first test asserts that isolation before anything else is trusted.

The cockpit asks the same `nyx-board` the temporary board runs on: the
engine bundled in this repo. What another copy on PATH can or cannot do
never decides a result here.

Nothing is silenced: a failing child process's stderr is part of the
failure message.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from cockpit_env import ROOT, World, WorldProxy, git, put  # noqa: E402
from fakeboard import CLI  # noqa: E402

W = WorldProxy()

from nyxus_board32 import actions, agents, gitstat, notify, projects as P, sheets, theme as T, usage as U  # noqa: E402
from nyxus_board32 import watchdog  # noqa: E402
from nyxus_board32.board import Board, BoardError, db_files, query  # noqa: E402
from nyxus_board32.canvas import Canvas  # noqa: E402
from nyxus_board32.cockpit import Cockpit, deck  # noqa: E402
from nyxus_board32.term import Mouse  # noqa: E402

COLS, ROWS = 200, 52
LIVE = os.path.realpath(os.path.expanduser("~/.nyxus/control"))


def setUpModule() -> None:
    W.open({"NYXUS_BOARD32_CLI": CLI})


def tearDownModule() -> None:
    W.close()


def wait(cond, secs: float = 15.0, step: float = 0.05):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        v = cond()
        if v:
            return v
        time.sleep(step)
    return cond()


class Rig:
    """A cockpit with no terminal: same code path as the board, drawn into a canvas."""

    def __init__(self, project: str = "alpha"):
        self.args = argparse.Namespace(project=project, role="", view="mission")
        self.board = Board(project)
        self.canvas = Canvas(COLS, ROWS, T.OBSIDIAN)
        self.board.start()
        self.ck = Cockpit(self)
        self.ck.start()
        self.sync(lambda: self.board.snap.get("ok") and self.board.snap.get("tasks") is not None and self.ck.projects)

    def sync(self, cond=lambda: True, secs: float = 15.0):
        def step():
            self.ck._sync(time.time())
            return cond()
        return wait(step, secs)

    def screen(self) -> str:
        self.ck.dirty = True
        self.ck.draw(self.canvas.view(), COLS, ROWS, time.time())
        c = self.canvas.cells
        return "\n".join("".join(cell[0] for cell in c[y * COLS:(y + 1) * COLS]).rstrip() for y in range(ROWS))

    def keys(self, *keys: str) -> None:
        self.ck.handle(list(keys), time.time())

    def type(self, text: str) -> None:
        self.ck.handle(list(text), time.time())

    def find(self, needle: str) -> tuple[int, int]:
        for y, line in enumerate(self.screen().split("\n")):
            x = line.find(needle)
            if x >= 0:
                return x, y
        raise AssertionError(f"{needle!r} is not on screen:\n{self.screen()}")

    def click(self, needle: str, dx: int = 1, double: bool = False) -> None:
        x, y = self.find(needle)
        for _ in range(2 if double else 1):
            self.ck.handle([Mouse("press", x + dx, y, 0, False, False, False)], time.time())
        if not double:
            self.ck._last_click = (None, 0.0)

    def open_project(self, name: str) -> None:
        p = next(p for p in self.ck.projects if p.name == name)
        self.ck._activate(p)
        want = p.board_id or p.name
        self.sync(lambda: self.board.snap.get("project_id") == want and self.board.snap.get("fetched"))

    def owner_sheet(self, code: str | None = None, cancel_at_code: bool = False) -> sheets.OwnerSheet:
        """Play the Owner: confirm, read the board's code off the sheet, type it."""
        sh = self.ck.sheet
        assert isinstance(sh, sheets.OwnerSheet), f"expected an Owner sheet, got {type(sh).__name__}"
        self.keys("\r")
        wait(lambda: sh.tick(self.ck) or sh.run.state in ("need_code", "done"))
        wait(lambda: (sh.tick(self.ck), sh.run.state in ("need_code", "done"))[1])
        if sh.run.state == "need_code":
            if cancel_at_code:
                self.keys("\x1b")
                return sh
            self.type(sh.run.code if code is None else code)
            self.keys("\r")
            wait(lambda: (sh.tick(self.ck), sh.run.state == "done")[1])
        return sh

    def close(self) -> None:
        self.ck.stop()
        self.board.stop()


def feed(project: str = "alpha") -> list[dict]:
    return W.fb.cli("feed", "--project", project, "--limit", "200")


class T00_Isolation(unittest.TestCase):
    def test_everything_points_at_the_temporary_world(self) -> None:
        for path in db_files():
            self.assertTrue(os.path.realpath(path).startswith(W.tmp), path)
            self.assertFalse(os.path.realpath(path).startswith(LIVE), "the live board.db would be watched")
        info = query("daemon", "status")
        self.assertTrue(os.path.realpath(info["db_path"]).startswith(W.tmp), info)
        self.assertTrue(P.vault_root().startswith(W.tmp))
        for d in (P.state_dir(), P.config_dir(), P.runtime_dir(), U._roots()["claude"]):
            self.assertTrue(d.startswith(W.tmp), d)

    def test_only_read_only_queries_are_allowed(self) -> None:
        for verb in (("post",), ("ticket", "take"), ("claim-head",), ("owner", "unlock"), ("land",), ("heartbeat",)):
            with self.assertRaises(BoardError):
                query(*verb)


class T10_Projects(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rig = Rig()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rig.close()

    def test_sidebar_lists_vault_with_badges(self) -> None:
        r = self.rig
        r.open_project("alpha")
        names = [p.name for p in r.ck.projects]
        self.assertLessEqual({"alpha", "beta", "gamma", "vault-secret"}, set(names))
        by = {p.name: p for p in r.ck.projects}
        self.assertEqual((by["alpha"].tier, by["beta"].tier, by["gamma"].tier), ("GOV", "GOV", "LOCAL"))
        self.assertEqual(by["alpha"].sandbox, "jail")
        self.assertTrue(by["vault-secret"].locked)
        s = r.screen()
        self.assertIn("[+ New Project]", s)
        self.assertIn("JAIL GOV", s)
        self.assertIn("JAIL LOCAL", s)
        self.assertIn("LOCKED", s)

    def test_switching_projects_refreshes_every_panel(self) -> None:
        r = self.rig
        r.open_project("alpha")
        a = r.screen()
        for needle in ("Alpha Project", "builder-fable-1", "Alpha theme polish", "alpha status note number 30",
                       "head-test-1", "1 of 4 tasks landed"):
            self.assertIn(needle, a)
        self.assertNotIn("Beta", a.replace("beta", ""))
        r.click("  beta", 3)
        r.sync(lambda: r.board.snap.get("project_id") == "beta" and r.board.snap.get("tasks"))
        b = r.screen()
        for needle in ("Beta Project", "builder-opus-9", "Beta only task", "Beta builder says hello from beta",
                       "head-test-2", "0 of 1 tasks landed"):
            self.assertIn(needle, b)
        for gone in ("builder-fable-1", "Alpha theme polish", "alpha status note", "head-test-1", "of 4 tasks"):
            self.assertNotIn(gone, b, f"{gone!r} from the previous project is still on screen")
        r.ck.command("deck")
        d = r.screen()
        self.assertIn("Beta only task", d)
        self.assertNotIn("Alpha", d)
        r.ck.command("deck")
        r.open_project("gamma")
        g = r.screen()
        self.assertIn("not registered on the nyxus-board", g)
        for gone in ("builder-opus-9", "Beta only task", "head-test-2"):
            self.assertNotIn(gone, g)
        r.open_project("alpha")
        self.assertIn("builder-fable-1", r.screen())

    def test_pins_sort_first_and_persist(self) -> None:
        r = self.rig
        r.ck.side_cur = next(i for i, p in enumerate(r.ck.projects) if p.name == "gamma")
        r.ck.command("pin")
        r.sync()
        self.assertEqual(r.ck.projects[0].name, "gamma")
        with open(os.environ["NYXUS_BOARD32_LIBRARY_STATE"]) as f:
            self.assertTrue(json.load(f)["projects"][os.path.join(W.vault, "gamma")]["pinned"])
        r.ck.side_cur = 0
        r.ck.command("pin")
        r.sync()

    def test_sandbox_toggle_asks_first_and_writes_private_policy(self) -> None:
        r = self.rig
        r.open_project("gamma")
        r.keys("S")
        self.assertIsInstance(r.ck.sheet, sheets.SandboxSheet)
        self.assertIn("JAIL to HOST", r.screen())
        r.keys("\x1b")
        self.assertFalse(os.path.exists(P.policy_path()), "Esc must not write the policy")
        r.keys("S", "\r")
        r.sync()
        self.assertEqual(next(p for p in r.ck.projects if p.name == "gamma").sandbox, "host")
        self.assertEqual(stat.S_IMODE(os.stat(P.policy_path()).st_mode), 0o600)
        self.assertIn("HOST LOCAL", r.screen())
        r.keys("S", "\r")
        r.sync()
        self.assertEqual(next(p for p in r.ck.projects if p.name == "gamma").sandbox, "jail")

    def test_new_project_never_overwrites_and_gh_needs_a_second_yes(self) -> None:
        r = self.rig
        r.keys("\x0e")
        self.assertIsInstance(r.ck.sheet, sheets.NewProjectSheet)
        r.type("alpha")
        r.keys("\r")
        self.assertIn("taken", r.screen())
        self.assertIsNone(r.ck.sheet.job)
        r.keys("\x15")
        r.type("vault-secret-two")
        r.keys("\r")
        self.assertIn("reserved", r.screen())
        r.keys("\x15")
        r.type("delta")
        r.keys("\t", "\t", "\t", " ")          # GitHub: yes (git init stays on, board: none)
        r.keys("\r")
        sh = r.ck.sheet
        wait(lambda: sh.job and sh.job.done)
        sh.tick(r.ck)
        path = os.path.join(W.vault, "delta")
        self.assertTrue(os.path.isdir(os.path.join(path, ".git")))
        self.assertIsInstance(r.ck.sheet, sheets.ConfirmSheet)
        self.assertIn("PRIVATE", r.screen())
        self.assertNotIn("gh repo create", "\n".join(W.dryrun()), "gh ran before the second confirmation")
        r.keys("\x1b")                           # decline: nothing is created on GitHub
        self.assertNotIn("gh repo create", "\n".join(W.dryrun()))
        r.keys("\x1b")
        # and once more, this time saying yes
        r.keys("\x0e")
        r.type("epsilon")
        r.keys("\t", "\t", "\t", " ", "\r")
        sh = r.ck.sheet
        wait(lambda: sh.job and sh.job.done)
        sh.tick(r.ck)
        r.keys("\r")
        wait(lambda: sh.gh_job and sh.gh_job.done)
        self.assertIn(f"gh repo create epsilon --private --source {os.path.join(W.vault, 'epsilon')} --remote origin",
                      "\n".join(W.dryrun()))
        self.assertNotIn("push", "\n".join(l for l in W.dryrun() if l.startswith("gh")))
        r.keys("\x1b")

    def test_new_project_can_register_on_the_board(self) -> None:
        job = actions.Job(actions.create_project, "zeta", True, "governed", None)
        wait(lambda: job.done)
        self.assertTrue(job.ok, job.steps)
        self.assertIn("zeta", [p["id"] for p in query("project", "list")])
        again = actions.Job(actions.create_project, "zeta", True, "", None)
        wait(lambda: again.done)
        self.assertFalse(again.ok)


class T20_Messages(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rig = Rig()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rig.close()

    def setUp(self) -> None:
        self.rig.ck.sheet = None
        self.rig.ck.composing = False
        self.rig.open_project("alpha")

    def test_owner_message_via_composer_is_stored_by_the_board(self) -> None:
        r = self.rig
        before = len(feed())
        r.click("[Type message")
        self.assertTrue(r.ck.composing)
        r.type("please prioritise the parser rewrite")
        self.assertIn("please prioritise the parser rewrite", r.screen())
        r.keys("\r")
        s = r.screen()
        self.assertIn("This runs, exactly:", s)
        self.assertIn("nyx-board post --project alpha --role owner --agent-id owner --channel owner", s)
        self.assertEqual(len(feed()), before, "nothing may be posted before the Owner confirms")
        sh = r.owner_sheet()
        self.assertTrue(sh.run.ok, sh.run.error)
        mine = [m for m in feed() if m["author_role"] == "owner"]
        self.assertEqual(mine[-1]["body"], "@head please prioritise the parser rewrite")
        self.assertEqual((mine[-1]["channel"], mine[-1]["author_id"]), ("owner", "owner"))
        r.keys("\r")
        r.sync(lambda: any("please prioritise" in m["body"] for m in r.board.snap["feed"]))
        self.assertIn("please prioritise the parser rewrite", r.screen())

    def test_target_and_channel_are_chosen_in_the_composer(self) -> None:
        r = self.rig
        r.click("[fable]")
        self.assertEqual(r.ck.tab, "agent:builder-fable-1")
        s = r.screen()
        self.assertIn("ticket TK-", s)
        self.assertIn("worktree", s)
        self.assertNotIn("alpha status note", s, "an agent tab shows only that agent's thread")
        self.assertIn("palette half done", s)
        r.keys("M")
        self.assertEqual(r.ck.targets()[r.ck.target], "@builder-fable-1")
        r.keys("backtab")                         # channel: owner → board
        r.type("how is the palette going?")
        r.keys("\r")
        sh = r.owner_sheet()
        self.assertTrue(sh.run.ok, sh.run.error)
        got = max((m for m in feed() if m["author_role"] == "owner"), key=lambda m: m["id"])
        self.assertEqual((got["body"], got["channel"], got["task_id"]),
                         ("@builder-fable-1 how is the palette going?", "board", W.ids["building"]))
        r.keys("\r")

    def test_wrong_code_or_cancel_posts_nothing(self) -> None:
        r = self.rig
        before = len(feed())
        r.keys("M")
        r.type("this must never arrive")
        r.keys("\r")
        sh = r.owner_sheet(code="ZZZZ")
        self.assertFalse(sh.run.ok)
        r.keys("\x1b")
        r.keys("M")
        r.keys("\x15")
        r.type("neither must this")
        r.keys("\r")
        r.owner_sheet(cancel_at_code=True)
        time.sleep(0.3)
        self.assertEqual(len(feed()), before)
        self.assertFalse(any("never arrive" in m["body"] or "neither must" in m["body"] for m in feed()))

    def test_the_cockpit_never_answers_the_owner_check_itself(self) -> None:
        run = actions.OwnerRun(actions.post_args("alpha", "owner", "unattended"), "post").start()
        wait(lambda: run.poll() == "need_code")
        self.assertEqual(run.state, "need_code")
        time.sleep(1.0)
        self.assertEqual(run.poll(), "need_code", "an Owner command went through with nobody typing the code")
        run.cancel()
        self.assertFalse(any(m["body"] == "unattended" for m in feed()))
        # and the plain, non-terminal path is refused by the board itself
        p = subprocess.run([W.fb.cli_path, "post", "--project", "alpha", "--role", "owner", "--agent-id", "owner", "x"],
                           env=W.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("OWNER_TTY_REQUIRED", p.stderr)

    def test_tabs_scroll_and_expand(self) -> None:
        r = self.rig
        r.click("[All Board]")
        long = "LONGMSG " + "word " * 120 + "THE-END"
        W.fb.post("alpha", "head", "head-test-1", long)
        r.board.refresh()
        r.sync(lambda: any(m["body"].startswith("LONGMSG") for m in r.board.snap["feed"]))
        s = r.screen()
        self.assertIn("LONGMSG", s)
        self.assertNotIn("THE-END", s)
        r.click("LONGMSG")
        self.assertIn("THE-END", r.screen())
        r.click("LONGMSG")
        self.assertNotIn("THE-END", r.screen())
        self.assertNotIn("status note number 1:", r.screen())
        x, y = r.find("LONGMSG")
        for _ in range(30):
            r.ck.handle([Mouse("wheel_up", x, y, 0, False, False, False)], time.time())
        s = r.screen()
        self.assertIn("status note number 1:", s)
        self.assertIn("newer", s)
        r.keys("end")
        self.assertIn("LONGMSG", r.screen())
        r.keys("pgup")
        self.assertGreater(r.ck.scroll["all"], 0)
        r.keys("end", "\t")
        self.assertEqual(r.ck.tab, "head")
        r.keys("backtab")
        self.assertEqual(r.ck.tab, "all")
        self.assertRegex(r.screen(), r"\d{1,2}:\d\d (AM|PM)  head-test-1")

    def test_agent_click_opens_console_and_double_click_jumps(self) -> None:
        r = self.rig
        r.click("● builder-fable-1", 3)
        self.assertEqual(r.ck.tab, "agent:builder-fable-1")
        # a launched session makes the row jumpable
        put(agents.session_path("alpha", "fable"), json.dumps({
            "project": "alpha", "role": "fable", "dir": os.path.join(W.vault, "alpha"), "sandbox": "jail",
            "profile": "claude", "kind": "claude", "pid": os.getpid(), "started": time.time(), "ended": None, "rc": None}))
        put(W.clients, json.dumps([{"address": "0xabc", "title": "NYXUS-AGENT:alpha:fable", "class": "x"}]))
        r.ck.tracker.poke()
        r.sync(lambda: r.ck.tracker.running("alpha", "fable") and r.ck.tracker.window("alpha", "fable"))
        r.sync()
        s = r.screen()
        self.assertIn("JAIL", s)
        r.click("● builder-fable-1", 3, double=True)
        self.assertIn("hyprctl dispatch focuswindow address:0xabc", "\n".join(W.dryrun()))
        r.keys("J")
        self.assertEqual("\n".join(W.dryrun()).count("focuswindow address:0xabc"), 2)

    def test_launch_drawer_builds_jailed_commands_and_refuses_locked(self) -> None:
        r = self.rig
        r.click("[+ Launch Agent]")
        self.assertIsInstance(r.ck.sheet, sheets.LaunchSheet)
        s = r.screen()
        for needle in ("Fable 5.2", "Opus 5.5", "Sonnet Verifier", "Antigravity", "Codex", "Gemini CLI", "Grok",
                       "Terminal", "Files", "Open on GitHub", "JAIL"):
            self.assertIn(needle, s)
        r.keys("\x1b")
        alpha = next(p for p in r.ck.projects if p.name == "alpha")
        plan = agents.plan(agents.BY_KEY["opus"], alpha, second=True)
        if plan.ok:
            self.assertEqual(plan.sandbox, "jail")
            self.assertIn("--title=NYXUS-AGENT:alpha:opus-2", plan.command)
            self.assertIn("nyxus-agent-run", plan.command)
            self.assertEqual(plan.profile, "claude-ultra")
            self.assertEqual(plan.agent[:3], ["claude-ultra", "--model", "claude-opus-5-5"])
            self.assertIn("board_boot(project_id='alpha')", plan.agent[-1])
        res = agents.plan(agents.BY_KEY["codex"], alpha, resume=True)
        if res.ok:
            self.assertEqual(res.agent, ["codex", "resume", "--last"])
        locked = next(p for p in r.ck.projects if p.name == "vault-secret")
        for e in agents.CATALOG:
            pl = agents.plan(e, locked)
            if e.key in ("terminal", "files"):
                continue
            self.assertFalse(pl.ok, f"{e.key} is offered in a locked folder")
            self.assertEqual(pl.command, "")
        term = agents.plan(agents.BY_KEY["terminal"], locked)
        self.assertNotIn("nyxus-agent", term.command)


class T30_OwnerActions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rig = Rig()
        fb, a = W.fb, os.path.join(W.vault, "alpha")
        cls.held = fb.task("alpha", "Alpha held specialist task", specialist="fable", tier="flagship")
        fb.strike(cls.held, a + "/wt-h", ("builder-fable-3", "claude-fable-5-2"), ("verifier-sonnet-3", "claude-sonnet-5-5"),
                  specialist="fable")
        fb.strike(cls.held, a + "/wt-h", ("builder-fable-4", "claude-fable-5-2"), ("verifier-sonnet-4", "claude-sonnet-5-5"),
                  specialist="fable")
        cls.script = fb.write_root_script(os.path.join(W.tmp, "ROOT-fix.sh"), "marker-1")
        cls.root = fb.stage_root("alpha", cls.script, "builder-fable-1", "Fix the widget service", W.ids["building"])
        fb.post("alpha", "builder", "builder-fable-1",
                "Need an unlock token for ZONE:FABLE and quickshell/Theme.qml to finish, @owner please.", "alert",
                W.ids["building"])
        cls.rig.board.refresh()
        cls.rig.sync(lambda: len(cls.rig.ck.oq) >= 3)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rig.close()

    def setUp(self) -> None:
        self.rig.ck.sheet = None

    def test_1_banner_and_queue_show_what_waits_on_the_owner(self) -> None:
        r = self.rig
        s = r.screen()
        self.assertIn("NEEDS OWNER (", s)
        self.assertIn(f"{self.held} is held for you", s)
        self.assertIn(f"{self.root['id']} staged", s)
        self.assertIn("builder-fable-1 is asking you", s)
        kinds = sorted(o["kind"] for o in r.ck.oq)
        self.assertEqual(kinds, ["root", "token", "unhold"])
        self.assertTrue(r.ck.pulses, "the banner should pulse")
        r.ck.command("deck")
        d = r.screen()
        self.assertIn("NEEDS OWNER", d)
        self.assertIn(f"{self.held} held", d)
        r.ck.command("deck")

    def test_2_root_script_is_shown_with_hash_and_never_run(self) -> None:
        r = self.rig
        r.click(f"{self.root['id']} staged", 0)
        self.assertIsInstance(r.ck.sheet, sheets.RootSheet)
        s = r.screen()
        self.assertIn(self.script, s)
        self.assertIn(self.root["sha256"], s)
        self.assertIn("SHA-256 MATCHES", s)
        self.assertIn("DRY-RUN ok marker-1", s)
        r.keys("c")
        self.assertIn("Copied: sudo", r.screen())
        r.keys("d")
        launched = "\n".join(W.dryrun())
        self.assertIn("nyxus-root-run --sha256 " + self.root["sha256"], launched)
        self.assertNotIn("--offer-apply", launched)
        self.assertFalse(any(l.startswith("sudo") for l in W.dryrun()), "sudo must never be run by the board")
        # tamper with the file: the sheet must say so and withdraw the run buttons
        with open(self.script, "a") as f:
            f.write("# changed after staging\n")
        r.keys("\x1b")
        r.click(f"{self.root['id']} staged", 0)
        s = r.screen()
        self.assertIn("DOES NOT MATCH", s)
        self.assertNotIn("[R] Run in terminal", s)
        n = len(W.dryrun())
        r.keys("r", "d")
        self.assertEqual(len(W.dryrun()), n, "a script that no longer matches its hash was offered to run")
        r.keys("\x1b")

    def test_3_root_run_helper_verifies_dry_runs_and_needs_the_word(self) -> None:
        script = W.fb.write_root_script(os.path.join(W.tmp, "helper.sh"), "helper")
        import hashlib
        with open(script, "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        fake_sudo = put(os.path.join(W.tmp, "bin", "fake-sudo"), '#!/bin/sh\necho "SUDO-CALLED $*"\nexec "$@"\n', 0o755)
        env = dict(W.env, NYXUS_BOARD32_SUDO=fake_sudo)
        helper = os.path.join(ROOT, "bin", "nyxus-root-run")
        p = subprocess.run([helper, "--sha256", sha, script], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the hashes match", p.stdout)
        self.assertIn("DRY-RUN ok helper", p.stdout)
        self.assertNotIn("SUDO-CALLED", p.stdout)
        p = subprocess.run([helper, "--sha256", sha, "--offer-apply", script], env=env, capture_output=True, text=True, input="yes\n")
        self.assertNotIn("SUDO-CALLED", p.stdout)
        self.assertIn("Cancelled", p.stdout)
        p = subprocess.run([helper, "--sha256", sha, "--offer-apply", script], env=env, capture_output=True, text=True, input="APPLY\n")
        self.assertIn(f"SUDO-CALLED {script} --apply", p.stdout)
        self.assertIn("APPLIED helper", p.stdout)
        p = subprocess.run([helper, "--sha256", "0" * 64, "--offer-apply", script], env=env, capture_output=True, text=True, input="APPLY\n")
        self.assertEqual(p.returncode, 4)
        self.assertIn("REFUSED", p.stderr)
        self.assertNotIn("SUDO-CALLED", p.stdout)
        self.assertNotIn("DRY-RUN", p.stdout)

    def test_4_mint_token_sheet_shows_target_action_ttl_reason(self) -> None:
        r = self.rig
        r.click("builder-fable-1 is asking you", 0)
        self.assertIsInstance(r.ck.sheet, sheets.TokenSheet)
        s = r.screen()
        self.assertIn("ZONE:FABLE, quickshell/Theme.qml", s)
        self.assertIn("unlock_path", s)
        r.keys("\r")
        sh = r.ck.sheet
        self.assertIsInstance(sh, sheets.OwnerSheet)
        s = r.screen()
        for needle in ("Action   unlock_path", "Targets  ZONE:FABLE, quickshell/Theme.qml", "Lives    30m · single use",
                       "Reason   Requested by builder-fable-1",
                       "nyx-board owner unlock --project alpha --action unlock_path --target",
                       "ZONE:FABLE --target quickshell/Theme.qml --task", "--ttl 30m --single-use"):
            self.assertIn(needle, s)
        self.assertEqual(W.fb.cli("owner", "tokens", "--project", "alpha"), [])
        sh = r.owner_sheet()
        self.assertTrue(sh.run.ok, sh.run.error)
        toks = W.fb.cli("owner", "tokens", "--project", "alpha")
        self.assertEqual(len(toks), 1)
        self.assertEqual((toks[0]["action_type"], toks[0]["target_patterns"]), ("unlock_path", ["ZONE:FABLE", "quickshell/Theme.qml"]))
        token = toks[0]["token"]
        self.assertNotIn(token, r.screen(), "the unlock token must never be drawn")
        r.keys("c")
        self.assertIn(f"copy {len(token)} chars", W.dryrun())
        r.keys("\r")
        r.sync(lambda: r.board.snap.get("tokens"))
        self.assertNotIn(token, json.dumps(r.board.snap["tokens"]), "the token string leaked into the snapshot")
        self.assertNotIn(token, r.screen())

    def test_5_unhold_releases_the_task_only_after_the_code(self) -> None:
        r = self.rig
        r.click(f"{self.held} is held for you", 0)
        self.assertIsInstance(r.ck.sheet, sheets.UnholdSheet)
        r.keys("\r")
        self.assertIn("Write a note", r.screen())
        r.type("retry with the second fable builder")
        r.keys("\r")
        self.assertIn(f"nyx-board owner unhold {self.held} --note 'retry with the second fable builder'", r.screen())
        self.assertEqual(W.fb.cli("task", "show", self.held)["state"], "HELD")
        sh = r.owner_sheet()
        self.assertTrue(sh.run.ok, sh.run.error)
        t = W.fb.cli("task", "show", self.held)
        self.assertEqual((t["state"], t["requires_owner_escalation"]), ("QUEUED", False))
        r.keys("\r")
        r.sync(lambda: not any(o["kind"] == "unhold" for o in r.ck.oq))
        self.assertNotIn(f"{self.held} is held", r.screen())


class T40_Alerts(unittest.TestCase):
    """The watcher: each thing said once, to the right party."""

    @classmethod
    def setUpClass(cls) -> None:
        fb = W.fb
        cls.repo = os.path.join(W.vault, "watch")
        fb.project("watch", cls.repo, "Watch Project")
        fb.head("watch", "head-watch-1")
        cls.reader = Board("", fb.cli_path)

    def snap(self) -> dict:
        return self.reader._poll("watch")

    def setUp(self) -> None:
        self.state = os.path.join(W.tmp, f"watch-state-{self._testMethodName}.json")
        self.w = notify.Watcher(notify.load_config(), self.state)
        self.assertEqual(self.w.observe(self.snap(), time.time()), [], "the first look at a project is silent")

    def kinds(self, notices: list, to: str = "owner") -> list[str]:
        return sorted(n["kind"] for n in notices if n["to"] == to)

    def test_owner_mention_alert_channel_and_token_request(self) -> None:
        fb = W.fb
        fb.post("watch", "builder", "builder-opus-1", "@owner which colour do you want?")
        fb.post("watch", "builder", "builder-opus-1", "the build is broken", "alert")
        fb.post("watch", "builder", "builder-opus-1", "I need an unlock token for etc/foo.conf")
        fb.post("watch", "builder", "builder-opus-1", "just a normal progress note")
        got = self.w.observe(self.snap(), time.time())
        mine = [n for n in got if n["to"] == "owner"]
        self.assertEqual(self.kinds(got), ["message", "message", "message"])
        self.assertEqual(sorted(n["level"] for n in mine), ["critical", "warn", "warn"])
        self.assertEqual(self.w.observe(self.snap(), time.time()), [], "said twice")
        again = notify.Watcher(notify.load_config(), self.state)
        self.assertEqual(again.observe(self.snap(), time.time()), [], "said again after a restart")

    def test_needs_owner_root_script_landed_and_failed(self) -> None:
        fb, wt = W.fb, self.repo + "/wt"
        t = fb.task("watch", "Watch specialist", "head-watch-1", specialist="fable", tier="flagship")
        fb.strike(t, wt, ("builder-fable-1", "claude-fable-5-2"), ("verifier-sonnet-1", "claude-sonnet-5-5"), "head-watch-1", "fable")
        got = self.w.observe(self.snap(), time.time())
        self.assertIn("verdict_fail", self.kinds(got))
        self.assertIn("verdict_fail", self.kinds(got, "head"))
        fb.strike(t, wt, ("builder-fable-2", "claude-fable-5-2"), ("verifier-sonnet-2", "claude-sonnet-5-5"), "head-watch-1", "fable")
        script = fb.write_root_script(os.path.join(W.tmp, "watch-root.sh"))
        root = fb.stage_root("watch", script, "builder-fable-2")
        got = self.w.observe(self.snap(), time.time())
        k = self.kinds(got)
        for want in ("needs_owner", "root_staged", "strike2", "verdict_fail"):
            self.assertIn(want, k)
        self.assertEqual(k.count("needs_owner"), 1)
        self.assertIn(root["id"], " ".join(n["title"] for n in got))
        self.assertEqual(self.w.observe(self.snap(), time.time()), [])
        fb.full_cycle("watch", "Watch lands", wt, head=("head-watch-1", "claude-opus-5-5"))
        got = self.w.observe(self.snap(), time.time())
        self.assertIn("landed", self.kinds(got))
        self.assertIn("build_submitted", self.kinds(got, "lane:verifier"))
        self.assertIn("stage1_pass", self.kinds(got, "head"))
        pend = notify.pending_owner(self.snap(), time.time())
        self.assertEqual(sorted(p["kind"] for p in pend if p["kind"] in ("unhold", "root")), ["root", "unhold"])

    def test_stalled_heartbeat_once_per_stall(self) -> None:
        fb = W.fb
        fb.full_cycle("watch", "Watch stalls", self.repo + "/wt2", upto="BUILDING", head=("head-watch-1", "claude-opus-5-5"),
                      builder=("builder-opus-7", "claude-opus-5-5"))
        now = time.time()
        snap = self.snap()
        self.assertEqual(self.kinds(self.w.observe(snap, now)), [], "a fresh ticket is not stalled")
        later = self.w.observe(snap, now + 16 * 60)
        stalled = [n for n in later if n["kind"] == "stalled"]
        self.assertEqual(sorted(n["to"] for n in stalled), ["head", "owner"])
        self.assertIn("builder-opus-7 has been quiet for 16m", stalled[0]["title"] + stalled[1]["title"])
        self.assertEqual([n for n in self.w.observe(snap, now + 17 * 60) if n["kind"] == "stalled"], [], "repeated")
        self.assertEqual([n for n in self.w.observe(snap, now + 40 * 60) if n["kind"] == "stalled"], [], "repeated")

    def test_owner_message_wakes_head_and_agent_and_lease_warning(self) -> None:
        fb = W.fb
        fb.owner_post("watch", "@head please look at the parser")
        fb.owner_post("watch", "@builder-opus-7 stop and report")
        snap = self.snap()
        got = self.w.observe(snap, time.time())
        self.assertEqual(self.kinds(got, "head"), ["owner_message", "owner_message"], "the Head hears everything on the owner channel")
        self.assertEqual(self.kinds(got, "agent:builder-opus-7"), ["owner_message"])
        self.assertEqual(self.kinds(got), [], "the Owner is not notified about their own message")
        lease = [n for n in self.w.observe(snap, snap["head"]["expires"] - 120) if n["kind"] == "lease_low"]
        self.assertEqual(len(lease), 1)
        self.assertEqual(lease[0]["to"], "head")
        self.assertEqual([n for n in self.w.observe(snap, snap["head"]["expires"] - 60) if n["kind"] == "lease_low"], [])

    def test_delivery_rate_limit_quiet_hours_and_wake_spool(self) -> None:
        cfg = notify.load_config()
        cfg["rate"] = {"burst": 2, "per_minute": 1}
        d = notify.Dispatcher(cfg)
        burst = [notify.notice(f"k{i}", "message", "owner", "warn", f"title {i}", "body", project="watch") for i in range(9)]
        d.deliver(burst)
        self.assertLessEqual(len(d.sent), 2, "nine at once must not become nine pop-ups")
        self.assertIn("more on the board", d.sent[-1]["body"])
        self.assertIn("notify [warn]", "\n".join(W.dryrun()))
        # quiet hours hold back everything but critical
        lt = time.localtime()
        cfg2 = notify.load_config()
        cfg2["quiet_hours"] = {"start": f"{(lt.tm_hour - 1) % 24:02d}:00", "end": f"{(lt.tm_hour + 2) % 24:02d}:00"}
        self.assertTrue(notify.is_quiet(cfg2, time.time()))
        q = notify.Dispatcher(cfg2)
        q.deliver([notify.notice("q1", "landed", "owner", "info", "landed"), notify.notice("q2", "message", "owner", "warn", "m"),
                   notify.notice("q3", "needs_owner", "owner", "critical", "held")])
        self.assertEqual([n["key"] for n in q.sent], ["q3"])
        # wake events land in the spool, addressed
        since = time.time_ns()
        d.deliver([notify.notice("wake:x1", "build_submitted", "lane:verifier", "warn", "T-1 entered Stage 1", project="watch"),
                   notify.notice("wake:x2", "owner_message", "head", "warn", "The Owner wrote to the Head", project="watch")])
        evs = notify.read_wake("watch", since)
        self.assertEqual([e["to"] for e in evs], ["lane:verifier", "head"])
        self.assertTrue(notify.wake_matches(evs[0], lane="verifier"))
        self.assertFalse(notify.wake_matches(evs[0], lane="fable"))
        self.assertTrue(notify.wake_matches(evs[1], me="head-watch-1"))
        self.assertFalse(notify.wake_matches(evs[1], me="builder-opus-7", lane="opus"))

    def test_wake_listener_wakes_at_once_and_only_for_its_lane(self) -> None:
        wake = os.path.join(ROOT, "bin", "nyxus-wake")
        ver = subprocess.Popen([wake, "wait", "--project", "watch", "--lane", "head", "--me", "head-watch-1", "--timeout", "20"],
                               env=W.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        other = subprocess.Popen([wake, "wait", "--project", "watch", "--lane", "head", "--me", "head-other", "--timeout", "3"],
                                 env=dict(W.env, NYXUS_BOARD32_WAKE=os.path.join(W.tmp, "other-spool")),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(1.0)
        self.assertIsNone(ver.poll(), "the listener gave up before anything happened")
        t0 = time.monotonic()
        notify.emit_wake("watch", "head", "stage1_pass", "T-9 passed Stage 1: your Stage 2 review is next")
        out, err = ver.communicate(timeout=10)
        took = time.monotonic() - t0
        self.assertEqual(err, "")
        res = json.loads(out)
        self.assertEqual(res["status"], "WAKE")
        self.assertIn("Stage 2 review", res["events"][0]["title"])
        self.assertLess(took, 2.0, f"waking took {took:.1f}s")
        out2, err2 = other.communicate(timeout=10)
        self.assertEqual(json.loads(out2)["status"], "WAIT_AGAIN", err2)
        # a ticket for the lane is found without any wake event
        t = W.fb.task("watch", "Watch ticket ready", "head-watch-1")
        W.fb.ticket(t, "builder", self.repo + "/wt3", "head-watch-1")
        p = subprocess.run([wake, "wait", "--project", "watch", "--lane", "opus", "--timeout", "10"], env=W.env,
                           capture_output=True, text=True)
        self.assertEqual(p.stderr, "")
        self.assertEqual(json.loads(p.stdout)["status"], "TICKET_READY")

    def test_hook_adds_unread_wakeups_as_context_once(self) -> None:
        wake = os.path.join(ROOT, "bin", "nyxus-wake")
        args = [wake, "hook", "--project", "watch", "--me", "builder-opus-7", "--lane", "opus"]
        first = subprocess.run(args, env=W.env, capture_output=True, text=True, input='{"hook_event_name":"PostToolUse"}')
        self.assertEqual((first.stdout, first.stderr), ("", ""), "the first call only sets the baseline")
        notify.emit_wake("watch", "agent:builder-opus-7", "owner_message", "The Owner wrote to you", "stop and report")
        notify.emit_wake("watch", "agent:someone-else", "owner_message", "not for you")
        p = subprocess.run(args, env=W.env, capture_output=True, text=True, input='{"hook_event_name":"PostToolUse"}')
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PostToolUse")
        self.assertIn("The Owner wrote to you: stop and report", out["additionalContext"])
        self.assertNotIn("not for you", out["additionalContext"])
        p = subprocess.run(args, env=W.env, capture_output=True, text=True, input="{}")
        self.assertEqual(p.stdout, "", "the same wake-up was delivered twice")

    def test_notifier_round_is_silent_first_then_speaks_once(self) -> None:
        n = notify.Notifier(W.fb.cli_path)
        n.watcher = notify.Watcher(n.cfg, os.path.join(W.tmp, "notifier-state.json"))
        self.assertEqual(n.once(), 0)
        W.fb.post("watch", "builder", "builder-opus-7", "@owner the notifier should see this")
        before = len(n.dispatch.sent)
        self.assertGreaterEqual(n.once(), 1)
        self.assertEqual(len(n.dispatch.sent) - before, 1)
        self.assertEqual(n.once(), 0)
        with open(os.path.join(P.runtime_dir(), "pending.json")) as f:
            self.assertGreaterEqual(json.load(f)["projects"]["watch"], 1)


class T50_Git(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        g = cls.g = os.path.join(W.tmp, "git")
        cls.origin = os.path.join(g, "origin.git")
        os.makedirs(cls.origin)
        git(cls.origin, "init", "-q", "--bare")
        cls.a, cls.b = os.path.join(g, "a"), os.path.join(g, "b")
        git(g, "clone", "-q", cls.origin, cls.a)
        put(os.path.join(cls.a, "f.txt"), "one\n")
        git(cls.a, "add", "-A")
        git(cls.a, "commit", "-q", "-m", "one")
        git(cls.a, "push", "-q", "-u", "origin", "main")
        git(g, "clone", "-q", cls.origin, cls.b)

    def commit(self, repo: str, name: str) -> None:
        put(os.path.join(repo, name), name)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", name)

    def test_badges_synced_ahead_behind_diverged_dirty_local(self) -> None:
        a, b = self.a, self.b
        st = gitstat.read_status(a)
        self.assertEqual((st["kind"], gitstat.badge(st)), ("synced", "✓"))
        self.commit(a, "two")
        self.commit(a, "three")
        st = gitstat.read_status(a)
        self.assertEqual((st["kind"], st["ahead"], gitstat.badge(st)), ("ahead", 2, "↑2"))
        git(a, "push", "-q")
        self.assertEqual(gitstat.badge(gitstat.read_status(b)), "✓", "no fetch happens behind your back")
        git(b, "fetch", "-q")
        st = gitstat.read_status(b)
        self.assertEqual((st["kind"], st["behind"], gitstat.badge(st)), ("behind", 2, "↓2"))
        self.commit(b, "mine")
        st = gitstat.read_status(b)
        self.assertEqual((st["kind"], gitstat.badge(st)), ("diverged", "↑1↓2"))
        put(os.path.join(b, "scratch.txt"), "dirty")
        st = gitstat.read_status(b)
        self.assertEqual(gitstat.badge(st), "↑1↓2*")
        self.assertIn("1 uncommitted change", gitstat.describe(st))
        put(os.path.join(a, "wip.txt"), "dirty")
        self.assertEqual(gitstat.badge(gitstat.read_status(a)), "*")
        local = os.path.join(self.g, "local")
        os.makedirs(local)
        git(local, "init", "-q")
        self.assertEqual(gitstat.badge(gitstat.read_status(local)), "local")
        self.commit(local, "x")
        put(os.path.join(local, "y"), "y")
        self.assertEqual(gitstat.badge(gitstat.read_status(local)), "local*")
        plain = os.path.join(self.g, "plain")
        os.makedirs(plain)
        self.assertEqual((gitstat.read_status(plain)["kind"], gitstat.badge(gitstat.read_status(plain))), ("none", ""))

    def test_parser_on_raw_porcelain(self) -> None:
        f = gitstat.parse_status
        self.assertEqual(f("# branch.oid abc\n# branch.head main\n")["kind"], "local")
        st = f("# branch.head main\n# branch.upstream origin/main\n# branch.ab +0 -0\n")
        self.assertEqual((st["kind"], st["branch"], st["upstream"]), ("synced", "main", "origin/main"))
        st = f("# branch.head x\n# branch.upstream o/x\n# branch.ab +3 -1\n1 .M N... 100644 100644 100644 a b f\n? new\nu UU x\n")
        self.assertEqual((st["kind"], st["ahead"], st["behind"], st["changes"], st["dirty"]), ("diverged", 3, 1, 3, True))
        self.assertEqual(f("# branch.head (detached)\n")["branch"], "(detached)")
        self.assertEqual(gitstat.badge(None), "…")
        self.assertEqual(gitstat.badge({"kind": "error", "error": "x"}), "?")

    def test_status_works_offline_and_never_fetches(self) -> None:
        dead = os.path.join(self.g, "dead")
        git(self.g, "clone", "-q", self.origin, dead)
        git(dead, "remote", "set-url", "origin", "https://github.invalid/nobody/nothing.git")
        t0 = time.monotonic()
        st = gitstat.read_status(dead)
        self.assertEqual(st["kind"], "synced")
        self.assertLess(time.monotonic() - t0, 3.0)
        os.environ["NYXUS_TEST_GH_MODE"] = "offline"
        try:
            git(dead, "remote", "set-url", "origin", "git@github.com:test-user/dead.git")
            pk = gitstat.peek(dead)
        finally:
            del os.environ["NYXUS_TEST_GH_MODE"]
        self.assertTrue(pk["github"].startswith("offline"), pk["github"])
        self.assertEqual(pk["url"], "https://github.com/test-user/dead")
        self.assertTrue(pk["commits"])
        pk = gitstat.peek(dead)
        self.assertEqual((pk["github"], pk["prs"][0]["number"], pk["issues"][0]["title"]), ("ok", 7, "Widget is upside down"))
        calls = [l for l in W.tools().splitlines() if l.startswith("gh ")]
        self.assertTrue(all(l.split()[1] in ("auth", "pr", "issue") for l in calls), "gh was asked to do more than list")

    def test_status_ignores_repo_hooks_and_broken_repos(self) -> None:
        evil = os.path.join(self.g, "evil")
        os.makedirs(evil)
        git(evil, "init", "-q")
        marker = os.path.join(self.g, "PWNED")
        put(os.path.join(evil, "fsmon.sh"), f"#!/bin/sh\ntouch {marker}\n", 0o755)
        git(evil, "config", "core.fsmonitor", os.path.join(evil, "fsmon.sh"))
        gitstat.read_status(evil)
        self.assertFalse(os.path.exists(marker), "a repository's own config ran a program during a status check")
        broken = os.path.join(self.g, "broken")
        put(os.path.join(broken, ".git", "HEAD"), "garbage")
        self.assertEqual(gitstat.read_status(broken)["kind"], "error")
        self.assertEqual(gitstat.web_url("git@github.com:me/thing.git"), "https://github.com/me/thing")
        self.assertEqual(gitstat.web_url("https://token@github.com/me/thing.git"), "https://github.com/me/thing")
        self.assertEqual(gitstat.web_url("/some/local/path"), "")


class T60_LockGuard(unittest.TestCase):
    maxDiff = None
    """Zero reads inside any private locked path, shown two ways: Python audit events and real syscalls."""

    def test_audit_hook_sees_no_access_inside_locked_paths(self) -> None:
        put(os.path.join(W.vault, "my-vault-secret-notes", "n.txt"), "locked too")
        os.symlink(os.path.join(W.vault, "vault-secret"), os.path.join(W.vault, "innocent-link"))
        seen: list[str] = []
        active = [True]

        def hook(event: str, args: tuple) -> None:
            if not active[0] or event not in ("open", "os.listdir", "os.scandir", "os.chdir", "subprocess.Popen",
                                              "os.walk", "glob.glob", "os.readlink", "os.mkdir", "shutil.copyfile"):
                return
            # For a child process: the program, its arguments and its folder (not its whole environment).
            text = " ".join(str(a) for a in (args[:3] if event == "subprocess.Popen" else args))
            if "vault-secret" in text.lower():
                seen.append(f"{event}: {text[:160]}")
        sys.addaudithook(hook)
        try:
            vault = P.list_vault()
            locked = {p.name for p in vault if p.locked}
            self.assertEqual(locked, {"vault-secret", "my-vault-secret-notes", "innocent-link"})
            merged = P.merge(vault, [{"id": "vault-secret-proj", "repo_path": os.path.join(W.vault, "vault-secret")},
                                     {"id": "alpha", "repo_path": os.path.join(W.vault, "alpha")}], P.Policy(), {})
            self.assertNotIn("vault-secret-proj", [p.board_id for p in merged])
            for p in merged:
                if p.locked:
                    self.assertEqual((p.active, p.tier, p.board_id), (0.0, "LOCAL", None))
                    self.assertEqual(gitstat.read_status(p.path), {"kind": "locked"})
                    self.assertEqual(gitstat.remote_url(p.path), "")
                    self.assertEqual(gitstat.peek(p.path)["commits"], [])
                    for e in agents.CATALOG:
                        agents.plan(e, p)
            cache = gitstat.GitCache()
            cache.watch([p.path for p in merged])
            self.assertFalse(any("vault-secret" in x for x in cache._want))
            cache.want_peek(os.path.join(W.vault, "vault-secret"))
            self.assertEqual(cache._peek_want, [])
            wd = watchdog.Watchdog()
            wd.project("vault-secret", [{"project": "vault-secret", "role": "fable", "dir": os.path.join(W.vault, "vault-secret"),
                                         "pid": os.getpid(), "started": time.time()}], {})
            self.assertEqual(wd.probe.tail(os.path.join(W.vault, "vault-secret", "model.bin")), "")
            self.assertEqual(actions.inspect_script(os.path.join(W.vault, "vault-secret", "x.sh"), "0")["error"], "locked path: not opened")
            self.assertEqual(actions.name_problem("Vault-Secret-new"), "Names matching a private lock are reserved.")
            put(os.path.join(U._roots()["claude"], "-tmp-x-vault-secret", "s.jsonl"),
                '{"type":"assistant","timestamp":"%s","message":{"id":"k1","model":"claude-opus-5-5","usage":{"input_tokens":999999}}}\n'
                % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            active[0] = True
            seen.clear()            # creating the fixture above is this test's own doing
            st = U.Store(os.path.join(W.tmp, "usage-locked-test.json"))
            st.refresh()
            self.assertEqual(st.summary()["sources"]["claude-main"]["7d"]["total"], 0, "a locked session log was counted")
            rig = Rig()
            try:
                rig.open_project("vault-secret")
                s = rig.screen()
                self.assertIn("LOCKED", s)
                self.assertIn("Locked folder", s)
                rig.keys("L")
                self.assertIn("no agent is ever started here", rig.screen())
                rig.keys("\x1b", "G")
                self.assertIsNone(rig.ck.sheet)
                rig.open_project("alpha")
            finally:
                rig.close()
        finally:
            active[0] = False
        self.assertEqual(seen, [], "something reached into a locked path")

    @unittest.skipUnless(shutil.which("strace"), "strace is not installed")
    def test_strace_shows_no_file_syscall_naming_a_locked_path(self) -> None:
        script = put(os.path.join(W.tmp, "scan_everything.py"), '''
import os, sys, time
from nyxus_board32 import projects as P, gitstat, agents, usage as U, watchdog
vault = P.list_vault()
merged = P.merge(vault, [], P.Policy(), {})
for p in merged:
    gitstat.read_status(p.path); gitstat.peek(p.path); gitstat.remote_url(p.path)
    for e in agents.CATALOG:
        agents.plan(e, p)
U.Store(sys.argv[1]).refresh()
watchdog.Watchdog().project("vault-secret", [{"project": "vault-secret", "role": "x", "dir": os.path.join(P.vault_root(), "vault-secret"),
                                              "pid": os.getpid(), "started": time.time()}], {})
print(",".join(sorted(p.name for p in merged if p.locked)))
''')
        trace = os.path.join(W.tmp, "strace.out")
        env = dict(W.env, NYXUS_BOARD32_GH=os.path.join(W.tmp, "bin", "gh"))
        p = subprocess.run(["strace", "-f", "-qq", "-e", "trace=%file", "-o", trace, sys.executable, "-P", script,
                            os.path.join(W.tmp, "usage-strace.json")], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("vault-secret", p.stdout)
        with open(trace) as f:
            lines = f.read().splitlines()
        self.assertGreater(len(lines), 200, "the trace is suspiciously short")
        vault_listed = [l for l in lines if f'"{W.vault}"' in l]
        self.assertTrue(vault_listed, "the vault itself should have been opened for listing")
        hits = [l for l in lines if "vault-secret" in l.lower()]
        self.assertEqual(hits, [], "file syscalls named a locked path:\n" + "\n".join(hits[:10]))


class T70_UsageAndStatusline(unittest.TestCase):
    def setUp(self) -> None:
        self.home = os.path.join(W.tmp, f"usage-{self._testMethodName}")
        os.environ["NYXUS_BOARD32_USAGE_HOME"] = self.home
        self.now = time.time()

    def tearDown(self) -> None:
        os.environ["NYXUS_BOARD32_USAGE_HOME"] = W.env["NYXUS_BOARD32_USAGE_HOME"]

    def iso(self, ago_s: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.now - ago_s))

    def claude(self, sid: str, acct: str, rows: list[tuple], second: bool | None) -> str:
        lines = [json.dumps({"type": "session-owner", "accountUuid": acct, "sessionId": sid})]
        for ago_s, model, mid, usage in rows:
            lines.append(json.dumps({"type": "assistant", "timestamp": self.iso(ago_s), "sessionId": sid, "requestId": "r" + mid,
                                     "message": {"id": mid, "model": model, "content": [{"type": "text", "text": "SECRET-TEXT"}],
                                                 "usage": usage}}))
        if second is not None:
            os.makedirs(os.path.join(self.home, ".claude-ultra" if second else ".claude", "session-env", sid), exist_ok=True)
        return put(os.path.join(self.home, ".claude", "projects", "-home-x-proj", sid + ".jsonl"), "\n".join(lines) + "\n")

    def test_windows_accounts_dedupe_and_cost(self) -> None:
        u = {"input_tokens": 1000, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 50000, "output_tokens": 500}
        self.claude("s-main", "acct-A", [(600, "claude-opus-5-5", "m1", u), (600, "claude-opus-5-5", "m1", u),   # logged twice
                                         (8 * 3600, "claude-opus-5-5", "m2", u), (3 * 86400, "claude-opus-5-5", "m3", u),
                                         (9 * 86400, "claude-opus-5-5", "m4", u)], second=False)
        self.claude("s-ultra", "acct-B", [(300, "claude-fable-5-2", "u1", u)], second=True)
        self.claude("s-later", "acct-B", [(200, "claude-fable-5-2", "u2", u)], second=None)       # no marker: by account id
        st = U.Store(os.path.join(self.home, "cache.json"))
        self.assertTrue(st.refresh(self.now))
        s = st.summary(self.now)["sources"]
        main, ultra = s["claude-main"], s["claude-2nd"]
        self.assertEqual(main["5h"]["tok"], [1000, 2000, 50000, 500], "the duplicated reply was counted twice")
        self.assertEqual(main["5h"]["work"], 3500)
        self.assertEqual(main["7d"]["work"], 3500 * 3, "5h + 8h + 3d are inside 7 days; 9 days is not")
        self.assertEqual(ultra["5h"]["work"], 7000, "the unmarked session should follow its account id to the 2nd account")
        self.assertEqual(main["burn"], 3500)
        # list price, opus-5-5: 4 / 5 / 0.20 / 20 per million
        want = (1000 * 4 + 2000 * 5 + 50000 * 0.20 + 500 * 20) / 1e6
        self.assertAlmostEqual(main["5h"]["usd"], want, places=9)
        self.assertAlmostEqual(ultra["5h"]["usd"], 2 * (1000 * 8 + 2000 * 10 + 50000 * 0.20 + 500 * 40) / 1e6, places=9)
        with open(st.path) as f:
            raw = f.read()
        self.assertNotIn("SECRET-TEXT", raw, "message text was kept")
        self.assertFalse(st.refresh(self.now), "nothing changed, nothing to re-read")
        # appended lines are picked up without re-counting the old ones
        with open(os.path.join(self.home, ".claude", "projects", "-home-x-proj", "s-main.jsonl"), "a") as f:
            f.write(json.dumps({"type": "assistant", "timestamp": self.iso(10), "sessionId": "s-main",
                                "message": {"id": "m9", "model": "claude-opus-5-5", "usage": u}}) + "\n")
        st2 = U.Store(st.path)
        st2.refresh(self.now)
        self.assertEqual(st2.summary(self.now)["sources"]["claude-main"]["5h"]["work"], 7000)

    def test_codex_and_antigravity_formats(self) -> None:
        day = time.strftime("%Y/%m/%d", time.gmtime(self.now))
        rows = [{"timestamp": self.iso(900), "type": "turn_context", "payload": {"model": "gpt-test-codex"}}]
        for i, (inp, cached, out) in enumerate(((1000, 400, 100), (1000, 400, 100), (2500, 1400, 300))):
            rows.append({"timestamp": self.iso(800 - i), "type": "event_msg", "payload": {
                "type": "token_count", "info": {"total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out}},
                "rate_limits": {"primary": {"used_percent": 34.0, "window_minutes": 300, "resets_at": 1},
                                "secondary": {"used_percent": 12.0, "window_minutes": 10080, "resets_at": 2}}}})
        put(os.path.join(self.home, ".codex", "sessions", day, "rollout-x.jsonl"), "\n".join(map(json.dumps, rows)) + "\n")
        put(os.path.join(self.home, ".gemini", "antigravity-cli", "brain", "abc", ".system_generated", "logs", "transcript.jsonl"),
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": self.iso(100), "model": "gemini-test", "input_tokens": 700,
                        "cache_read_tokens": 300, "output_tokens": 50}) + "\n" + json.dumps({"type": "USER", "text": "hi"}) + "\n")
        st = U.Store(os.path.join(self.home, "cache.json"))
        st.refresh(self.now)
        s = st.summary(self.now)
        cx, ag = s["sources"]["codex"], s["sources"]["antigravity"]
        self.assertEqual(cx["5h"]["tok"], [1100, 0, 1400, 300], "codex totals are cumulative; cached input is split out")
        self.assertEqual(ag["5h"]["tok"], [700, 0, 300, 50])
        self.assertTrue(cx["unpriced"] and ag["unpriced"], "no price is invented for models that are not in the table")
        self.assertEqual(cx["7d"]["usd"], 0.0)
        self.assertEqual(s["codex_limits"]["primary"]["used"], 34.0)
        self.assertEqual(U.human(1234), "1.2K")
        self.assertEqual(U.human(4_560_000), "4.6M")
        self.assertEqual(U.money(None), "—")
        self.assertIsNone(U.price_of("gpt-test-codex", U.PRICES))
        self.assertEqual(U.price_of("claude-fable-5-2", U.PRICES), (8, 10, 0.20, 40))
        self.assertEqual(U.price_of("claude-opus-5-5[1m]", U.PRICES), (4, 5, 0.20, 20))

    def test_statusline_collector_and_live_context(self) -> None:
        tool = os.path.join(ROOT, "bin", "nyxus-statusline")
        env = dict(W.env, CLAUDE_CONFIG_DIR="/tmp/x/.claude-ultra")
        payload = {"session_id": "sess-1", "transcript_path": "/x/t.jsonl", "model": {"id": "claude-fable-5-2", "display_name": "Fable 5.2"},
                   "workspace": {"current_dir": os.path.join(W.vault, "alpha"), "project_dir": os.path.join(W.vault, "alpha")},
                   "context_window": {"used_percentage": 71.5, "context_window_size": 1000000, "total_input_tokens": 5,
                                      "current_usage": {"input_tokens": 100, "cache_read_input_tokens": 499900}},
                   "rate_limits": {"five_hour": {"used_percentage": 41, "resets_at": 123}}}
        p = subprocess.run([tool], input=json.dumps(payload), env=env, capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertIn("ctx", p.stdout)
        self.assertIn("72%", p.stdout)
        self.assertIn("5h 41%", p.stdout)
        live = U.live_sessions()
        me = next(l for l in live if l["session"] == "sess-1")
        self.assertEqual((me["context_pct"], me["context_full_pct"], me["account"], me["model"]), (71.5, 50.0, "2nd", "Fable 5.2"))
        # missing fields, junk, and locked folders are all survived quietly
        for raw in ("", "not json", "[]", json.dumps({"session_id": "s2"}),
                    json.dumps({"session_id": "s3", "context_window": {"used_percentage": None, "current_usage": None}})):
            p = subprocess.run([tool], input=raw, env=env, capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stderr), (0, ""), raw)
        p = subprocess.run([tool], input=json.dumps({"session_id": "locked", "cwd": "/tmp/x/Projects/vault-secret"}), env=env,
                           capture_output=True, text=True)
        self.assertFalse(os.path.exists(os.path.join(U.statusline_dir(), "locked.json")))
        self.assertEqual(stat.S_IMODE(os.stat(U.statusline_dir()).st_mode), 0o700)

    def test_usage_drawer_links_open_official_pages_only(self) -> None:
        rig = Rig()
        try:
            rig.keys("U")
            self.assertIsInstance(rig.ck.sheet, sheets.UsageSheet)
            s = rig.screen()
            for name, url in U.LINKS:
                self.assertIn(url, s)
            self.assertEqual([u for _, u in U.LINKS], ["https://claude.ai/settings/usage", "https://console.anthropic.com/settings/billing",
                                                       "https://platform.openai.com/usage", "https://one.google.com/ai", "https://console.x.ai"])
            rig.keys("1", "4")
            d = W.dryrun()
            self.assertIn("xdg-open https://claude.ai/settings/usage", d)
            self.assertIn("xdg-open https://one.google.com/ai", d)
            rig.keys("\x1b")
            rig.click("[Usage]")
            self.assertIsInstance(rig.ck.sheet, sheets.UsageSheet)
            self.assertEqual(actions.open_url("http://insecure.example"), "not an https link")
            self.assertEqual(actions.open_url("file:///etc/passwd"), "not an https link")
        finally:
            rig.close()

    def test_usage_code_touches_no_credentials_and_no_network(self) -> None:
        src = ""
        for path in (("nyxus_board32", "usage.py"), ("bin", "nyxus-statusline")):
            with open(os.path.join(ROOT, *path)) as f:
                src += f.read()
        for bad in ("urllib", "http.client", "requests", "socket", ".credentials", "oauth_token", "access_token", "api_key",
                    "ANTHROPIC_API_KEY", "auth.json"):
            self.assertNotIn(bad, src, f"usage code mentions {bad}")


class FakeProbe(watchdog.Probe):
    def __init__(self):
        self.boot = 0.0
        self.live = True
        self.kids: list[dict] = []
        self.times: dict[str, float] = {}
        self.log: tuple[str, float] | None = None
        self.text = ""
        self.git = (False, None)

    def alive(self, pid, started):
        return self.live

    def descendants(self, pid):
        return list(self.kids)

    def mtime(self, path):
        return self.times.get(path)

    def newest_log(self, dirs, after):
        return self.log

    def tail(self, path, nbytes=0):
        return self.text

    def git_changed(self, path):
        return self.git


class T80_Watchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_800_000_000.0
        self.probe = FakeProbe()
        self.wd = watchdog.Watchdog(notify.load_config(), self.probe)
        self.session = {"project": "alpha", "role": "fable", "dir": "/v/alpha", "pid": 4242, "kind": "claude",
                        "profile": "claude", "started": self.now - 3600, "ended": None, "rc": None}
        self.ticket = {"id": "TK-1", "task": "T-1", "title": "x", "agent": "builder-fable-1", "status": "ACTIVE", "role": "builder",
                       "family": "fable", "lane": "fable", "worktree": "/v/alpha/wt", "heartbeat": self.now - 3000}
        self.snap = {"agents": [self.ticket]}

    def tool_lines(self, n_fail: int, cmd: str = "npm test", ok_first: bool = True) -> str:
        out = []
        calls = ([("a0", "ls", False)] if ok_first else []) + [(f"f{i}", cmd, True) for i in range(n_fail)]
        for cid, command, err in calls:
            out.append(json.dumps({"type": "assistant", "timestamp": "2027-01-15T08:00:00Z", "message": {
                "id": "m" + cid, "usage": {"output_tokens": 10}, "content": [{"type": "tool_use", "id": cid, "name": "Bash",
                                                                              "input": {"command": command}}]}}))
            out.append(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid,
                                                                             "is_error": err, "content": "boom"}]}}))
        return "\n".join(out) + "\n"

    def test_dead_agent_holding_a_ticket(self) -> None:
        self.probe.live = False
        h = self.wd.assess(dict(self.session, ended=self.now - 5, rc=137), self.snap, self.now)
        self.assertEqual((h["state"], h["badge"], h["alert"], h["ticket"]), ("dead", "DEAD", True, "TK-1"))
        self.assertIn("code 137", h["detail"])
        h = self.wd.assess(dict(self.session, ended=self.now - 5), {"agents": []}, self.now)
        self.assertEqual((h["state"], h["alert"]), ("ended", False), "an agent that finished with no ticket is not an alarm")

    def test_idle_only_when_nothing_at_all_has_moved(self) -> None:
        h = self.wd.assess(self.session, self.snap, self.now)
        self.assertEqual(h["state"], "idle")
        self.assertRegex(h["badge"], r"^IDLE 50m$")
        self.assertTrue(h["alert"])
        for path in ("/v/alpha/wt/.git/index", "/v/alpha"):
            self.probe.times = {path: self.now - 60}
            self.assertEqual(self.wd.assess(self.session, self.snap, self.now)["state"], "ok", f"{path} changed a minute ago")
        self.probe.times = {}
        self.probe.log = ("/logs/s.jsonl", self.now - 120)
        self.assertEqual(self.wd.assess(self.session, self.snap, self.now)["state"], "ok", "the session log moved")
        self.probe.log = None
        fresh = dict(self.snap, agents=[dict(self.ticket, heartbeat=self.now - 30)])
        self.assertEqual(self.wd.assess(self.session, fresh, self.now)["state"], "ok", "the board heartbeat is fresh")
        h = self.wd.assess(self.session, {"agents": []}, self.now)
        self.assertEqual((h["state"], h["alert"]), ("idle", False), "idle with no ticket is shown, not alarmed")

    def test_long_test_run_is_work_not_a_stall(self) -> None:
        self.probe.kids = [{"pid": 1, "comm": "bwrap", "started": self.now - 3600, "cpu": 0.1},
                           {"pid": 2, "comm": "claude", "started": self.now - 3600, "cpu": 50.0},
                           {"pid": 3, "comm": "run-tests.sh", "started": self.now - 1500, "cpu": 400.0}]
        self.wd.assess(self.session, self.snap, self.now - 30)
        self.probe.kids[2] = dict(self.probe.kids[2], cpu=430.0)       # the test run is burning CPU
        h = self.wd.assess(self.session, self.snap, self.now)
        self.assertEqual((h["state"], h["working"], h["alert"]), ("working", "run-tests.sh", False))
        self.assertIn("running run-tests.sh for 25m", h["detail"])
        # a brand-new child (a sleep inside mkarchiso, say) also counts, even with no CPU
        self.probe.kids.append({"pid": 4, "comm": "mkarchiso", "started": self.now + 580, "cpu": 0.0})
        self.assertNotEqual(self.wd.assess(self.session, self.snap, self.now + 600)["state"], "idle")
        # ... but children that have long stopped doing anything do not hide a stall
        self.probe.kids = [{"pid": 9, "comm": "mcp-server", "started": self.now - 3600, "cpu": 3.0}]
        wd = watchdog.Watchdog(notify.load_config(), self.probe)
        wd.assess(self.session, self.snap, self.now)
        self.assertEqual(wd.assess(self.session, self.snap, self.now + 900)["state"], "idle")

    def test_loop_on_repeated_identical_failures(self) -> None:
        self.probe.log = ("/logs/s.jsonl", self.now - 5)
        self.probe.text = self.tool_lines(3)
        self.assertEqual(self.wd.assess(self.session, self.snap, self.now)["state"], "ok", "three failures is not yet a loop")
        self.probe.log = ("/logs/s.jsonl", self.now - 4)
        self.probe.text = self.tool_lines(5)
        h = self.wd.assess(self.session, self.snap, self.now)
        self.assertEqual((h["state"], h["badge"], h["alert"]), ("loop", "LOOP?", True))
        self.assertIn("5 failures in a row", h["detail"])
        self.assertIn("Bash: npm test", h["detail"])
        mixed = self.tool_lines(2, "a") + self.tool_lines(2, "b", ok_first=False)
        self.assertEqual(watchdog.scan_log(mixed, self.now)["fails"], 2, "different commands failing is not one loop")
        ok_after = self.tool_lines(6) + self.tool_lines(0)
        self.assertEqual(watchdog.scan_log(ok_after, self.now)["fails"], 0, "a success ends the streak")

    def test_burn_with_no_change_on_disk(self) -> None:
        self.probe.log = ("/logs/s.jsonl", self.now - 5)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now - 300))
        self.probe.text = "\n".join(json.dumps({"type": "assistant", "timestamp": stamp, "message": {
            "id": f"b{i}", "usage": {"output_tokens": 20000}, "content": []}}) for i in range(10)) + "\n"
        self.probe.git = (False, self.now - 7200)
        h = self.wd.assess(self.session, self.snap, self.now)
        self.assertEqual((h["state"], h["badge"]), ("loop", "LOOP?"))
        self.assertIn("200,000 output tokens", h["detail"])
        wd = watchdog.Watchdog(notify.load_config(), self.probe)
        self.probe.git = (True, self.now - 7200)
        self.assertEqual(wd.assess(self.session, self.snap, self.now)["state"], "ok", "uncommitted work is progress")

    def test_health_reaches_owner_and_head_once(self) -> None:
        self.probe.live = False
        h = self.wd.assess(dict(self.session, ended=self.now - 5), self.snap, self.now)
        w = notify.Watcher(notify.load_config(), None)
        base = {"ok": True, "project_id": "p", "feed": [], "tasks": [], "root_scripts": [], "agents": [], "raw": {"events": []}}
        w.observe(base, self.now)
        got = w.observe(base, self.now, [h])
        self.assertEqual(sorted((n["to"], n["kind"], n["level"]) for n in got),
                         [("head", "agent_dead", "critical"), ("owner", "agent_dead", "critical")])
        self.assertEqual(w.observe(base, self.now + 60, [h]), [])
        pend = notify.pending_owner(base, self.now, [h])
        self.assertEqual((pend[0]["kind"], pend[0]["level"]), ("agent", "critical"))

    def test_real_proc_reading_sees_a_real_child(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            kids = wait(lambda: [k for k in watchdog.Probe().descendants(os.getpid()) if k["pid"] == child.pid], 5)
            self.assertTrue(kids)
            self.assertLess(abs(kids[0]["started"] - time.time()), 30)
            self.assertTrue(watchdog.Probe().alive(child.pid, time.time()))
        finally:
            child.kill()
            child.wait()

    def test_agent_run_records_session_and_nudge_and_resume(self) -> None:
        runner = os.path.join(ROOT, "bin", "nyxus-agent-run")
        proj = os.path.join(W.vault, "gamma")
        p = subprocess.run([runner, "--role", "codex", "--project", "gamma", "--dir", proj, "--sandbox", "host", "--profile", "codex",
                            "--kind", "codex", "--", "sh", "-c", "echo agent-ran; exit 3"],
                           env=dict(W.env, SHELL="/bin/true"), capture_output=True, text=True, timeout=30)
        self.assertIn("agent-ran", p.stdout)
        self.assertIn("[HOST]", p.stdout)
        with open(agents.session_path("gamma", "codex")) as f:
            s = json.load(f)
        self.assertEqual((s["rc"], s["sandbox"], s["argv"]), (3, "host", ["sh", "-c", "echo agent-ran; exit 3"]))
        self.assertIsNotNone(s["ended"])
        p = subprocess.run([runner, "--role", "x", "--project", "vault-secret", "--dir", os.path.join(W.vault, "vault-secret"), "--", "true"],
                           env=W.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 3)
        rig = Rig()
        try:
            rig.open_project("gamma")
            rig.ck.tracker.poke()
            rig.sync(lambda: any(r["key"] == "s:codex" for r in rig.ck.rows))
            s = rig.screen()
            self.assertIn("[Resume]", s)
            self.assertIn("(exit 3)", s)
            rig.click("[Resume]")
            if shutil.which("codex") or agents.which("codex"):
                self.assertTrue(any("nyxus-agent-run" in l and "codex resume --last" in l for l in W.dryrun()), W.dryrun()[-3:])
            rig.open_project("alpha")
            rig.click("● builder-fable-1", 3)
            since = time.time_ns()
            rig.click("[Nudge]")
            evs = notify.read_wake("alpha", since)
            self.assertEqual([(e["to"], e["kind"]) for e in evs], [("agent:builder-fable-1", "nudge")])
            self.assertTrue(rig.ck.composing)
            self.assertIn("status check", rig.ck.draft)
            self.assertEqual(rig.ck.targets()[rig.ck.target], "@builder-fable-1")
        finally:
            rig.close()


class T90_DeckAndScene(unittest.TestCase):
    def task(self, tid, state, **kw):
        base = {"id": tid, "title": f"title {tid}", "state": state, "priority": 2, "tier": "mid", "specialist": "", "lane": "opus",
                "strikes": 0, "cycle": 1, "needs_owner": False, "hold_reason": "", "depends_on": [], "updated": 1000.0,
                "created": 900.0, "landed": None}
        base.update(kw)
        return base

    def test_deck_columns_dependencies_and_lanes(self) -> None:
        tk = lambda tid, role, status, agent: {"id": "TK-" + tid, "task": tid, "role": role, "status": status, "agent": agent,
                                               "worktree": "/wt/" + tid, "created": 950.0}
        snap = {"tasks": [self.task("T-1", "LANDED", landed=990.0), self.task("T-2", "STAGED", depends_on=["T-1", "T-3"], lane="fable"),
                          self.task("T-3", "BUILDING"), self.task("T-4", "QUEUED", priority=1, lane="fable"),
                          self.task("T-5", "STAGE_1_VERIFY"), self.task("T-6", "STAGE_2_HEAD"),
                          self.task("T-7", "HELD", needs_owner=True, hold_reason="strike 2"), self.task("T-8", "QUEUED", depends_on=["T-1"])],
                "tickets": [tk("T-3", "builder", "ACTIVE", "builder-opus-1"), tk("T-5", "verifier", "ACTIVE", "verifier-sonnet-1")],
                "queue": {"lanes": [{"lane": "fable", "paused": True}, {"lane": "opus", "paused": False}],
                          "tasks": [{"id": "T-4", "lane": "fable", "ticket": "TK-0099", "worktree": "/wt/pre"}]}}
        d = deck(snap, 1100.0)
        c = d["cols"]
        self.assertEqual([x["id"] for x in c["staged"]], ["T-4", "T-2", "T-8"])
        by = {x["id"]: x for col in c.values() for x in col}
        self.assertEqual(by["T-2"]["waiting"], ["T-3"])
        self.assertEqual(by["T-2"]["sub"], "waits on T-3")
        self.assertTrue(by["T-4"]["ready"] and by["T-8"]["ready"])
        self.assertIn("READY · TK-0099 pre-staged", by["T-4"]["sub"])
        self.assertEqual(by["T-4"]["worktree"], "/wt/pre")
        self.assertTrue(by["T-4"]["paused"])
        self.assertIn("builder-opus-1", by["T-3"]["sub"])
        self.assertIn("verifier-sonnet-1 checking", by["T-5"]["sub"])
        self.assertIn("waiting on Head", by["T-6"]["sub"])
        self.assertEqual([x["id"] for x in d["held"]], ["T-7"])
        self.assertEqual((d["lanes"], d["engine"]), (["fable", "opus"], True))
        self.assertFalse(deck({"tasks": [], "tickets": []}, 0)["engine"])

    def test_deck_view_cards_open_details_and_lane_controls(self) -> None:
        rig = Rig()
        try:
            rig.click("[Stage Queue")
            self.assertEqual(rig.ck.tab, "queue")
            s = rig.screen()
            for col in ("STAGED / QUEUED", "BUILDING", "STAGE 1 VERIFY", "STAGE 2 HEAD", "LANDED"):
                self.assertIn(col, s)
            self.assertIn("Alpha queued docs", s)
            self.assertIn("READY", s)
            self.assertIn("waiting for a verifier", s)
            rig.click("Alpha theme polish")
            self.assertIsInstance(rig.ck.sheet, sheets.TaskSheet)
            s = rig.screen()
            self.assertIn("DEPENDS ON", s)
            self.assertIn("WORKTREE", s)
            self.assertIn("wt-fable", s)
            self.assertIn("palette half done", s)
            rig.keys("\x1b")
            rig.keys("right", "\r")
            self.assertIsInstance(rig.ck.sheet, sheets.TaskSheet)
            rig.keys("\x1b")
            rig.keys("D")
            self.assertEqual(rig.ck.tab, "all")
        finally:
            rig.close()

    def test_lane_pause_asks_the_owner_and_escape_changes_nothing(self) -> None:
        self.assertEqual(actions.lane_args("p", "fable", True, "why"),
                         ["queue", "pause", "--project", "p", "--lane", "fable", "--owner", "--reason", "why"])
        self.assertEqual(actions.lane_args("p", "fable", False, "why"),
                         ["queue", "resume", "--project", "p", "--lane", "fable", "--owner"])
        self.assertEqual(actions.priority_args("T-4", 1), ["queue", "priority", "T-4", "1", "--owner"])
        lanes = lambda: {l["lane"]: l["paused"] for l in W.fb.cli("queue", "show", "--project", "alpha", "--all")["lanes"]}
        self.assertIs(lanes()["fable"], False)
        rig = Rig()
        try:
            rig.click("[Stage Queue")
            self.assertTrue(rig.ck._deck["engine"], "the bundled engine ships the Queue Deck: lane controls must be live")
            self.assertNotIn("engine not on this board yet", rig.screen())
            rig.click("fable ▶")
            self.assertIsInstance(rig.ck.sheet, sheets.LaneSheet)
            s = rig.screen()
            for needle in ("LANE FABLE", "Pause the fable lane?", "Work already in flight carries on.",
                           "[Enter] Pause lane", "[Esc] Cancel"):
                self.assertIn(needle, s)
            self.assertNotIn("does not have the Queue Deck engine", s)
            # Enter does not pause anything by itself: it opens the Owner check, which names the exact command.
            rig.keys("\r")
            self.assertIsInstance(rig.ck.sheet, sheets.OwnerSheet)
            s = rig.screen()
            self.assertIn("PAUSE LANE FABLE", s)
            self.assertIn("nyx-board queue pause --project alpha --lane fable --owner", s)
            self.assertIn("one-time code", s)
            self.assertIsNone(rig.ck.sheet.run, "the board was asked before the Owner confirmed")
            rig.keys("\x1b")
            self.assertIsNone(rig.ck.sheet)
            # Backing out at the code leaves the lane open too.
            rig.click("fable ▶")
            rig.keys("\r")
            sheet = rig.owner_sheet(cancel_at_code=True)
            self.assertFalse(sheet.run.ok)
            self.assertIs(lanes()["fable"], False, "cancelling the Owner check paused the lane")
            self.assertIn("fable ▶", rig.screen())
        finally:
            rig.close()

    def test_a_board_without_the_queue_deck_says_so_and_offers_no_lane_button(self) -> None:
        """An older nyx-board has no `queue` command. The deck still draws, from tasks and tickets."""
        old = put(os.path.join(W.tmp, "bin", "nyx-board-old"),
                  "#!/bin/sh\n# Every command of the real nyx-board, except the Queue Deck's.\n"
                  'case " $* " in *" queue "*)\n'
                  "  echo \"nyx-board: error: argument command: invalid choice: 'queue'\" >&2; exit 2;;\nesac\n"
                  f'exec {shlex.quote(CLI)} "$@"\n', 0o755)
        with mock.patch.dict(os.environ, {"NYXUS_BOARD32_CLI": old}):
            rig = Rig()
            try:
                self.assertEqual(rig.board.cli, old)
                rig.click("[Stage Queue")
                self.assertFalse(rig.ck._deck["engine"])
                s = rig.screen()
                self.assertIn("engine not on this board yet", s)
                self.assertIn("Alpha queued docs", s)
                rig.click("fable ▶")
                self.assertIsInstance(rig.ck.sheet, sheets.LaneSheet)
                s = rig.screen()
                self.assertIn("This board does not have the Queue Deck engine yet", s)
                self.assertIn("[Esc] Close", s)
                self.assertNotIn("[Enter] Pause lane", s)
                rig.keys("\r")
                self.assertIsInstance(rig.ck.sheet, sheets.LaneSheet, "Enter offered a pause this board cannot do")
                rig.keys("\x1b")
                self.assertIsNone(rig.ck.sheet)
            finally:
                rig.close()

    def test_mission_scene_figures_and_eta(self) -> None:
        from nyxus_board32.scenes import Context, SceneManager
        mgr = SceneManager([os.path.join(ROOT, "nyxus_board32", "scenes")])
        self.assertEqual([e.name for e in mgr.order], ["mission", "planet", "starfield", "wave", "emblem"])
        self.assertEqual(mgr.errors(), [])
        mod = sys.modules[mgr.order[0].cls.__module__] if mgr.order[0].cls.__module__ in sys.modules else None
        scene = mgr.order[0].cls()
        figures = scene.render.__globals__["figures"]
        now = 100000.0
        none = figures([self.task("T-1", "QUEUED", created=now - 500)], now)
        self.assertIsNone(none["eta"], "no landed history: the ETA must be unknown")
        tasks = [self.task(f"T-{i}", "LANDED", created=now - 9000, landed=now - 4000 + i * 1000) for i in range(4)]
        tasks += [self.task(f"T-q{i}", "QUEUED", created=now - 9000) for i in range(3)] + [self.task("T-s", "SUPERSEDED")]
        f = figures(tasks, now)
        self.assertEqual((f["total"], f["done"], f["left"]), (7, 4, 3))
        self.assertAlmostEqual(f["eta"], 3 * 1000, delta=1)          # one landing per 1000 s, three to go
        stalled = figures(tasks, now + 6000)
        self.assertGreater(stalled["eta"], f["eta"], "a stall since the last landing must push the ETA out")
        ctx = Context()
        canvas = Canvas(150, 34, T.OBSIDIAN)
        v = canvas.view()
        scene.setup(v.w, v.h)
        ctx.board = {"fetched": time.time(), "project": "Demo", "tasks": [
            dict(t, created=time.time() - 9000, landed=(time.time() - 4000 + i * 900) if t["state"] == "LANDED" else None)
            for i, t in enumerate(tasks)], "head": {"agent": "head-1", "expires": time.time() + 3000, "claimed": time.time() - 600},
            "agents": [{"family": "fable", "status": "ACTIVE", "role": "builder", "task": "T-q0", "title": "polish",
                        "heartbeat": time.time() - 20, "created": time.time() - 700},
                       {"family": "sonnet", "status": "ACTIVE", "role": "verifier", "task": "T-q1", "title": "check",
                        "heartbeat": time.time() - 20, "created": time.time() - 100}]}
        ctx.health = {"fable": {"state": "loop", "badge": "LOOP?"}}
        scene.render(v, 2.0, 0.04, ctx)
        text = "\n".join("".join(c[0] for c in canvas.cells[y * 150:(y + 1) * 150]) for y in range(34))
        for needle in ("4 / 7 tasks landed", "(57%)", "3 to go", "ETA ~", "project time", "VELOCITY", "HEAD", "FABLE", "LOOP?",
                       "VERIFIER", "VERIFYING", "OPUS", "IDLE"):
            self.assertIn(needle, text)
        ctx.board = {"fetched": time.time(), "tasks": [self.task("T-1", "QUEUED", created=time.time() - 50)], "agents": []}
        canvas2 = Canvas(150, 34, T.OBSIDIAN)
        scene.render(canvas2.view(), 0.1, 0.04, ctx)
        text = "\n".join("".join(c[0] for c in canvas2.cells[y * 150:(y + 1) * 150]) for y in range(34))
        self.assertIn("ETA --", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
