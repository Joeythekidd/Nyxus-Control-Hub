"""Tests for hard path locks (FABLE/SECRETS/PERSONAL/SYSTEM), Rule 5 deletion guard, and unlock tokens."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import (
    DeletionBlockedError,
    LockViolationError,
    OwnerTTYRequiredError,
    PermissionDeniedError,
)


def _ok_checks() -> list[dict[str, object]]:
    return [{"command": "pytest -q", "exit_code": 0, "output": "1 passed"}]


class LocksAndDeletionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.repo_dir = Path(self.tmp.name) / "proj-repo"
        self.repo_dir.mkdir()
        self.engine = ControlPlaneEngine(self.db_path)
        self.engine.create_project(project_id="nyx", name="Nyx", repo_path=str(self.repo_dir))
        self.engine.claim_head(project_id="nyx", agent_id="head-1", model="claude-opus-4-6")

        # Configure per-project locks
        self.fable_lock = self.engine.add_lock(
            project_id="nyx",
            zone="FABLE",
            pattern="theme/**",
            specialist_tag="fable",
            description="Fable theme files",
            agent_id="head-1",
        )
        self.system_lock = self.engine.add_lock(
            project_id="nyx",
            zone="SYSTEM",
            pattern="boot/**",
            requires_flagship=True,
            description="Boot & LUKS configs",
            agent_id="head-1",
        )
        self.secrets_lock = self.engine.add_lock(
            project_id=None,
            zone="SECRETS",
            pattern="~/Projects/private-vault/**",
            description="Global private-vault lock",
            owner_tty=True,
        )

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_locks_and_auto_task_tagging(self) -> None:
        # Targeting boot/** auto-elevates required_tier to flagship
        sys_task = self.engine.create_task(
            project_id="nyx",
            title="Update boot hook",
            description="Update initcpio",
            reality_evidence="Checked boot/init.conf",
            required_tier="fast",
            target_paths=["boot/init.conf"],
            agent_id="head-1",
        )
        self.assertEqual(sys_task["required_tier"], "flagship")

        # Targeting theme/** auto-tags specialist_tag='fable'
        fable_task = self.engine.create_task(
            project_id="nyx",
            title="Adjust glass blur",
            description="Update bar palette",
            reality_evidence="Checked theme/bar.qml",
            target_paths=["theme/bar.qml"],
            agent_id="head-1",
        )
        self.assertEqual(fable_task["specialist_tag"], "fable")

        # Global tilde lock blocks ~/Projects/private-vault/keys.py
        chk = self.engine.check_locks(
            project_id="nyx",
            paths=[str(Path.home() / "Projects" / "private-vault" / "keys.py")],
        )
        self.assertFalse(chk["allowed"])
        self.assertEqual(chk["violations"][0]["zone"], "SECRETS")

        # Non-owner cannot disable any lock
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.disable_lock(lock_id=self.fable_lock["id"], reason="Bypass", owner_tty=False)

    def test_write_boundary_and_rule5_deletion_and_single_use_unlock_flow(self) -> None:
        task = self.engine.create_task(
            project_id="nyx",
            title="Migrate boot config & remove obsolete file",
            description="Update boot/a.conf and delete old.txt",
            reality_evidence="Verified boot/a.conf and old.txt exist.",
            target_paths=["boot/a.conf"],
            agent_id="head-1",
        )
        tk = self.engine.issue_ticket(
            task_id=task["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt"),
            head_agent_id="head-1",
            allowed_write_globs=["boot/**", "old.txt"],
            assigned_agent_id="opus-worker",
            assigned_model="claude-opus-4-6",
        )

        # Out-of-boundary path blocked
        with self.assertRaises(LockViolationError):
            self.engine.submit_build(
                ticket_id=tk["id"],
                agent_id="opus-worker",
                commit_sha="sha0",
                touched_paths=["src/unauthorized.py"],
                diff_summary="Touched outside ticket",
            )

        # Locked SYSTEM path + unauthorized deletion blocked
        with self.assertRaises(DeletionBlockedError):
            self.engine.submit_build(
                ticket_id=tk["id"],
                agent_id="opus-worker",
                commit_sha="sha1",
                touched_paths=["boot/a.conf"],
                deleted_paths=["old.txt"],
                diff_summary="Updated boot and deleted old.txt",
            )

        # Owner mints single-use SYSTEM unlock + single-use deletion approval tokens
        sys_tok = self.engine.mint_unlock_token(
            project_id="nyx",
            task_id=task["id"],
            action_type="approve_system",
            target_patterns=["boot/a.conf"],
            reason="Owner approved boot change",
            single_use=True,
            owner_tty=True,
        )
        del_tok = self.engine.mint_unlock_token(
            project_id="nyx",
            task_id=task["id"],
            action_type="approve_delete",
            target_patterns=["old.txt"],
            reason="Owner approved deleting old.txt",
            single_use=True,
            owner_tty=True,
        )

        # Now submit_build succeeds!
        sub = self.engine.submit_build(
            ticket_id=tk["id"],
            agent_id="opus-worker",
            commit_sha="sha1",
            touched_paths=["boot/a.conf"],
            deleted_paths=["old.txt"],
            diff_summary="Updated boot and deleted old.txt with Owner tokens",
            unlock_tokens=[sys_tok["token"], del_tok["token"]],
        )
        self.assertEqual(sub["task"]["state"], "STAGE_1_VERIFY")

        # Complete Stage 1 + Stage 2
        self.engine.issue_ticket(
            task_id=task["id"],
            role="verifier",
            worktree_path=str(self.repo_dir / "wt"),
            head_agent_id="head-1",
            assigned_agent_id="verifier-1",
            assigned_model="claude-3-7-sonnet",
        )
        self.engine.submit_verdict(
            task_id=task["id"],
            stage=1,
            agent_id="verifier-1",
            model="claude-3-7-sonnet",
            verdict="PASS",
            diff_commit_sha="sha1",
            summary="Verified boot change",
            checks=_ok_checks(),
        )
        self.engine.submit_verdict(
            task_id=task["id"],
            stage=2,
            agent_id="head-1",
            model="claude-opus-4-6",
            verdict="PASS",
            diff_commit_sha="sha1",
            summary="Head approved",
            checks=_ok_checks(),
        )

        # Hook authorization check succeeds using the ticket's bound single-use tokens!
        auth = self.engine.verify_commit_authorization(
            project_id="nyx",
            commit_sha="sha1",
            touched_paths=["boot/a.conf"],
            deleted_paths=["old.txt"],
        )
        self.assertTrue(auth["authorized"], auth["reasons"])

        # Landing succeeds for this exact ticket!
        landed = self.engine.land_task(
            task_id=task["id"],
            head_agent_id="head-1",
            landed_commit_sha="sha1",
        )
        self.assertEqual(landed["state"], "LANDED")

        # A DIFFERENT task CANNOT reuse those consumed single-use tokens!
        task2 = self.engine.create_task(
            project_id="nyx",
            title="Second boot task",
            description="Try reusing single-use token",
            reality_evidence="Checked boot/a.conf",
            target_paths=["boot/a.conf"],
            agent_id="head-1",
        )
        tk2 = self.engine.issue_ticket(
            task_id=task2["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt2"),
            head_agent_id="head-1",
            allowed_write_globs=["boot/**"],
            assigned_agent_id="opus-worker-2",
            assigned_model="claude-opus-4-6",
        )
        with self.assertRaises(PermissionDeniedError):
            self.engine.submit_build(
                ticket_id=tk2["id"],
                agent_id="opus-worker-2",
                commit_sha="sha2",
                touched_paths=["boot/a.conf"],
                diff_summary="Token replay attempt",
                unlock_tokens=[sys_tok["token"]],
            )


if __name__ == "__main__":
    unittest.main()
