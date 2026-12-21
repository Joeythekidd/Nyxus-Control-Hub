"""Tests for the 3-party two-stage gate, Rule 10 stderr check, 2-strike escalation, and specialist isolation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import (
    GateViolationError,
    HeadLeaseError,
    OwnerTTYRequiredError,
    SpecialistViolationError,
    StderrSuppressionError,
    StrikeLockoutError,
    ValidationError,
)


def _ok_checks() -> list[dict[str, object]]:
    return [{"command": "python3 -m unittest", "exit_code": 0, "output": "Ran 10 tests OK"}]


def _fail_checks() -> list[dict[str, object]]:
    return [{"command": "python3 -m unittest", "exit_code": 1, "output": "AssertionError in test_x"}]


class WorkflowGatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.repo_dir = Path(self.tmp.name) / "repo"
        self.repo_dir.mkdir()
        self.engine = ControlPlaneEngine(self.db_path)
        self.engine.create_project(
            project_id="app",
            name="App",
            repo_path=str(self.repo_dir),
        )
        self.engine.claim_head(project_id="app", agent_id="head-session", model="gemini-4-neon")

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def _create_task(self, *, tier: str = "fast", specialist: str | None = None) -> dict:
        return self.engine.create_task(
            project_id="app",
            title="Implement feature X",
            description="Build X cleanly",
            reality_evidence="Checked repo; src/x.py does not exist yet.",
            required_tier=tier,
            specialist_tag=specialist,
            agent_id="head-session",
        )

    def test_strict_3party_happy_path_and_blocks(self) -> None:
        task = self._create_task(tier="mid")

        # Head issues open builder ticket, Builder claims via take_ticket
        b_tk = self.engine.issue_ticket(
            task_id=task["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt-1"),
            head_agent_id="head-session",
            allowed_write_globs=["src/**"],
        )
        self.assertEqual(b_tk["status"], "ISSUED")

        # Fast model cannot take mid task
        with self.assertRaises(Exception):
            self.engine.take_ticket(ticket_id=b_tk["id"], agent_id="worker-fast", model="gemini-2.5-flash")

        taken = self.engine.take_ticket(
            ticket_id=b_tk["id"], agent_id="builder-1", model="claude-3-7-sonnet"
        )
        self.assertEqual(taken["status"], "ACTIVE")

        # Builder submits build -> STAGE_1_VERIFY
        sub = self.engine.submit_build(
            ticket_id=b_tk["id"],
            agent_id="builder-1",
            commit_sha="aaa111222333",
            touched_paths=["src/x.py"],
            diff_summary="Implemented feature X",
        )
        self.assertEqual(sub["task"]["state"], "STAGE_1_VERIFY")

        # Builder CANNOT verify Stage 1
        with self.assertRaises(GateViolationError):
            self.engine.issue_ticket(
                task_id=task["id"],
                role="verifier",
                worktree_path=str(self.repo_dir / "wt-1"),
                head_agent_id="head-session",
                assigned_agent_id="builder-1",
                assigned_model="grok-3",
            )

        # Head CANNOT self-bypass Stage 1 without an Owner TTY waiver token!
        with self.assertRaises(GateViolationError):
            self.engine.issue_ticket(
                task_id=task["id"],
                role="verifier",
                worktree_path=str(self.repo_dir / "wt-1"),
                head_agent_id="head-session",
                assigned_agent_id="head-session",
                assigned_model="gemini-4-neon",
            )
        with self.assertRaises(GateViolationError):
            self.engine.submit_verdict(
                task_id=task["id"],
                stage=1,
                agent_id="head-session",
                model="gemini-4-neon",
                verdict="PASS",
                diff_commit_sha="aaa111222333",
                summary="Trying to skip independent verifier",
                checks=_ok_checks(),
            )

        # Independent 3rd party Verifier claims & passes Stage 1
        v_tk = self.engine.issue_ticket(
            task_id=task["id"],
            role="verifier",
            worktree_path=str(self.repo_dir / "wt-1"),
            head_agent_id="head-session",
        )
        self.engine.take_ticket(ticket_id=v_tk["id"], agent_id="verifier-9", model="grok-3")

        # Rule 10: stderr suppression MUST be rejected on PASS
        for bad_cmd in (
            "pytest 2>/dev/null",
            "pytest 2>&-",
            "pytest &>/dev/null",
            "pytest >/dev/null 2>&1",
        ):
            with self.assertRaises(StderrSuppressionError):
                self.engine.submit_verdict(
                    task_id=task["id"],
                    stage=1,
                    agent_id="verifier-9",
                    model="grok-3",
                    verdict="PASS",
                    diff_commit_sha="aaa111222333",
                    summary="Looks good",
                    checks=[{"command": bad_cmd, "exit_code": 0, "output": ""}],
                )

        # Real clean Stage 1 PASS
        s1 = self.engine.submit_verdict(
            task_id=task["id"],
            stage=1,
            agent_id="verifier-9",
            model="grok-3",
            verdict="PASS",
            diff_commit_sha="aaa111222333",
            summary="Diff inspected and tests passed.",
            checks=_ok_checks(),
        )
        self.assertEqual(s1["task"]["state"], "STAGE_2_HEAD")

        # Cannot land before Stage 2 Head PASS!
        with self.assertRaises(GateViolationError):
            self.engine.land_task(
                task_id=task["id"],
                head_agent_id="head-session",
                landed_commit_sha="aaa111222333",
            )

        # Non-Head cannot sign Stage 2
        with self.assertRaises(HeadLeaseError):
            self.engine.submit_verdict(
                task_id=task["id"],
                stage=2,
                agent_id="verifier-9",
                model="grok-3",
                verdict="PASS",
                diff_commit_sha="aaa111222333",
                summary="Rogue Stage 2",
                checks=_ok_checks(),
            )

        # Commit SHA mismatch rejected
        with self.assertRaises(ValidationError):
            self.engine.submit_verdict(
                task_id=task["id"],
                stage=2,
                agent_id="head-session",
                model="gemini-4-neon",
                verdict="PASS",
                diff_commit_sha="wrongsha",
                summary="Wrong sha",
                checks=_ok_checks(),
            )

        # Active Head signs Stage 2 PASS
        s2 = self.engine.submit_verdict(
            task_id=task["id"],
            stage=2,
            agent_id="head-session",
            model="gemini-4-neon",
            verdict="PASS",
            diff_commit_sha="aaa111222333",
            summary="Independent Head double-check passed.",
            checks=_ok_checks(),
        )
        self.assertEqual(s2["task"]["state"], "STAGE_2_HEAD")

        # Hook authorization check passes!
        auth = self.engine.verify_commit_authorization(
            project_id="app",
            commit_sha="aaa111222333",
            touched_paths=["src/x.py"],
        )
        self.assertTrue(auth["authorized"])
        self.assertEqual(auth["task_id"], task["id"])

        # Head lands atomically
        landed = self.engine.land_task(
            task_id=task["id"],
            head_agent_id="head-session",
            landed_commit_sha="aaa111222333",
            sync_live_sha="aaa111222333",
            sync_local_sha="aaa111222333",
            sync_github_sha="aaa111222333",
            gate_checks=_ok_checks(),
        )
        self.assertEqual(landed["state"], "LANDED")
        self.assertEqual(landed["sync_github_sha"], "aaa111222333")

    def test_owner_waiver_allows_trivial_doc_stage1_by_head(self) -> None:
        task = self._create_task(tier="fast")
        b_tk = self.engine.issue_ticket(
            task_id=task["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt-doc"),
            head_agent_id="head-session",
            allowed_write_globs=["README.md"],
            assigned_agent_id="doc-builder",
            assigned_model="gemini-2.5-flash",
        )
        self.engine.submit_build(
            ticket_id=b_tk["id"],
            agent_id="doc-builder",
            commit_sha="doc111",
            touched_paths=["README.md"],
            diff_summary="Fix typo in README",
        )
        waiver = self.engine.mint_unlock_token(
            project_id="app",
            task_id=task["id"],
            action_type="waive_stage1_3party",
            target_patterns=["README.md"],
            reason="Trivial README typo fix",
            single_use=True,
            owner_tty=True,
        )
        s1 = self.engine.submit_verdict(
            task_id=task["id"],
            stage=1,
            agent_id="head-session",
            model="gemini-4-neon",
            verdict="PASS",
            diff_commit_sha="doc111",
            summary="Verified trivial doc typo fix under Owner waiver.",
            checks=_ok_checks(),
            waiver_token=waiver["token"],
        )
        self.assertEqual(s1["task"]["state"], "STAGE_2_HEAD")
        self.assertEqual(s1["verification"]["waiver_token"], waiver["token"])

    def test_two_strike_escalation_ladder_fast_to_mid_to_flagship(self) -> None:
        task = self._create_task(tier="fast")

        def run_failing_cycle(builder_id: str, builder_model: str, commit: str) -> dict:
            b_tk = self.engine.issue_ticket(
                task_id=task["id"],
                role="builder",
                worktree_path=str(self.repo_dir / "wt"),
                head_agent_id="head-session",
                allowed_write_globs=["src/**"],
                assigned_agent_id=builder_id,
                assigned_model=builder_model,
            )
            self.engine.submit_build(
                ticket_id=b_tk["id"],
                agent_id=builder_id,
                commit_sha=commit,
                touched_paths=["src/a.py"],
                diff_summary="Attempt",
            )
            self.engine.issue_ticket(
                task_id=task["id"],
                role="verifier",
                worktree_path=str(self.repo_dir / "wt"),
                head_agent_id="head-session",
                assigned_agent_id="verifier-1",
                assigned_model="grok-3",
            )
            return self.engine.submit_verdict(
                task_id=task["id"],
                stage=1,
                agent_id="verifier-1",
                model="grok-3",
                verdict="FAIL",
                diff_commit_sha=commit,
                summary="Tests failed",
                checks=_fail_checks(),
            )

        # Strike #1 on fast builder -> returns to QUEUED, same builder may retry once
        r1 = run_failing_cycle("fast-builder-1", "gemini-2.5-flash", "c111")
        self.assertEqual(r1["task"]["strike_count"], 1)
        self.assertEqual(r1["task"]["state"], "QUEUED")
        self.assertEqual(r1["task"]["effective_min_tier"], "fast")

        # Strike #2 on fast builder -> locks out fast-builder-1 AND fast tier; escalates to mid!
        r2 = run_failing_cycle("fast-builder-1", "gemini-2.5-flash", "c222")
        self.assertEqual(r2["task"]["strike_count"], 2)
        self.assertEqual(r2["task"]["state"], "QUEUED")
        self.assertEqual(r2["task"]["effective_min_tier"], "mid")
        self.assertIn("fast-builder-1", r2["task"]["locked_out_agents"])
        self.assertIn("fast", r2["task"]["locked_out_tiers"])

        # Re-dispatching same agent OR any other fast model MUST fail with StrikeLockoutError!
        with self.assertRaises(StrikeLockoutError):
            self.engine.issue_ticket(
                task_id=task["id"],
                role="builder",
                worktree_path=str(self.repo_dir / "wt"),
                head_agent_id="head-session",
                allowed_write_globs=["src/**"],
                assigned_agent_id="fast-builder-1",
                assigned_model="claude-3-7-sonnet",
            )
        with self.assertRaises(StrikeLockoutError):
            self.engine.issue_ticket(
                task_id=task["id"],
                role="builder",
                worktree_path=str(self.repo_dir / "wt"),
                head_agent_id="head-session",
                allowed_write_globs=["src/**"],
                assigned_agent_id="fast-builder-2",
                assigned_model="claude-3-5-haiku",
            )

        # Escalated mid builder is allowed, and if it fails -> escalates to flagship!
        r3 = run_failing_cycle("mid-builder-1", "claude-3-7-sonnet", "c333")
        self.assertEqual(r3["task"]["effective_min_tier"], "flagship")
        self.assertIn("mid", r3["task"]["locked_out_tiers"])

        # Flagship builder failing hits ceiling -> HELD for Owner/Head intervention
        r4 = run_failing_cycle("opus-builder-1", "claude-opus-4-6", "c444")
        self.assertEqual(r4["task"]["state"], "HELD")
        self.assertTrue(r4["task"]["requires_owner_escalation"])

    def test_specialist_tag_never_auto_escalated(self) -> None:
        task = self._create_task(tier="mid", specialist="fable")

        # Non-specialist worker rejected
        tk = self.engine.issue_ticket(
            task_id=task["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt-fable"),
            head_agent_id="head-session",
            allowed_write_globs=["theme/**"],
        )
        with self.assertRaises(SpecialistViolationError):
            self.engine.take_ticket(
                ticket_id=tk["id"],
                agent_id="generic-sonnet",
                model="claude-3-7-sonnet",
                specialist_tag=None,
            )

        # Matching specialist takes ticket and fails twice -> HELD (never auto-escalates out of fable!)
        self.engine.take_ticket(
            ticket_id=tk["id"],
            agent_id="fable-agent",
            model="claude-3-7-sonnet",
            specialist_tag="fable",
        )
        self.engine.submit_build(
            ticket_id=tk["id"],
            agent_id="fable-agent",
            commit_sha="fab1",
            touched_paths=["theme/bar.qml"],
            diff_summary="Attempt 1",
        )
        self.engine.issue_ticket(
            task_id=task["id"],
            role="verifier",
            worktree_path=str(self.repo_dir / "wt-fable"),
            head_agent_id="head-session",
            assigned_agent_id="verifier-1",
            assigned_model="grok-3",
        )
        self.engine.submit_verdict(
            task_id=task["id"],
            stage=1,
            agent_id="verifier-1",
            model="grok-3",
            verdict="FAIL",
            diff_commit_sha="fab1",
            summary="Strike 1",
            checks=_fail_checks(),
        )

        # Strike 2
        tk2 = self.engine.issue_ticket(
            task_id=task["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt-fable"),
            head_agent_id="head-session",
            allowed_write_globs=["theme/**"],
            assigned_agent_id="fable-agent",
            assigned_model="claude-3-7-sonnet",
            specialist_tag="fable",
        )
        self.engine.submit_build(
            ticket_id=tk2["id"],
            agent_id="fable-agent",
            commit_sha="fab2",
            touched_paths=["theme/bar.qml"],
            diff_summary="Attempt 2",
        )
        self.engine.issue_ticket(
            task_id=task["id"],
            role="verifier",
            worktree_path=str(self.repo_dir / "wt-fable"),
            head_agent_id="head-session",
            assigned_agent_id="verifier-1",
            assigned_model="grok-3",
        )
        res2 = self.engine.submit_verdict(
            task_id=task["id"],
            stage=1,
            agent_id="verifier-1",
            model="grok-3",
            verdict="FAIL",
            diff_commit_sha="fab2",
            summary="Strike 2",
            checks=_fail_checks(),
        )
        self.assertEqual(res2["task"]["state"], "HELD")
        self.assertEqual(res2["task"]["specialist_tag"], "fable")
        self.assertTrue(res2["task"]["requires_owner_escalation"])

        # Head cannot unhold specialist 2-strike hold without Owner TTY!
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.unhold_task(
                task_id=task["id"], note="Try bypass", agent_id="head-session", owner_tty=False
            )

        # Owner TTY can explicitly unhold and reset or reassign
        unheld = self.engine.unhold_task(
            task_id=task["id"],
            note="Owner approved fresh specialist retry",
            reset_lockouts=True,
            owner_tty=True,
        )
        self.assertEqual(unheld["state"], "QUEUED")
        self.assertEqual(unheld["specialist_tag"], "fable")


if __name__ == "__main__":
    unittest.main()
