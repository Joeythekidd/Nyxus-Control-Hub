"""Queue Deck engine tests: dependencies and STAGED, auto-unlock on LANDED, lanes and Owner pause,
pre-staged tickets under every existing gate, queue show, and the schema v5 -> v6 upgrade."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import (
    DependencyError,
    GateViolationError,
    HeadLeaseError,
    LanePausedError,
    LockViolationError,
    OwnerTTYRequiredError,
    PermissionDeniedError,
    SpecialistViolationError,
    StateTransitionError,
    StrikeLockoutError,
    TaskStagedError,
    ValidationError,
)
from nyxus_board.schema import SCHEMA_VERSION

HEAD = "head-session"
HEAD_MODEL = "gemini-4-neon"
MID = "claude-3-7-sonnet"
FAST = "gemini-2.5-flash"
VERIFIER_MODEL = "grok-3"


def _ok_checks() -> list[dict[str, object]]:
    return [{"command": "python3 -m unittest", "exit_code": 0, "output": "Ran 10 tests OK"}]


def _fail_checks() -> list[dict[str, object]]:
    return [{"command": "python3 -m unittest", "exit_code": 1, "output": "AssertionError in test_x"}]


class QueueDeckBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.repo_dir = Path(self.tmp.name) / "repo"
        self.repo_dir.mkdir()
        self.engine = ControlPlaneEngine(self.db_path)
        self.engine.create_project(project_id="app", name="App", repo_path=str(self.repo_dir))
        self.engine.claim_head(project_id="app", agent_id=HEAD, model=HEAD_MODEL)
        self._sha = 0

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    # -- helpers -------------------------------------------------------
    def _task(self, title: str, *, deps: list[str] | None = None, lane: str | None = None,
              tier: str = "fast", specialist: str | None = None, priority: int = 2) -> dict:
        return self.engine.create_task(
            project_id="app",
            title=title,
            description=f"Do {title}",
            reality_evidence="Checked the repo; not done yet.",
            required_tier=tier,
            specialist_tag=specialist,
            priority=priority,
            agent_id=HEAD,
            depends_on=deps,
            lane=lane,
        )

    def _state(self, task_id: str) -> str:
        return self.engine.get_task(task_id)["state"]

    def _prestage(self, task_id: str, *, role: str = "builder", **kw: object) -> dict:
        params: dict = {
            "task_id": task_id,
            "role": role,
            "worktree_path": str(self.repo_dir / f"wt-{task_id}"),
            "head_agent_id": HEAD,
        }
        if role == "builder":
            params["allowed_write_globs"] = ["src/**"]
        params.update(kw)
        return self.engine.issue_ticket(**params)

    def _build(self, task_id: str, *, builder: str = "builder-1", model: str = MID,
               ticket_id: str | None = None, specialist: str | None = None) -> str:
        """Take (issuing first if needed) and submit a build; returns the commit sha."""
        if ticket_id is None:
            ticket_id = self._prestage(task_id)["id"]
        self.engine.take_ticket(ticket_id=ticket_id, agent_id=builder, model=model, specialist_tag=specialist)
        self._sha += 1
        sha = f"c0ffee{self._sha:06d}"
        self.engine.submit_build(
            ticket_id=ticket_id, agent_id=builder, commit_sha=sha,
            touched_paths=["src/x.py"], diff_summary=f"Built {task_id}",
        )
        return sha

    def _verify(self, task_id: str, sha: str, *, verdict: str = "PASS", verifier: str = "verifier-9") -> dict:
        v_tk = self._prestage(task_id, role="verifier")
        self.engine.take_ticket(ticket_id=v_tk["id"], agent_id=verifier, model=VERIFIER_MODEL)
        return self.engine.submit_verdict(
            task_id=task_id, stage=1, agent_id=verifier, model=VERIFIER_MODEL, verdict=verdict,
            diff_commit_sha=sha, summary="Checked the diff and ran the tests.",
            checks=_ok_checks() if verdict == "PASS" else _fail_checks(),
        )

    def _land(self, task_id: str, **build_kw: object) -> dict:
        """Full gate: build -> independent Stage 1 PASS -> Head Stage 2 PASS -> LANDED."""
        sha = self._build(task_id, **build_kw)
        self._verify(task_id, sha)
        self.engine.submit_verdict(
            task_id=task_id, stage=2, agent_id=HEAD, model=HEAD_MODEL, verdict="PASS",
            diff_commit_sha=sha, summary="Head double-check passed.", checks=_ok_checks(),
        )
        return self.engine.land_task(task_id=task_id, head_agent_id=HEAD, landed_commit_sha=sha)

    def _events(self, event_type: str) -> list[dict]:
        return [e for e in self.engine.list_events(project_id="app", limit=500) if e["event_type"] == event_type]


class DependencyAndStagingTests(QueueDeckBase):
    def test_task_without_dependencies_starts_queued_exactly_as_before(self) -> None:
        t = self._task("plain")
        self.assertEqual(t["state"], "QUEUED")
        self.assertEqual(t["depends_on"], [])
        self.assertEqual(t["lane"], "opus")

    def test_unmet_dependency_stages_and_landing_unlocks_in_the_same_transaction(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        self.assertEqual(b["state"], "STAGED")
        self.assertEqual(b["depends_on"], [a["id"]])
        shown = self.engine.get_task(b["id"])
        self.assertEqual(shown["waiting_on"], [a["id"]])
        self.assertEqual(self.engine.boot(project_id="app")["pipeline_counts"]["STAGED"], 1)

        landed = self._land(a["id"])
        self.assertEqual(landed["state"], "LANDED")
        self.assertEqual([u["id"] for u in landed["unlocked_tasks"]], [b["id"]])
        self.assertEqual(self._state(b["id"]), "QUEUED")

        ev = self._events("TASK_UNSTAGED")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["entity_id"], b["id"])
        self.assertEqual(ev[0]["payload"]["unlocked_by"], a["id"])
        self.assertEqual(ev[0]["payload"]["reason"], "DEPENDENCIES_MET")
        # The unlock is part of the landing: its audit event directly follows TASK_LANDED.
        all_events = self.engine.list_events(project_id="app", limit=500)
        landed_idx = max(i for i, e in enumerate(all_events) if e["event_type"] == "TASK_LANDED")
        self.assertEqual(all_events[landed_idx + 1]["event_type"], "TASK_UNSTAGED")
        self.assertEqual(all_events[landed_idx + 1]["created_at"], all_events[landed_idx]["created_at"])
        self.assertEqual(self.engine.boot(project_id="app")["pipeline_counts"]["STAGED"], 0)

    def test_unlock_and_landing_commit_or_roll_back_together(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        sha = self._build(a["id"])
        self._verify(a["id"], sha)
        self.engine.submit_verdict(task_id=a["id"], stage=2, agent_id=HEAD, model=HEAD_MODEL, verdict="PASS",
                                   diff_commit_sha=sha, summary="ok", checks=_ok_checks())

        def boom(**_kw: object) -> list:
            raise RuntimeError("unlock failed")

        real = self.engine._unstage_ready_tasks_in_tx
        self.engine._unstage_ready_tasks_in_tx = boom
        try:
            with self.assertRaises(RuntimeError):
                self.engine.land_task(task_id=a["id"], head_agent_id=HEAD, landed_commit_sha=sha)
        finally:
            self.engine._unstage_ready_tasks_in_tx = real
        # One transaction: if the unlock cannot happen, the landing did not happen either.
        self.assertEqual(self._state(a["id"]), "STAGE_2_HEAD")
        self.assertEqual(self._state(b["id"]), "STAGED")
        self.assertEqual(self._events("TASK_LANDED"), [])

        self.engine.land_task(task_id=a["id"], head_agent_id=HEAD, landed_commit_sha=sha)
        self.assertEqual((self._state(a["id"]), self._state(b["id"])), ("LANDED", "QUEUED"))

    def test_janitor_releases_a_task_left_staged_by_an_out_of_band_landing(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        self.assertEqual(self.engine.sweep_maintenance()["unstaged_tasks"], [])  # nothing to heal normally
        # An older nyx-board (no Queue Deck) lands A straight in the database: nothing unlocks B.
        raw = sqlite3.connect(self.db_path)
        try:
            raw.execute("UPDATE tasks SET state = 'LANDED' WHERE id = ?", (a["id"],))
            raw.commit()
        finally:
            raw.close()
        self.assertEqual(self._state(b["id"]), "STAGED")
        self.assertEqual(self.engine.sweep_maintenance()["unstaged_tasks"], [b["id"]])
        self.assertEqual(self._state(b["id"]), "QUEUED")
        ev = self._events("TASK_UNSTAGED")
        self.assertEqual((ev[0]["actor_id"], ev[0]["payload"]["unlocked_by"]), ("janitor", None))

    def test_dependency_that_already_landed_does_not_stage(self) -> None:
        a = self._task("A")
        self._land(a["id"])
        b = self._task("B", deps=[a["id"]])
        self.assertEqual(b["state"], "QUEUED")
        self.assertEqual(self.engine.get_task(b["id"])["waiting_on"], [])

    def test_chain_a_b_c_unlocks_one_link_at_a_time(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        c = self._task("C", deps=[b["id"]])
        self.assertEqual((b["state"], c["state"]), ("STAGED", "STAGED"))

        self._land(a["id"])
        self.assertEqual(self._state(b["id"]), "QUEUED")
        self.assertEqual(self._state(c["id"]), "STAGED")

        self._land(b["id"])
        self.assertEqual(self._state(c["id"]), "QUEUED")
        self.assertEqual(
            [(e["entity_id"], e["payload"]["unlocked_by"]) for e in self._events("TASK_UNSTAGED")],
            [(b["id"], a["id"]), (c["id"], b["id"])],
        )

    def test_diamond_unlocks_only_when_both_branches_landed(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        c = self._task("C", deps=[a["id"]])
        d = self._task("D", deps=[b["id"], c["id"]])

        landed_a = self._land(a["id"])
        self.assertEqual(sorted(u["id"] for u in landed_a["unlocked_tasks"]), [b["id"], c["id"]])
        self.assertEqual(self._state(d["id"]), "STAGED")

        landed_b = self._land(b["id"])
        self.assertEqual(landed_b["unlocked_tasks"], [])
        self.assertEqual(self._state(d["id"]), "STAGED")
        self.assertEqual(self.engine.get_task(d["id"])["waiting_on"], [c["id"]])

        landed_c = self._land(c["id"])
        self.assertEqual([u["id"] for u in landed_c["unlocked_tasks"]], [d["id"]])
        self.assertEqual(self._state(d["id"]), "QUEUED")
        d_event = [e for e in self._events("TASK_UNSTAGED") if e["entity_id"] == d["id"]]
        self.assertEqual(d_event[0]["payload"]["unlocked_by"], c["id"])

    def test_unknown_foreign_and_self_dependencies_are_rejected(self) -> None:
        a = self._task("A")
        with self.assertRaises(DependencyError):
            self._task("B", deps=["T-9999"])
        with self.assertRaises(DependencyError):
            self._task("B", deps=[""])

        self.engine.create_project(project_id="other", name="Other", repo_path=str(self.repo_dir))
        self.engine.claim_head(project_id="other", agent_id=HEAD, model=HEAD_MODEL)
        foreign = self.engine.create_task(
            project_id="other", title="X", description="", reality_evidence="checked", agent_id=HEAD
        )
        with self.assertRaises(DependencyError) as ctx:
            self._task("B", deps=[foreign["id"]])
        self.assertIn("own project", ctx.exception.message)

        with self.assertRaises(DependencyError) as ctx:
            self.engine.set_task_dependencies(task_id=a["id"], depends_on=[a["id"]], agent_id=HEAD)
        self.assertEqual(ctx.exception.code, "DEPENDENCY_CYCLE")
        # Nothing was created or changed by the refused calls.
        self.assertEqual([t["id"] for t in self.engine.list_tasks(project_id="app")], [a["id"]])
        self.assertEqual(self.engine.get_task(a["id"])["depends_on"], [])

    def test_cycles_are_rejected_and_leave_the_graph_untouched(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        c = self._task("C", deps=[b["id"]])
        # A -> C would close the loop A -> C -> B -> A.
        with self.assertRaises(DependencyError) as ctx:
            self.engine.set_task_dependencies(task_id=a["id"], depends_on=[c["id"]], agent_id=HEAD)
        self.assertEqual(ctx.exception.code, "DEPENDENCY_CYCLE")
        self.assertEqual(ctx.exception.details["cycle"][0], a["id"])
        self.assertEqual(ctx.exception.details["cycle"][-1], a["id"])
        # Two-node loop as well.
        with self.assertRaises(DependencyError):
            self.engine.set_task_dependencies(task_id=a["id"], depends_on=[b["id"]], agent_id=HEAD)
        self.assertEqual(self.engine.get_task(a["id"])["depends_on"], [])
        self.assertEqual(self._state(a["id"]), "QUEUED")
        self.assertEqual(self._events("TASK_DEPENDENCIES_CHANGED"), [])

    def test_superseded_dependency_never_unlocks_and_is_surfaced_to_head(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        closed = self.engine.close_superseded(
            task_id=a["id"], close_evidence="Replaced by a different approach.", agent_id=HEAD
        )
        self.assertEqual(closed["state"], "SUPERSEDED")
        self.assertEqual(closed["blocked_dependants"], [b["id"]])

        # B is NOT unlocked: still STAGED, and the block is visible everywhere Head looks.
        self.assertEqual(self._state(b["id"]), "STAGED")
        self.assertEqual(self._events("TASK_UNSTAGED"), [])
        shown = self.engine.get_task(b["id"])
        self.assertEqual(shown["waiting_on"], [a["id"]])
        self.assertEqual(shown["blocked_by"], [a["id"]])
        ev = self._events("DEPENDENCY_SUPERSEDED")
        self.assertEqual([(e["entity_id"], e["payload"]["superseded_task_id"]) for e in ev], [(b["id"], a["id"])])
        alerts = [al for al in self.engine.list_alerts(project_id="app") if al["alert_type"] == "DEPENDENCY_SUPERSEDED"]
        self.assertEqual(len(alerts), 1)
        self.assertIn(b["id"], alerts[0]["summary"])
        deck_row = next(t for t in self.engine.queue_show(project_id="app")["tasks"] if t["id"] == b["id"])
        self.assertEqual(deck_row["blocked_by"], [a["id"]])

        # A new task may not depend on something that can never land.
        with self.assertRaises(DependencyError):
            self._task("C", deps=[a["id"]])

        # Head decides: re-point B at the replacement task.
        replacement = self._task("A2")
        moved = self.engine.set_task_dependencies(task_id=b["id"], depends_on=[replacement["id"]], agent_id=HEAD)
        self.assertEqual((moved["state"], moved["blocked_by"]), ("STAGED", []))
        self._land(replacement["id"])
        self.assertEqual(self._state(b["id"]), "QUEUED")

    def test_head_can_drop_a_dependency_which_unlocks_at_once(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        out = self.engine.set_task_dependencies(task_id=b["id"], depends_on=[], agent_id=HEAD)
        self.assertEqual((out["state"], out["depends_on"]), ("QUEUED", []))
        ev = self._events("TASK_UNSTAGED")
        self.assertEqual(ev[0]["payload"]["unlocked_by"], None)

    def test_adding_an_unmet_dependency_restages_a_queued_task(self) -> None:
        a = self._task("A")
        b = self._task("B")
        self.assertEqual(b["state"], "QUEUED")
        out = self.engine.set_task_dependencies(task_id=b["id"], depends_on=[a["id"]], agent_id=HEAD)
        self.assertEqual((out["state"], out["waiting_on"]), ("STAGED", [a["id"]]))
        self.assertEqual(self._events("TASK_STAGED")[0]["entity_id"], b["id"])
        # Dependencies cannot be rearranged once the work is under way, and only by Head/Owner.
        with self.assertRaises(HeadLeaseError):
            self.engine.set_task_dependencies(task_id=b["id"], depends_on=[], agent_id="some-builder")
        tk = self._prestage(a["id"])
        self.engine.take_ticket(ticket_id=tk["id"], agent_id="builder-1", model=MID)
        with self.assertRaises(StateTransitionError):
            self.engine.set_task_dependencies(task_id=a["id"], depends_on=[], agent_id=HEAD)

    def test_held_task_returns_to_staged_not_queued_while_dependencies_are_open(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        self.engine.hold_task(task_id=b["id"], reason="Needs a design decision", agent_id=HEAD)
        self.assertEqual(self._state(b["id"]), "HELD")
        self.assertEqual(self.engine.unhold_task(task_id=b["id"], note="Decided", agent_id=HEAD)["state"], "STAGED")

        # Held again, dependency lands meanwhile: a HELD task is not auto-released...
        self.engine.hold_task(task_id=b["id"], reason="Second thoughts", agent_id=HEAD)
        self._land(a["id"])
        self.assertEqual(self._state(b["id"]), "HELD")
        # ...and unholding it now goes straight to QUEUED.
        self.assertEqual(self.engine.unhold_task(task_id=b["id"], note="Go", agent_id=HEAD)["state"], "QUEUED")

    def test_lane_is_explicit_or_derived_from_specialist_with_opus_default(self) -> None:
        self.assertEqual(self._task("generic", tier="flagship")["lane"], "opus")
        self.assertEqual(self._task("generic fast", tier="fast")["lane"], "opus")
        self.assertEqual(self._task("theme", specialist="fable")["lane"], "fable")
        self.assertEqual(self._task("for codex", lane="Codex")["lane"], "codex")
        self.assertEqual(self._task("fable task in codex lane", specialist="fable", lane="codex")["lane"], "codex")
        for bad in ("Bad Lane!", "verifier", "head", "any", "x" * 40):
            with self.assertRaises(ValidationError, msg=bad):
                self._task("bad", lane=bad)
        listed = {t["title"]: t["lane"] for t in self.engine.list_tasks(project_id="app")}
        self.assertEqual(listed["theme"], "fable")
        self.assertEqual(listed["for codex"], "codex")


class PreStagedTicketTests(QueueDeckBase):
    def test_prestaged_ticket_is_not_takeable_while_staged_and_is_right_after_unlock(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        tk = self._prestage(b["id"])
        self.assertEqual(tk["status"], "ISSUED")
        self.assertEqual(self._state(b["id"]), "STAGED")  # issuing does not move the task

        with self.assertRaises(TaskStagedError) as ctx:
            self.engine.take_ticket(ticket_id=tk["id"], agent_id="builder-2", model=MID)
        self.assertEqual(ctx.exception.details["waiting_on"], [a["id"]])
        self.assertEqual(self.engine.list_tickets(task_id=b["id"])[0]["status"], "ISSUED")
        self.assertEqual(self._state(b["id"]), "STAGED")
        # Not handed out by the queue either, with or without --claim.
        for claim in (False, True):
            res = self.engine.queue_next(project_id="app", lane="opus", claim=claim,
                                         agent_id="builder-2", model=MID)
            self.assertEqual(res["status"], "WAIT_AGAIN", res)
        # A STAGED task cannot be assigned directly either.
        c = self._task("C", deps=[a["id"]])
        with self.assertRaises(TaskStagedError):
            self._prestage(c["id"], assigned_agent_id="builder-2", assigned_model=MID)

        landed = self._land(a["id"])
        self.assertEqual(landed["unlocked_tasks"][0]["ticket"], tk["id"])
        self.assertEqual(self._events("TASK_UNSTAGED")[0]["payload"]["prestaged_ticket_id"], tk["id"])

        taken = self.engine.take_ticket(ticket_id=tk["id"], agent_id="builder-2", model=MID)
        self.assertEqual(taken["status"], "ACTIVE")
        self.assertEqual(self._state(b["id"]), "BUILDING")

    def test_ticket_can_be_prestaged_for_a_queued_task_and_claimed_in_priority_order(self) -> None:
        low = self._task("low", priority=3)
        urgent = self._task("urgent", priority=1)
        tk_low = self._prestage(low["id"])
        tk_urgent = self._prestage(urgent["id"])
        peek = self.engine.queue_next(project_id="app", lane="opus")
        self.assertEqual(peek["status"], "TICKET_READY")
        self.assertFalse(peek["claimed"])
        self.assertEqual(peek["recommended_ticket"]["id"], tk_urgent["id"])
        self.assertEqual(peek["all_matching_tickets"], [tk_urgent["id"], tk_low["id"]])
        self.assertEqual(self.engine.list_tickets(task_id=urgent["id"])[0]["status"], "ISSUED")  # a look takes nothing

        got = self.engine.queue_next(project_id="app", lane="opus", claim=True, agent_id="builder-1", model=MID)
        self.assertTrue(got["claimed"])
        self.assertEqual(got["recommended_ticket"]["id"], tk_urgent["id"])
        self.assertEqual(got["recommended_ticket"]["status"], "ACTIVE")
        self.assertEqual(got["recommended_ticket"]["assigned_agent_id"], "builder-1")
        self.assertEqual(self._state(urgent["id"]), "BUILDING")
        # The Owner (or Head) bumps the other one; it is next.
        self.engine.set_task_priority(task_id=low["id"], priority=1, owner_tty=True)
        nxt = self.engine.queue_next(project_id="app", lane="opus", claim=True, agent_id="builder-2", model=MID)
        self.assertEqual(nxt["recommended_ticket"]["id"], tk_low["id"])

    def test_prestaged_ticket_clock_starts_at_unlock_not_at_issue(self) -> None:
        now = [datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)]
        clocked = ControlPlaneEngine(Path(self.tmp.name) / "clock.db", clock=lambda: now[0])
        try:
            clocked.create_project(project_id="app", name="App", repo_path=str(self.repo_dir))
            clocked.claim_head(project_id="app", agent_id=HEAD, model=HEAD_MODEL)

            def mk(title: str, deps: list[str] | None = None) -> dict:
                return clocked.create_task(project_id="app", title=title, description="", reality_evidence="checked",
                                           required_tier="fast", agent_id=HEAD, depends_on=deps)

            a = mk("A")
            b = mk("B", [a["id"]])
            tk = clocked.issue_ticket(task_id=b["id"], role="builder", worktree_path=str(self.repo_dir / "wt-b"),
                                      head_agent_id=HEAD, allowed_write_globs=["src/**"], ttl_seconds=600)
            # Three hours pass with B still STAGED: the dormant ticket must not expire.
            now[0] += timedelta(hours=3)
            self.assertEqual(clocked.sweep_maintenance()["expired_tickets"], [])
            self.assertEqual(clocked.list_tickets(task_id=b["id"])[0]["status"], "ISSUED")

            clocked.claim_head(project_id="app", agent_id=HEAD, model=HEAD_MODEL)  # the lease lapsed meanwhile
            b_tk = clocked.issue_ticket(task_id=a["id"], role="builder", worktree_path=str(self.repo_dir / "wt-a"),
                                        head_agent_id=HEAD, allowed_write_globs=["src/**"],
                                        assigned_agent_id="builder-1", assigned_model=MID)
            clocked.submit_build(ticket_id=b_tk["id"], agent_id="builder-1", commit_sha="abc123",
                                 touched_paths=["src/x.py"], diff_summary="A")
            clocked.issue_ticket(task_id=a["id"], role="verifier", worktree_path=str(self.repo_dir / "wt-a"),
                                 head_agent_id=HEAD, assigned_agent_id="verifier-9", assigned_model=VERIFIER_MODEL)
            for stage, agent, model in ((1, "verifier-9", VERIFIER_MODEL), (2, HEAD, HEAD_MODEL)):
                clocked.submit_verdict(task_id=a["id"], stage=stage, agent_id=agent, model=model, verdict="PASS",
                                       diff_commit_sha="abc123", summary="ok", checks=_ok_checks())
            clocked.land_task(task_id=a["id"], head_agent_id=HEAD, landed_commit_sha="abc123")

            # Unlocked: the ticket has its full 10 minutes from the landing, not from three hours ago.
            fresh = clocked.list_tickets(task_id=b["id"])[0]
            self.assertEqual(fresh["status"], "ISSUED")
            self.assertEqual(fresh["id"], tk["id"])
            self.assertEqual(datetime.fromisoformat(fresh["expires_at"]), now[0] + timedelta(seconds=600))
            now[0] += timedelta(seconds=599)
            self.assertEqual(clocked.sweep_maintenance()["expired_tickets"], [])
            now[0] += timedelta(seconds=2)
            self.assertEqual(clocked.sweep_maintenance()["expired_tickets"], [tk["id"]])
        finally:
            clocked.close()

    def test_three_party_gate_still_applies_to_a_prestaged_verifier_ticket(self) -> None:
        a = self._task("A")
        # Without --prestage the old rule stands: no verifier ticket before a build is submitted.
        with self.assertRaises(StateTransitionError):
            self._prestage(a["id"], role="verifier")
        b_tk = self._prestage(a["id"])
        v_tk = self._prestage(a["id"], role="verifier", prestage=True)
        self.assertEqual(v_tk["status"], "ISSUED")

        # Dormant until the build exists.
        with self.assertRaises(StateTransitionError):
            self.engine.take_ticket(ticket_id=v_tk["id"], agent_id="verifier-9", model=VERIFIER_MODEL)
        self.assertEqual(self.engine.queue_next(project_id="app", lane="verifier")["status"], "WAIT_AGAIN")

        self._build(a["id"], builder="builder-1", ticket_id=b_tk["id"])
        self.assertEqual(self._state(a["id"]), "STAGE_1_VERIFY")

        # Stage 1 verifier must differ from the Builder...
        with self.assertRaises(GateViolationError):
            self.engine.take_ticket(ticket_id=v_tk["id"], agent_id="builder-1", model=VERIFIER_MODEL)
        # ...and from the Head.
        with self.assertRaises(GateViolationError):
            self.engine.take_ticket(ticket_id=v_tk["id"], agent_id=HEAD, model=HEAD_MODEL)
        # The queue's --claim goes through the same gate: the builder cannot claim its own verification.
        res = self.engine.queue_next(project_id="app", lane="verifier", claim=True,
                                     agent_id="builder-1", model=VERIFIER_MODEL)
        self.assertEqual(res["status"], "WAIT_AGAIN")
        self.assertEqual(res["skipped"][0]["code"], "GATE_VIOLATION")
        self.assertEqual(self.engine.list_tickets(task_id=a["id"], status="ISSUED")[0]["id"], v_tk["id"])

        ok = self.engine.queue_next(project_id="app", lane="verifier", claim=True,
                                    agent_id="verifier-9", model=VERIFIER_MODEL)
        self.assertEqual(ok["status"], "TICKET_READY")
        self.assertTrue(ok["claimed"])
        self.assertEqual(ok["recommended_ticket"]["id"], v_tk["id"])
        self.assertEqual(ok["builder_agent_id"], "builder-1")
        # A verifier ticket can never be pre-staged for a finished or held task.
        self.engine.hold_task(task_id=self._task("held")["id"], reason="x", agent_id=HEAD)
        held_id = [t["id"] for t in self.engine.list_tasks(project_id="app", state="HELD")][0]
        with self.assertRaises(StateTransitionError):
            self._prestage(held_id, role="verifier", prestage=True)

    def test_specialist_isolation_still_applies_to_a_prestaged_ticket(self) -> None:
        a = self._task("A")
        fable = self._task("theme", deps=[a["id"]], specialist="fable")
        self.assertEqual((fable["state"], fable["lane"]), ("STAGED", "fable"))
        # Dispatching it under another specialist tag still needs the Owner's token.
        with self.assertRaises(SpecialistViolationError):
            self._prestage(fable["id"], specialist_tag="other")
        tk = self._prestage(fable["id"])
        self.assertEqual(tk["specialist_tag"], "fable")
        self._land(a["id"])

        with self.assertRaises(SpecialistViolationError):
            self.engine.take_ticket(ticket_id=tk["id"], agent_id="opus-1", model="claude-opus-4-6")
        with self.assertRaises(SpecialistViolationError):
            self.engine.take_ticket(ticket_id=tk["id"], agent_id="opus-1", model="claude-opus-4-6",
                                    specialist_tag="other")
        # The generic lane never sees it; a non-specialist claim on the fable lane is skipped, not served.
        self.assertEqual(self.engine.queue_next(project_id="app", lane="opus")["status"], "ALL_DONE")
        res = self.engine.queue_next(project_id="app", lane="fable", claim=True,
                                     agent_id="opus-1", model="claude-opus-4-6")
        self.assertEqual(res["status"], "WAIT_AGAIN")
        self.assertEqual(res["skipped"][0]["code"], "SPECIALIST_VIOLATION")
        # And a specialist may not wander into an untagged task.
        plain = self._task("plain")
        plain_tk = self._prestage(plain["id"])
        with self.assertRaises(SpecialistViolationError):
            self.engine.take_ticket(ticket_id=plain_tk["id"], agent_id="fable-1", model="claude-opus-4-6",
                                    specialist_tag="fable")

        got = self.engine.queue_next(project_id="app", lane="fable", claim=True, agent_id="fable-1",
                                     model="claude-opus-4-6", specialist_tag="fable")
        self.assertTrue(got["claimed"])
        self.assertEqual(got["recommended_ticket"]["id"], tk["id"])

    def test_tier_check_and_two_strike_lockout_still_apply_to_prestaged_tickets(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]], tier="mid")
        tk = self._prestage(b["id"])
        self._land(a["id"])
        # Model tier: a fast model cannot take a mid task, pre-staged or not.
        with self.assertRaises(PermissionDeniedError):
            self.engine.take_ticket(ticket_id=tk["id"], agent_id="fast-1", model=FAST)
        res = self.engine.queue_next(project_id="app", lane="opus", claim=True, agent_id="fast-1", model=FAST)
        self.assertEqual((res["status"], res["skipped"][0]["code"]), ("WAIT_AGAIN", "PERMISSION_DENIED"))
        with self.assertRaises(ValidationError):  # an unknown model is an error, not a silent skip
            self.engine.queue_next(project_id="app", lane="opus", claim=True, agent_id="x", model="mystery-model-9")

        # Two strikes by mid-builder lock out that agent and its tier.
        for n in (1, 2):
            sha = self._build(b["id"], builder="mid-builder", model=MID, ticket_id=tk["id"] if n == 1 else None)
            out = self._verify(b["id"], sha, verdict="FAIL")
        self.assertEqual(out["task"]["strike_count"], 2)
        self.assertEqual(out["task"]["state"], "QUEUED")
        self.assertIn("mid-builder", out["task"]["locked_out_agents"])
        self.assertIn("mid", out["task"]["locked_out_tiers"])

        retry = self._prestage(b["id"])  # Head pre-stages the cycle 3 ticket
        with self.assertRaises(StrikeLockoutError):
            self.engine.take_ticket(ticket_id=retry["id"], agent_id="mid-builder", model="claude-opus-4-6")
        with self.assertRaises(StrikeLockoutError):
            self.engine.take_ticket(ticket_id=retry["id"], agent_id="fresh-mid", model=MID)
        res = self.engine.queue_next(project_id="app", lane="opus", claim=True,
                                     agent_id="mid-builder", model="claude-opus-4-6")
        self.assertEqual((res["status"], res["skipped"][0]["code"]), ("WAIT_AGAIN", "STRIKE_LOCKOUT"))
        self.assertEqual(self.engine.list_tickets(task_id=b["id"], status="ISSUED")[0]["id"], retry["id"])

        ok = self.engine.queue_next(project_id="app", lane="opus", claim=True,
                                    agent_id="flagship-1", model="claude-opus-4-6")
        self.assertTrue(ok["claimed"])
        self.assertEqual(ok["recommended_ticket"]["cycle_number"], 3)

    def test_hard_locks_still_block_a_build_from_a_prestaged_ticket(self) -> None:
        self.engine.add_lock(project_id="app", zone="SYSTEM", pattern="boot/**", requires_flagship=True,
                             description="Boot configs", agent_id=HEAD)
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        tk = self.engine.issue_ticket(task_id=b["id"], role="builder", worktree_path=str(self.repo_dir / "wt-b"),
                                      head_agent_id=HEAD, allowed_write_globs=["src/**", "boot/**"])
        self._land(a["id"])
        self.engine.take_ticket(ticket_id=tk["id"], agent_id="builder-2", model=MID)
        with self.assertRaises(LockViolationError):
            self.engine.submit_build(ticket_id=tk["id"], agent_id="builder-2", commit_sha="bad001",
                                     touched_paths=["boot/init.conf"], diff_summary="Touches a locked zone")
        self.assertEqual(self._state(b["id"]), "BUILDING")

    def test_only_one_open_builder_ticket_per_task_even_when_prestaged(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]])
        self._prestage(b["id"])
        with self.assertRaises(Exception) as ctx:
            self._prestage(b["id"])
        self.assertEqual(getattr(ctx.exception, "code", None), "CONFLICT")
        with self.assertRaises(HeadLeaseError):  # and only the signed-in Head may pre-stage
            self.engine.issue_ticket(task_id=a["id"], role="builder", worktree_path="/tmp/x",
                                     head_agent_id="not-the-head", allowed_write_globs=["src/**"])


class LanePauseAndPriorityTests(QueueDeckBase):
    def test_pause_and_resume_are_owner_only(self) -> None:
        for paused in (True, False):
            with self.assertRaises(OwnerTTYRequiredError):
                self.engine.set_lane_pause(project_id="app", lane="opus", paused=paused)
        self.assertEqual(self.engine.queue_show(project_id="app")["lanes"], [])
        self.assertEqual(self._events("LANE_PAUSED"), [])
        with self.assertRaises(ValidationError):
            self.engine.set_lane_pause(project_id="app", lane="head", paused=True, owner_tty=True)
        with self.assertRaises(ValidationError):
            self.engine.set_lane_pause(project_id="app", lane="any", paused=True, owner_tty=True)

    def test_paused_lane_hands_out_nothing_and_resume_restores_it(self) -> None:
        opus_task = self._task("generic")
        fable_task = self._task("theme", specialist="fable")
        opus_tk = self._prestage(opus_task["id"])
        fable_tk = self._prestage(fable_task["id"])

        paused = self.engine.set_lane_pause(project_id="app", lane="opus", paused=True,
                                            reason="Out of budget until 5 PM", owner_tty=True)
        self.assertEqual((paused["paused"], paused["pause_reason"], paused["paused_by"]),
                         (True, "Out of budget until 5 PM", "owner"))
        self.assertIsNotNone(paused["paused_at"])

        # Nothing leaves the paused lane: not by take, not by the queue, not by direct assignment.
        with self.assertRaises(LanePausedError) as ctx:
            self.engine.take_ticket(ticket_id=opus_tk["id"], agent_id="builder-1", model=MID)
        self.assertEqual(ctx.exception.details["lane"], "opus")
        for claim in (False, True):
            res = self.engine.queue_next(project_id="app", lane="opus", claim=claim, agent_id="builder-1", model=MID)
            self.assertEqual(res["status"], "LANE_PAUSED", res)
            self.assertEqual(res["pause_reason"], "Out of budget until 5 PM")
            self.assertEqual(res["held_back_tickets"], [opus_tk["id"]])
            self.assertNotIn("recommended_ticket", res)
        another = self._task("generic 2")
        with self.assertRaises(LanePausedError):
            self._prestage(another["id"], assigned_agent_id="builder-1", assigned_model=MID)
        self.assertEqual(self.engine.list_tickets(task_id=opus_task["id"])[0]["status"], "ISSUED")
        self.assertEqual(self._state(opus_task["id"]), "QUEUED")
        # Head can still pre-stage inside a paused lane (issuing is not handing out).
        self.assertEqual(self._prestage(another["id"])["status"], "ISSUED")

        # Other lanes carry on; `any` skips the paused lane.
        any_res = self.engine.queue_next(project_id="app", lane="any")
        self.assertEqual(any_res["recommended_ticket"]["id"], fable_tk["id"])
        got = self.engine.queue_next(project_id="app", lane="fable", claim=True, agent_id="fable-1",
                                     model="claude-opus-4-6", specialist_tag="fable")
        self.assertTrue(got["claimed"])
        self.assertEqual(self.engine.queue_next(project_id="app", lane="any")["status"], "LANE_PAUSED")

        deck = {ln["lane"]: ln for ln in self.engine.queue_show(project_id="app")["lanes"]}
        self.assertTrue(deck["opus"]["paused"])
        self.assertEqual(deck["opus"]["pause_reason"], "Out of budget until 5 PM")
        self.assertFalse(deck["fable"]["paused"])
        self.assertIsNone(deck["fable"]["paused_at"])

        resumed = self.engine.set_lane_pause(project_id="app", lane="opus", paused=False, owner_tty=True)
        self.assertEqual((resumed["paused"], resumed["pause_reason"], resumed["paused_at"]), (False, None, None))
        res = self.engine.queue_next(project_id="app", lane="opus", claim=True, agent_id="builder-1", model=MID)
        self.assertEqual(res["status"], "TICKET_READY")
        self.assertEqual(res["recommended_ticket"]["id"], opus_tk["id"])
        self.assertEqual([e["event_type"] for e in self.engine.list_events(project_id="app", limit=500)
                          if e["event_type"].startswith("LANE_")], ["LANE_PAUSED", "LANE_RESUMED"])

    def test_pausing_the_verifier_lane_holds_stage_one_hand_out(self) -> None:
        a = self._task("A")
        sha = self._build(a["id"])
        v_tk = self._prestage(a["id"], role="verifier")
        self.engine.set_lane_pause(project_id="app", lane="verifier", paused=True, reason="hold", owner_tty=True)
        with self.assertRaises(LanePausedError):
            self.engine.take_ticket(ticket_id=v_tk["id"], agent_id="verifier-9", model=VERIFIER_MODEL)
        self.assertEqual(self.engine.queue_next(project_id="app", lane="verifier")["status"], "LANE_PAUSED")
        self.engine.set_lane_pause(project_id="app", lane="verifier", paused=False, owner_tty=True)
        self.engine.take_ticket(ticket_id=v_tk["id"], agent_id="verifier-9", model=VERIFIER_MODEL)
        self.assertEqual(sha[:6], "c0ffee")

    def test_work_already_building_is_not_interrupted_by_a_pause(self) -> None:
        a = self._task("A")
        tk = self._prestage(a["id"])
        self.engine.take_ticket(ticket_id=tk["id"], agent_id="builder-1", model=MID)
        self.engine.set_lane_pause(project_id="app", lane="opus", paused=True, owner_tty=True)
        out = self.engine.submit_build(ticket_id=tk["id"], agent_id="builder-1", commit_sha="abc999",
                                       touched_paths=["src/x.py"], diff_summary="done")
        self.assertEqual(out["task"]["state"], "STAGE_1_VERIFY")

    def test_head_cannot_move_a_task_around_an_owner_pause(self) -> None:
        a = self._task("A")
        moved = self.engine.set_task_lane(task_id=a["id"], lane="codex", agent_id=HEAD)
        self.assertEqual(moved["lane"], "codex")
        self.assertEqual(self.engine.set_task_lane(task_id=a["id"], lane=None, agent_id=HEAD)["lane"], "opus")
        self.engine.set_lane_pause(project_id="app", lane="opus", paused=True, owner_tty=True)
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.set_task_lane(task_id=a["id"], lane="codex", agent_id=HEAD)
        self.assertEqual(self.engine.get_task(a["id"])["lane"], "opus")
        self.assertEqual(self.engine.set_task_lane(task_id=a["id"], lane="codex", owner_tty=True)["lane"], "codex")

    def test_priority_bump_is_owner_or_active_head_only(self) -> None:
        a = self._task("A", priority=3)
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.set_task_priority(task_id=a["id"], priority=1)
        with self.assertRaises(HeadLeaseError):
            self.engine.set_task_priority(task_id=a["id"], priority=1, agent_id="some-builder")
        with self.assertRaises(ValidationError):
            self.engine.set_task_priority(task_id=a["id"], priority=7, owner_tty=True)
        self.assertEqual(self.engine.get_task(a["id"])["priority"], 3)
        self.assertEqual(self.engine.set_task_priority(task_id=a["id"], priority=1, owner_tty=True)["priority"], 1)
        self.assertEqual(self.engine.set_task_priority(task_id=a["id"], priority=2, agent_id=HEAD)["priority"], 2)
        ev = self._events("TASK_PRIORITY_CHANGED")
        self.assertEqual([(e["actor_type"], e["payload"]["previous"], e["payload"]["priority"]) for e in ev],
                         [("owner", 3, 1), ("head", 1, 2)])


class QueueShowTests(QueueDeckBase):
    LANE_KEYS = {"lane", "paused", "pause_reason", "paused_at", "staged", "ready", "building"}
    TASK_KEYS = {"id", "state", "lane", "priority", "depends_on", "waiting_on", "ticket", "worktree"}

    def test_queue_show_matches_the_ui_contract(self) -> None:
        a = self._task("A", priority=1)
        b = self._task("B", deps=[a["id"]], specialist="fable")
        c = self._task("C", lane="codex")
        done = self._task("done")
        self._land(done["id"])
        b_tk = self._prestage(b["id"])
        c_tk = self._prestage(c["id"])
        self.engine.take_ticket(ticket_id=c_tk["id"], agent_id="codex-1", model="gpt-5-codex")

        deck = self.engine.queue_show(project_id="app")
        self.assertEqual(set(deck), {"project_id", "lanes", "tasks"})
        self.assertEqual(deck["project_id"], "app")
        for ln in deck["lanes"]:
            self.assertLessEqual(self.LANE_KEYS, set(ln))
        for t in deck["tasks"]:
            self.assertLessEqual(self.TASK_KEYS, set(t))
        lanes = {ln["lane"]: {k: ln[k] for k in self.LANE_KEYS} for ln in deck["lanes"]}
        self.assertEqual(lanes, {
            "codex": {"lane": "codex", "paused": False, "pause_reason": None, "paused_at": None,
                      "staged": 0, "ready": 0, "building": 1},
            "fable": {"lane": "fable", "paused": False, "pause_reason": None, "paused_at": None,
                      "staged": 1, "ready": 0, "building": 0},
            "opus": {"lane": "opus", "paused": False, "pause_reason": None, "paused_at": None,
                     "staged": 0, "ready": 1, "building": 0},
        })
        tasks = {t["id"]: {k: t[k] for k in self.TASK_KEYS} for t in deck["tasks"]}
        self.assertEqual(set(tasks), {a["id"], b["id"], c["id"]})  # LANDED work is not on the deck
        self.assertEqual(tasks[a["id"]], {"id": a["id"], "state": "QUEUED", "lane": "opus", "priority": 1,
                                         "depends_on": [], "waiting_on": [], "ticket": None, "worktree": None})
        self.assertEqual(tasks[b["id"]], {"id": b["id"], "state": "STAGED", "lane": "fable", "priority": 2,
                                         "depends_on": [a["id"]], "waiting_on": [a["id"]],
                                         "ticket": b_tk["id"], "worktree": b_tk["worktree_path"]})
        # `ticket` is the pre-staged ISSUED ticket only; a task being built reports its worktree.
        self.assertEqual(tasks[c["id"]], {"id": c["id"], "state": "BUILDING", "lane": "codex", "priority": 2,
                                         "depends_on": [], "waiting_on": [], "ticket": None,
                                         "worktree": c_tk["worktree_path"]})
        extras = {t["id"]: t for t in deck["tasks"]}
        self.assertEqual(extras[c["id"]]["active_ticket"], c_tk["id"])
        self.assertFalse(extras[b["id"]]["ticket_ready"])
        self.assertEqual(deck["tasks"][0]["id"], a["id"])  # priority 1 first

        self._land(a["id"])
        after = {t["id"]: t for t in self.engine.queue_show(project_id="app")["tasks"]}
        self.assertEqual((after[b["id"]]["state"], after[b["id"]]["waiting_on"], after[b["id"]]["ticket_ready"]),
                         ("QUEUED", [], True))
        self.assertEqual(after[b["id"]]["depends_on"], [a["id"]])
        with self.assertRaises(Exception) as ctx:
            self.engine.queue_show(project_id="nope")
        self.assertEqual(getattr(ctx.exception, "code", None), "NOT_FOUND")


class QueueWaitEngineTests(QueueDeckBase):
    def _wait_in_thread(self, **kw: object) -> tuple[threading.Thread, dict]:
        box: dict = {}

        def run() -> None:
            box["result"] = self.engine.queue_wait(project_id="app", timeout_seconds=20, **kw)
            box["returned_at"] = time.monotonic()

        th = threading.Thread(target=run, daemon=True)
        th.start()
        deadline = time.monotonic() + 5
        while not self.engine.queue_waiters() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.engine.queue_waiters()), 1)
        return th, box

    def test_wait_returns_pending_answer_at_timeout(self) -> None:
        self._task("A")
        t0 = time.monotonic()
        res = self.engine.queue_wait(project_id="app", lane="opus", timeout_seconds=0.4)
        self.assertEqual(res["status"], "WAIT_AGAIN")
        self.assertEqual(res["remaining_lane_tasks"], 1)
        self.assertGreaterEqual(time.monotonic() - t0, 0.35)
        self.assertEqual(self.engine.queue_waiters(), [])
        self.assertEqual(self.engine.queue_wait(project_id="app", lane="nolane")["status"], "ALL_DONE")

    def test_waiter_wakes_on_the_commit_that_unlocks_its_ticket(self) -> None:
        a = self._task("A")
        b = self._task("B", deps=[a["id"]], lane="codex")
        tk = self._prestage(b["id"])
        sha = self._build(a["id"])
        self._verify(a["id"], sha)
        self.engine.submit_verdict(task_id=a["id"], stage=2, agent_id=HEAD, model=HEAD_MODEL, verdict="PASS",
                                   diff_commit_sha=sha, summary="ok", checks=_ok_checks())
        th, box = self._wait_in_thread(lane="codex", claim=True, agent_id="codex-1", model="gpt-5-codex")
        time.sleep(0.3)
        self.assertTrue(th.is_alive())  # still STAGED: nothing to hand out
        t0 = time.monotonic()
        self.engine.land_task(task_id=a["id"], head_agent_id=HEAD, landed_commit_sha=sha)
        th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertLess(box["returned_at"] - t0, 1.0)
        self.assertEqual(box["result"]["status"], "TICKET_READY")
        self.assertEqual(box["result"]["recommended_ticket"]["id"], tk["id"])
        self.assertEqual(box["result"]["recommended_ticket"]["assigned_agent_id"], "codex-1")
        self.assertEqual(self._state(b["id"]), "BUILDING")

    def test_waiter_notices_a_write_made_through_another_connection(self) -> None:
        a = self._task("A")
        tk = self._prestage(a["id"])
        self.engine.take_ticket(ticket_id=tk["id"], agent_id="builder-1", model=MID)
        th, box = self._wait_in_thread(lane="verifier")
        other = ControlPlaneEngine(self.db_path)  # e.g. a hook or a second process on the same board.db
        try:
            t0 = time.monotonic()
            other.submit_build(ticket_id=tk["id"], agent_id="builder-1", commit_sha="abc777",
                               touched_paths=["src/x.py"], diff_summary="built elsewhere")
            th.join(timeout=5)
        finally:
            other.close()
        self.assertFalse(th.is_alive())
        self.assertLess(box["returned_at"] - t0, 2.0)
        self.assertEqual(box["result"]["status"], "VERIFY_READY")
        self.assertEqual(box["result"]["commit_sha"], "abc777")

    def test_since_cursor_reports_each_ticketless_build_once(self) -> None:
        a = self._task("A")
        self._build(a["id"])
        first = self.engine.queue_next(project_id="app", lane="verifier")
        self.assertEqual(first["status"], "VERIFY_READY")
        again = self.engine.queue_next(project_id="app", lane="verifier", since_event_id=first["cursor"])
        self.assertEqual(again["status"], "WAIT_AGAIN")
        b = self._task("B")
        self._build(b["id"], builder="builder-2")
        newer = self.engine.queue_next(project_id="app", lane="verifier", since_event_id=first["cursor"])
        self.assertEqual((newer["status"], newer["task"]["id"]), ("VERIFY_READY", b["id"]))


class SchemaV5UpgradeTests(unittest.TestCase):
    """A board.db written by schema v5 (before the Queue Deck) must upgrade in place, keeping everything."""

    # The tasks table exactly as schema v5 created it (no STAGED, no depends_on_json, no lane).
    V5_TASKS_DDL = """
        CREATE TABLE tasks_v5 (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            state TEXT NOT NULL CHECK (
                state IN ('QUEUED', 'BUILDING', 'STAGE_1_VERIFY', 'STAGE_2_HEAD', 'LANDED', 'HELD', 'SUPERSEDED')
            ),
            priority INTEGER NOT NULL DEFAULT 2 CHECK (priority IN (1, 2, 3)),
            required_tier TEXT NOT NULL DEFAULT 'mid' CHECK (required_tier IN ('fast', 'mid', 'flagship')),
            min_tier_override TEXT CHECK (min_tier_override IS NULL OR min_tier_override IN ('fast', 'mid', 'flagship')),
            specialist_tag TEXT,
            cycle_number INTEGER NOT NULL DEFAULT 1,
            strike_count INTEGER NOT NULL DEFAULT 0,
            locked_out_agents_json TEXT NOT NULL DEFAULT '[]',
            locked_out_tiers_json TEXT NOT NULL DEFAULT '[]',
            requires_owner_escalation INTEGER NOT NULL DEFAULT 0 CHECK (requires_owner_escalation IN (0, 1)),
            hold_reason TEXT,
            reality_evidence TEXT NOT NULL,
            close_evidence TEXT,
            target_paths_json TEXT NOT NULL DEFAULT '[]',
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            landed_commit_sha TEXT,
            landed_at TEXT,
            sync_live_sha TEXT,
            sync_local_sha TEXT,
            sync_github_sha TEXT
        );
    """
    V5_COLUMNS = (
        "id, project_id, title, description, state, priority, required_tier, min_tier_override, specialist_tag, "
        "cycle_number, strike_count, locked_out_agents_json, locked_out_tiers_json, requires_owner_escalation, "
        "hold_reason, reality_evidence, close_evidence, target_paths_json, created_by, created_at, updated_at, "
        "landed_commit_sha, landed_at, sync_live_sha, sync_local_sha, sync_github_sha"
    )

    def _downgrade_to_v5(self, db: Path) -> None:
        conn = sqlite3.connect(db)
        try:
            conn.executescript(f"""
                PRAGMA foreign_keys = OFF;
                BEGIN;
                {self.V5_TASKS_DDL}
                INSERT INTO tasks_v5 ({self.V5_COLUMNS}) SELECT {self.V5_COLUMNS} FROM tasks;
                DROP TABLE tasks;
                ALTER TABLE tasks_v5 RENAME TO tasks;
                CREATE INDEX idx_tasks_project_state ON tasks(project_id, state);
                DROP TABLE lane_pauses;
                UPDATE schema_meta SET value = '5' WHERE key = 'schema_version';
                COMMIT;
            """)
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'tasks'").fetchone()[0]
            self.assertNotIn("STAGED", sql)
            self.assertNotIn("depends_on_json", sql)
            self.assertEqual(
                conn.execute("SELECT name FROM sqlite_master WHERE name = 'lane_pauses'").fetchall(), []
            )
        finally:
            conn.close()

    def test_a_version_5_database_gains_the_queue_deck_without_losing_data(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 6)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ctrl" / "board.db"
            eng = ControlPlaneEngine(db)
            eng.create_project(project_id="old", name="Old", repo_path=tmp)
            eng.claim_head(project_id="old", agent_id="head-1", model=HEAD_MODEL)

            def mk(title: str, **kw: object) -> dict:
                return eng.create_task(project_id="old", title=title, description=f"desc {title}",
                                       reality_evidence=f"evidence {title}", agent_id="head-1", **kw)

            landed = mk("landed one", required_tier="fast", priority=1)
            b_tk = eng.issue_ticket(task_id=landed["id"], role="builder", worktree_path=f"{tmp}/wt",
                                    head_agent_id="head-1", allowed_write_globs=["src/**"],
                                    assigned_agent_id="builder-1", assigned_model=MID)
            eng.submit_build(ticket_id=b_tk["id"], agent_id="builder-1", commit_sha="feed01",
                             touched_paths=["src/a.py"], diff_summary="built")
            eng.issue_ticket(task_id=landed["id"], role="verifier", worktree_path=f"{tmp}/wt",
                             head_agent_id="head-1", assigned_agent_id="verifier-9", assigned_model=VERIFIER_MODEL)
            for stage, agent, model in ((1, "verifier-9", VERIFIER_MODEL), (2, "head-1", HEAD_MODEL)):
                eng.submit_verdict(task_id=landed["id"], stage=stage, agent_id=agent, model=model, verdict="PASS",
                                   diff_commit_sha="feed01", summary="ok", checks=_ok_checks())
            eng.land_task(task_id=landed["id"], head_agent_id="head-1", landed_commit_sha="feed01")
            queued = mk("queued one", required_tier="mid")
            fable = mk("fable one", specialist_tag="fable", priority=3)
            held = mk("held one")
            eng.hold_task(task_id=held["id"], reason="waiting for Owner", agent_id="head-1")
            open_tk = eng.issue_ticket(task_id=queued["id"], role="builder", worktree_path=f"{tmp}/wt-q",
                                       head_agent_id="head-1", allowed_write_globs=["src/**"])
            eng.post_message(project_id="old", author_role="head", author_id="head-1", task_id=queued["id"],
                             body="note attached to a task")
            before = {t["id"]: t for t in eng.list_tasks(project_id="old")}
            events_before = len(eng.list_events(project_id="old", limit=1000))
            eng.close()

            self._downgrade_to_v5(db)

            eng = ControlPlaneEngine(db)  # the upgrade happens here
            try:
                self.assertEqual(eng._meta_get("schema_version"), "6")
                after = {t["id"]: t for t in eng.list_tasks(project_id="old")}
                self.assertEqual(set(after), set(before))
                for tid, old in before.items():
                    new = after[tid]
                    for key in ("title", "description", "state", "priority", "required_tier", "specialist_tag",
                                "cycle_number", "strike_count", "hold_reason", "reality_evidence", "created_by",
                                "created_at", "landed_commit_sha", "landed_at", "sync_live_sha"):
                        self.assertEqual(new[key], old[key], f"{tid}.{key}")
                    self.assertEqual(new["depends_on"], [])  # sensible default for old rows
                self.assertEqual(after[landed["id"]]["state"], "LANDED")
                self.assertEqual(after[held["id"]]["state"], "HELD")
                # Lanes of old rows are derived: the specialist tag, else the generic opus lane.
                self.assertEqual(after[fable["id"]]["lane"], "fable")
                self.assertEqual(after[queued["id"]]["lane"], "opus")
                # Everything that hangs off a task is still attached to it.
                full = eng.get_task(landed["id"])
                self.assertEqual(len(full["tickets"]), 2)
                self.assertEqual([v["verdict"] for v in full["verifications"]], ["PASS", "PASS"])
                self.assertEqual(eng.list_tickets(task_id=queued["id"])[0]["id"], open_tk["id"])
                self.assertEqual(eng.list_messages(project_id="old", task_id=queued["id"])[0]["body"],
                                 "note attached to a task")
                self.assertGreaterEqual(len(eng.list_events(project_id="old", limit=1000)), events_before)
                self.assertEqual(eng.get_active_head("old")["agent_id"], "head-1")
                raw = sqlite3.connect(db)
                try:
                    self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(raw.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    names = {r[0] for r in raw.execute("SELECT name FROM sqlite_master")}
                    self.assertIn("lane_pauses", names)
                    self.assertIn("idx_tasks_project_state", names)
                    self.assertNotIn("_tasks_new_v6", names)
                finally:
                    raw.close()

                # The upgraded board does the new things: an old open ticket is still takeable,
                # and a new task can wait on an old one and unlock when it lands.
                deck = eng.queue_show(project_id="old")
                self.assertEqual({ln["lane"]: (ln["staged"], ln["ready"]) for ln in deck["lanes"]},
                                 {"fable": (0, 1), "opus": (0, 1)})
                self.assertEqual(eng.boot(project_id="old")["pipeline_counts"]["STAGED"], 0)
                follow = eng.create_task(project_id="old", title="after queued one", description="",
                                         reality_evidence="checked", agent_id="head-1", depends_on=[queued["id"]])
                self.assertEqual(follow["state"], "STAGED")
                eng.take_ticket(ticket_id=open_tk["id"], agent_id="builder-2", model=MID)
                eng.submit_build(ticket_id=open_tk["id"], agent_id="builder-2", commit_sha="feed02",
                                 touched_paths=["src/b.py"], diff_summary="built")
                eng.issue_ticket(task_id=queued["id"], role="verifier", worktree_path=f"{tmp}/wt-q",
                                 head_agent_id="head-1", assigned_agent_id="verifier-9", assigned_model=VERIFIER_MODEL)
                for stage, agent, model in ((1, "verifier-9", VERIFIER_MODEL), (2, "head-1", HEAD_MODEL)):
                    eng.submit_verdict(task_id=queued["id"], stage=stage, agent_id=agent, model=model,
                                       verdict="PASS", diff_commit_sha="feed02", summary="ok", checks=_ok_checks())
                eng.land_task(task_id=queued["id"], head_agent_id="head-1", landed_commit_sha="feed02")
                self.assertEqual(eng.get_task(follow["id"])["state"], "QUEUED")
            finally:
                eng.close()

            # Opening it again is a no-op (the migration is idempotent).
            eng = ControlPlaneEngine(db)
            try:
                self.assertEqual(len(eng.list_tasks(project_id="old")), 5)
                self.assertEqual(eng._meta_get("schema_version"), "6")
            finally:
                eng.close()

    def test_a_failed_copy_leaves_the_old_table_in_place(self) -> None:
        from nyxus_board import schema

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "board.db"
            eng = ControlPlaneEngine(db)
            eng.create_project(project_id="old", name="Old", repo_path=tmp)
            eng.claim_head(project_id="old", agent_id="head-1", model=HEAD_MODEL)
            eng.create_task(project_id="old", title="keep me", description="", reality_evidence="checked",
                            agent_id="head-1")
            eng.close()
            self._downgrade_to_v5(db)

            good_ddl = schema._TASKS_TABLE_DDL
            schema._TASKS_TABLE_DDL = good_ddl.replace("title TEXT NOT NULL,", "title TEXT NOT NULL CHECK (title = 'x'),")
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    ControlPlaneEngine(db)
            finally:
                schema._TASKS_TABLE_DDL = good_ddl

            raw = sqlite3.connect(db)
            try:
                self.assertEqual(raw.execute("SELECT title, state FROM tasks").fetchall(), [("keep me", "QUEUED")])
                self.assertNotIn("STAGED", raw.execute("SELECT sql FROM sqlite_master WHERE name = 'tasks'").fetchone()[0])
                self.assertEqual(raw.execute("SELECT name FROM sqlite_master WHERE name = '_tasks_new_v6'").fetchall(), [])
            finally:
                raw.close()
            eng = ControlPlaneEngine(db)  # and the real upgrade still works afterwards
            try:
                self.assertEqual(eng.list_tasks(project_id="old")[0]["title"], "keep me")
            finally:
                eng.close()


if __name__ == "__main__":
    unittest.main()
