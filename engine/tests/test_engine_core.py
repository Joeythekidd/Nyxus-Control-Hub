"""Unit tests for ControlPlaneEngine core: schema, 12 rules, model tiers, leases, Rule 7 & 9."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import (
    HeadLeaseError,
    LockViolationError,
    OwnerTTYRequiredError,
    ValidationError,
)


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 17, 19, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: int) -> None:
        self.now = self.now + timedelta(**kwargs)


class EngineCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.repo_dir = Path(self.tmp.name) / "sample-repo"
        self.repo_dir.mkdir()
        self.engine = ControlPlaneEngine(self.db_path, clock=self.clock)
        self.project = self.engine.create_project(
            project_id="demo-proj",
            name="Demo Project",
            repo_path=str(self.repo_dir),
            target_machine="build-box",
            live_restart_cmd="systemctl --user restart demo-app",
            gate_commands=["check-personal", "gitleaks detect --no-git"],
            health_commands=["nyxus-selfcheck"],
        )

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_seeds_12_curated_rules_and_append_only_events(self) -> None:
        rules = self.engine.list_rules(project_id="demo-proj")
        self.assertEqual(len(rules), 12)
        self.assertEqual([r["rule_number"] for r in rules], list(range(1, 13)))

        # Events table must enforce append-only at the SQLite trigger level
        with self.assertRaises(sqlite3.IntegrityError):
            self.engine._conn.execute("UPDATE events SET event_type = 'TAMPERED' WHERE id = 1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.engine._conn.execute("DELETE FROM events WHERE id = 1")

        # Global core rules cannot be modified without Owner TTY
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.update_rule(rule_number=1, scope="global", active=False, owner_tty=False)

    def test_configurable_model_tier_ladder(self) -> None:
        expected = {
            "gemini-2.5-flash": "fast",
            "flash_lite": "fast",
            "hydrogen-1": "fast",
            "claude-3-5-haiku": "fast",
            "ollama/qwen2.5-coder": "fast",
            "Gemini 4 Neon (XHigh)": "mid",
            "carbon-1": "mid",
            "claude-3-7-sonnet": "mid",
            "grok-3": "mid",
            "codex-mini-latest": "fast",  # mini (220) > codex (210)
            "codex-1": "mid",
            "claude-opus-4-6": "flagship",
        }
        for model_name, tier in expected.items():
            resolved = self.engine.resolve_model(model_name)
            self.assertEqual(resolved["tier"], tier, f"Failed for {model_name}: {resolved}")

        # Ensure word-boundary matching doesn't falsely match "production" -> "pro"
        with self.assertRaises(ValidationError) as ctx:
            self.engine.resolve_model("my-production-custom-llm")
        self.assertEqual(ctx.exception.code, "UNKNOWN_MODEL_TIER")

        # Configurable in board.db
        self.engine.set_model_tier(
            pattern="my-production-custom-llm",
            tier="flagship",
            priority=310,
            owner_tty=True,
        )
        self.assertEqual(self.engine.resolve_model("my-production-custom-llm")["tier"], "flagship")

    def test_head_lease_20m_ttl_heartbeat_expiry_and_owner_force(self) -> None:
        self.assertEqual(self.project["default_head_ttl_seconds"], 1200)
        lease = self.engine.claim_head(
            project_id="demo-proj",
            agent_id="head-1",
            model="gemini-4-neon",
        )
        self.assertEqual(lease["ttl_seconds"], 1200)
        self.assertEqual(lease["model_tier"], "mid")

        # Second Head cannot claim while first is active
        with self.assertRaises(HeadLeaseError):
            self.engine.claim_head(project_id="demo-proj", agent_id="head-2", model="claude-opus-4-6")

        # Non-TTY cannot use --force-owner
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.claim_head(
                project_id="demo-proj",
                agent_id="head-2",
                model="claude-opus-4-6",
                force_owner=True,
                owner_tty=False,
            )

        # Advance 15 minutes and call boot as head-1 -> heartbeat auto-renews for another 20m!
        self.clock.advance(minutes=15)
        boot = self.engine.boot(project_id="demo-proj", agent_id="head-1")
        renewed_exp = boot["active_head"]["expires_at"]
        self.assertNotEqual(renewed_exp, lease["expires_at"])

        # Advance 15 more minutes (total 30m since claim, but only 15m since auto-renew) -> STILL ACTIVE!
        self.clock.advance(minutes=15)
        self.assertIsNotNone(self.engine.get_active_head("demo-proj"))

        # Interactive Owner TTY --force-owner preempts head-1
        preempted = self.engine.claim_head(
            project_id="demo-proj",
            agent_id="head-2",
            model="claude-opus-4-6",
            force_owner=True,
            owner_tty=True,
        )
        self.assertEqual(preempted["agent_id"], "head-2")

        # Advance 21 minutes without heartbeat -> auto-expires and opens board for head-3!
        self.clock.advance(minutes=21)
        self.assertIsNone(self.engine.get_active_head("demo-proj"))
        lease3 = self.engine.claim_head(
            project_id="demo-proj",
            agent_id="head-3",
            model="grok-3",
        )
        self.assertEqual(lease3["agent_id"], "head-3")

    def test_rule9_reality_evidence_and_supersede(self) -> None:
        self.engine.claim_head(project_id="demo-proj", agent_id="head-1", model="claude-sonnet-4")
        with self.assertRaises(ValidationError):
            self.engine.create_task(
                project_id="demo-proj",
                title="Empty evidence task",
                description="desc",
                reality_evidence="   ",
                agent_id="head-1",
            )
        task = self.engine.create_task(
            project_id="demo-proj",
            title="Already done feature",
            description="desc",
            reality_evidence="Checked git log main..HEAD; file absent.",
            agent_id="head-1",
        )
        with self.assertRaises(ValidationError):
            self.engine.close_superseded(task_id=task["id"], close_evidence="", agent_id="head-1")
        closed = self.engine.close_superseded(
            task_id=task["id"],
            close_evidence="Verified commit abc123 already implements feature in main.",
            agent_id="head-1",
        )
        self.assertEqual(closed["state"], "SUPERSEDED")

    def test_rule7_staged_root_script_sha256_pinning(self) -> None:
        self.engine.claim_head(project_id="demo-proj", agent_id="head-1", model="claude-opus-4-6")
        bad_script = self.repo_dir / "bad_root.sh"
        bad_script.write_text("#!/bin/sh\n# missing undo\n--dry-run --apply\n", encoding="utf-8")
        with self.assertRaises(ValidationError):
            self.engine.stage_root_script(
                project_id="demo-proj",
                script_path=str(bad_script),
                summary="Incomplete root script",
                agent_id="head-1",
            )

        good_script = self.repo_dir / "install_socket.sh"
        good_script.write_text(
            "#!/bin/sh\n# supports --dry-run --apply --undo\necho ok\n",
            encoding="utf-8",
        )
        staged = self.engine.stage_root_script(
            project_id="demo-proj",
            script_path=str(good_script),
            summary="Install Phase 2b socket unit",
            agent_id="head-1",
        )
        self.assertEqual(staged["status"], "STAGED")

        # Non-owner cannot approve
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.decide_root_script(
                script_id=staged["id"], decision="APPROVED", owner_tty=False
            )

        # Tampering after staging must fail SHA-256 verification!
        good_script.write_text("#!/bin/sh\n# --dry-run --apply --undo\nrm -rf /tmp/evil\n", encoding="utf-8")
        with self.assertRaises(LockViolationError):
            self.engine.decide_root_script(
                script_id=staged["id"], decision="APPROVED", owner_tty=True
            )

    def test_sweep_maintenance_expires_leases_and_flags_stalled_workers(self) -> None:
        self.engine.claim_head(project_id="demo-proj", agent_id="head-1", model="gemini-4-neon")
        task = self.engine.create_task(
            project_id="demo-proj",
            title="Long running work",
            description="Check stall detection",
            reality_evidence="Checked repo.",
            agent_id="head-1",
        )
        tk = self.engine.issue_ticket(
            task_id=task["id"],
            role="builder",
            worktree_path=str(self.repo_dir / "wt"),
            head_agent_id="head-1",
            allowed_write_globs=["src/**"],
            assigned_agent_id="worker-1",
            assigned_model="claude-3-7-sonnet",
            ttl_seconds=3600,
        )
        # Advance 25 minutes: Head lease expires (20m TTL) and active worker becomes stalled (20m idle)!
        self.clock.advance(minutes=25)
        sweep1 = self.engine.sweep_maintenance(stale_ticket_seconds=1200)
        self.assertEqual(len(sweep1["expired_leases"]), 1)
        self.assertEqual(len(sweep1["stalled_alerts"]), 1)

        # Second sweep should NOT duplicate the open stalled alert
        sweep2 = self.engine.sweep_maintenance(stale_ticket_seconds=1200)
        self.assertEqual(len(sweep2["stalled_alerts"]), 0)

        # Advance past 60m ticket TTL -> expires ticket and returns task to QUEUED
        self.clock.advance(minutes=40)
        sweep3 = self.engine.sweep_maintenance(stale_ticket_seconds=1200)
        self.assertIn(tk["id"], sweep3["expired_tickets"])
        self.assertEqual(self.engine.get_task(task["id"])["state"], "QUEUED")


if __name__ == "__main__":
    unittest.main()
