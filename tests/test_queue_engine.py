#!/usr/bin/env python3
"""The Stage Queue against the real Queue Deck engine (temporary database only).

    python3 tests/test_queue_engine.py [-v]

The engine lives on branch feat/queue-deck of ~/Projects/nyxus-board-queue-deck
(a standalone clone; the live nyxus-board is not involved). This suite runs
that engine's own `nyx-board` against a throwaway NYX_BOARD_HOME and drives
the cockpit on top of it: staged cards and their dependencies, pre-staged
tickets, lane pause / resume and priority through the Owner sheet, automatic
unlock on landing, and the zero-stall wake-ups of nyx-board-wait.

Set NYXUS_QUEUE_DECK=/path/to/clone to point at another checkout. Without an
engine checkout the suite is skipped, and says so.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

ENGINE = os.environ.get("NYXUS_QUEUE_DECK") or os.path.expanduser("~/Projects/nyxus-board-queue-deck")
CLI = os.path.join(ENGINE, "bin", "nyx-board")
WAIT = os.path.join(ENGINE, "bin", "nyx-board-wait")
HAVE = os.access(CLI, os.X_OK) and os.access(WAIT, os.X_OK)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

if HAVE:
    import test_cockpit_v2 as base  # noqa: E402
    from test_cockpit_v2 import Rig, W, wait  # noqa: E402
    from nyxus_board32 import sheets  # noqa: E402
    from nyxus_board32.cockpit import deck  # noqa: E402


def setUpModule() -> None:
    if HAVE:
        W.open({"NYXUS_TEST_BOARD_CLI": CLI, "NYXUS_BOARD32_CLI": CLI})


def tearDownModule() -> None:
    if HAVE:
        W.close()


@unittest.skipUnless(HAVE, f"no Queue Deck engine checkout at {ENGINE}")
class QueueDeckEngine(unittest.TestCase):
    """One story, in order: plan a project up front, then watch it flow."""

    @classmethod
    def setUpClass(cls) -> None:
        fb = W.fb
        assert os.path.realpath(fb.cli_path) == os.path.realpath(CLI), "this suite must run the Queue Deck engine"
        assert fb.home.startswith(W.tmp) or W.tmp in fb.home, "and only ever on a temporary board"
        cls.repo = os.path.join(W.vault, "deck")
        os.makedirs(cls.repo, exist_ok=True)
        fb.project("deck", cls.repo, "Deck Project")
        fb.head("deck", "head-test-1")
        # Head splits the project into jobs per lane, up front.
        cls.a = fb.task("deck", "API schema", extra=("--lane", "opus"))
        cls.b = fb.task("deck", "Theme tokens", specialist="fable", tier="flagship", extra=("--lane", "fable", "--depends-on", cls.a))
        cls.c = fb.task("deck", "Docs pass", priority=3, extra=("--lane", "opus", "--depends-on", cls.a, "--depends-on", cls.b))
        cls.tk_a = fb.ticket(cls.a, "builder", os.path.join(cls.repo, "wt-a"))
        cls.tk_b = fb.ticket(cls.b, "builder", os.path.join(cls.repo, "wt-b"), specialist="fable")   # pre-staged: its task is still STAGED
        cls.rig = Rig("deck")
        cls.rig.sync(lambda: cls.rig.board.snap.get("queue") is not None)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rig.close()

    def q(self) -> dict:
        return W.fb.cli("queue", "show", "--project", "deck", "--all")

    def state(self, task: str) -> str:
        return W.fb.cli("task", "show", task)["state"]

    def fresh(self, cond) -> None:
        self.rig.board.refresh()
        self.assertTrue(self.rig.sync(cond, 20), self.rig.screen())

    def ticket(self, ticket_id: str) -> dict:
        rows = W.fb.cli("ticket", "list", "--project", "deck")
        rows = rows.get("tickets", rows) if isinstance(rows, dict) else rows
        return next(t for t in rows if t["id"] == ticket_id)

    def card(self, task: str) -> dict:
        d = deck(self.rig.board.snap, time.time())
        return next(c for cards in d["cols"].values() for c in cards if c["id"] == task)

    def test_1_staged_cards_show_dependencies_and_prestaged_tickets(self) -> None:
        self.assertEqual([self.state(t) for t in (self.a, self.b, self.c)], ["QUEUED", "STAGED", "STAGED"])
        rig = self.rig
        rig.ck.command("deck")
        s = rig.screen()
        self.assertNotIn("engine not on this board yet", s)
        for needle in ("STAGED / QUEUED", "fable · 1", "opus · 2", "Theme tokens", f"waits on {self.a}"):
            self.assertIn(needle, s)
        b, c, a = self.card(self.b), self.card(self.c), self.card(self.a)
        self.assertEqual((b["lane"], b["deps"], b["waiting"], b["prestaged"]), ("fable", [self.a], [self.a], self.tk_b))
        self.assertTrue(b["worktree"].endswith("wt-b"), b["worktree"])
        self.assertEqual((c["waiting"], c.get("ready")), ([self.a, self.b], False))
        self.assertTrue(a.get("ready"))
        rig.click("Theme tokens")
        self.assertIsInstance(rig.ck.sheet, sheets.TaskSheet)
        s = rig.screen()
        for needle in ("DEPENDS ON", self.a, "API schema", "WORKTREE", "wt-b"):
            self.assertIn(needle, s)
        rig.keys("\x1b")

    def test_2_owner_pauses_a_lane_with_the_boards_code(self) -> None:
        rig = self.rig
        rig.ck.tab = "queue"
        rig.click("fable ▶")
        self.assertIsInstance(rig.ck.sheet, sheets.LaneSheet)
        self.assertNotIn("does not have the Queue Deck engine", rig.screen())
        rig.keys("\r")
        self.assertIn("queue pause --project deck --lane fable --owner", rig.screen().replace("\n", " "))
        sh = rig.owner_sheet()
        self.assertTrue(sh.run.ok, sh.run.error)
        lane = next(l for l in self.q()["lanes"] if l["lane"] == "fable")
        self.assertTrue(lane["paused"])
        rig.keys("\x1b")
        self.fresh(lambda: "fable" in deck(rig.board.snap, time.time())["paused"])
        self.assertIn("paused", rig.screen())

    def test_3_wrong_code_changes_nothing(self) -> None:
        rig = self.rig
        rig.ck.tab = "queue"
        rig.ck.sheet = sheets.LaneSheet(rig.ck, "opus", False)
        rig.keys("\r")
        sh = rig.owner_sheet(code="ZZZZ")
        self.assertFalse(sh.run.ok)
        rig.keys("\x1b")
        self.assertFalse(next(l for l in self.q()["lanes"] if l["lane"] == "opus")["paused"])

    def test_4_owner_raises_a_priority(self) -> None:
        rig = self.rig
        rig.ck.tab = "queue"
        rig.ck.sheet = sheets.TaskSheet(rig.ck, self.card(self.c))
        rig.keys("+")
        self.assertIsInstance(rig.ck.sheet, sheets.OwnerSheet)
        self.assertIn(f"queue priority {self.c} 2 --owner", rig.screen().replace("\n", " "))
        self.assertTrue(rig.owner_sheet().run.ok)
        rig.keys("\x1b")
        self.assertEqual(W.fb.cli("task", "show", self.c)["priority"], 2)

    def test_5_verifier_and_head_wake_at_once_and_landing_unlocks(self) -> None:
        fb = W.fb

        def waiter(lane: str, *extra: str) -> subprocess.Popen:
            p = subprocess.Popen([WAIT, "--project", "deck", "--lane", lane, "--timeout", "30", *extra], env=fb.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(self._reap, p)
            return p

        def answer(p: subprocess.Popen, within: float) -> tuple[dict, float]:
            t0 = time.monotonic()
            out, err = p.communicate(timeout=within + 25)
            self.assertEqual(p.returncode, 0, err)
            return json.loads(out), time.monotonic() - t0

        fb.take(self.tk_a, "builder-opus-1", "claude-opus-5-5")
        self.assertEqual(self.state(self.a), "BUILDING")
        # The verifier is already waiting when the build comes in.
        v = waiter("verifier")
        time.sleep(1.0)
        self.assertIsNone(v.poll(), "nothing to verify yet: the verifier is still waiting")
        t0 = time.monotonic()
        fb.submit(self.tk_a, "builder-opus-1")
        got, _ = answer(v, 5)
        woke = time.monotonic() - t0
        self.assertEqual((got["status"], got["task"]["id"]), ("VERIFY_READY", self.a))
        self.assertLess(woke, 3.0, f"the verifier lane woke {woke:.2f}s after the build was submitted")
        self.fresh(lambda: any(c["id"] == self.a for c in deck(self.rig.board.snap, time.time())["cols"]["verify"]))
        # The Head is waiting when Stage 1 passes.
        tk_v = fb.ticket(self.a, "verifier", os.path.join(self.repo, "wt-v"))
        fb.take(tk_v, "verifier-sonnet-1", "claude-sonnet-5-5")
        h = waiter("head")
        time.sleep(1.0)
        self.assertIsNone(h.poll())
        t0 = time.monotonic()
        fb.verdict(self.a, 1, "verifier-sonnet-1", "claude-sonnet-5-5", "PASS")
        got, _ = answer(h, 5)
        woke = time.monotonic() - t0
        self.assertEqual((got["status"], got["task"]["id"]), ("HEAD_REVIEW_READY", self.a))
        self.assertLess(woke, 3.0, f"the Head woke {woke:.2f}s after Stage 1 passed")
        self.fresh(lambda: any(c["id"] == self.a for c in deck(self.rig.board.snap, time.time())["cols"]["head"]))
        # The fable builder waits for its pre-staged job. Its lane is paused: landing A must not hand it out.
        f = waiter("fable", "--claim", "--agent-id", "builder-fable-1", "--model", "claude-fable-5-2", "--specialist", "fable")
        fb.verdict(self.a, 2, "head-test-1", "claude-opus-5-5", "PASS")
        landed = fb.land(self.a)
        self.assertEqual([u["id"] for u in landed["unlocked_tasks"]], [self.b], "landing A unlocks B, and only B")
        self.assertEqual([self.state(t) for t in (self.a, self.b, self.c)], ["LANDED", "QUEUED", "STAGED"])
        time.sleep(1.5)
        self.assertIsNone(f.poll(), "the lane is paused: its builder is not handed the job")
        self.assertEqual(self.ticket(self.tk_b)["status"], "ISSUED")
        self.fresh(lambda: self.card(self.b).get("ready"))
        s = self.rig.screen()
        self.assertIn("READY", s)
        self.assertIn(f"{self.tk_b} pre-staged", s)
        # The Owner resumes the lane from the board: the waiting builder has its next job at once.
        rig = self.rig
        rig.ck.tab = "queue"
        rig.ck.sheet = sheets.LaneSheet(rig.ck, "fable", True)
        rig.keys("\r")
        t0 = time.monotonic()
        self.assertTrue(rig.owner_sheet().run.ok)
        rig.keys("\x1b")
        got, _ = answer(f, 5)
        woke = time.monotonic() - t0
        self.assertEqual((got.get("status"), got.get("claimed"), (got.get("recommended_ticket") or {}).get("id")),
                         ("TICKET_READY", True, self.tk_b), json.dumps(got)[:1500])
        self.assertLess(woke, 4.0, f"the builder had its next ticket {woke:.2f}s after the lane was resumed")
        self.assertEqual(self.state(self.b), "BUILDING")
        self.fresh(lambda: any(c["id"] == self.b for c in deck(rig.board.snap, time.time())["cols"]["building"]))
        self.assertIn("builder-fable-1", rig.screen())


    @staticmethod
    def _reap(p: subprocess.Popen) -> None:
        """A waiter this test started is never left behind, whatever happened."""
        if p.poll() is None:
            p.kill()
        p.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
