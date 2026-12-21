"""Tests for the Agent Recommendations / Proposals Inbox (schema migration, engine, daemon, CLI, snapshots)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from nyxus_board.client import ControlPlaneClient
from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.errors import (
    HeadLeaseError,
    OwnerTTYRequiredError,
    StateTransitionError,
    ValidationError,
)
from nyxus_board.schema import init_db, open_connection
from nyxus_board.snapshots import render_project_snapshots

ROOT = Path(__file__).resolve().parent.parent


class ProposalsInboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.engine = ControlPlaneEngine(self.root / "board.db")
        self.engine.create_project(
            project_id="prp-proj",
            name="Proposals Sandbox",
            repo_path=str(self.repo),
            state_dir=str(self.root / "state"),
        )
        self.engine.claim_head(
            project_id="prp-proj",
            agent_id="head-1",
            model="gemini-4-neon",
        )
        self.task = self.engine.create_task(
            project_id="prp-proj",
            title="Core ticket",
            description="Existing work",
            reality_evidence="Checked repo cleanly.",
            agent_id="head-1",
        )

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_full_propose_head_review_owner_approve_auto_queues_task(self) -> None:
        # 1. Any builder/verifier can submit an out-of-scope proposal
        prp = self.engine.propose(
            project_id="prp-proj",
            author_agent="builder-sonnet",
            author_model="claude-3-7-sonnet",
            title="Cache normalized glob regexes",
            rationale="Saw repeated fnmatch misses in locks.py while working on T-0001.",
            area="performance",
            impact="high",
            related_task_id=self.task["id"],
        )
        self.assertEqual(prp["id"], "PRP-0001")
        self.assertEqual(prp["status"], "NEW")
        self.assertEqual(prp["impact"], "high")
        self.assertEqual(prp["area"], "performance")
        self.assertEqual(prp["related_task_id"], self.task["id"])

        # Appends a compact channel='proposal' message to the board feed
        msgs = self.engine.list_messages(project_id="prp-proj")
        self.assertTrue(any(m["channel"] == "proposal" and "PRP-0001" in m["body"] for m in msgs))

        # 2. Non-Head cannot review a proposal
        with self.assertRaises(HeadLeaseError):
            self.engine.review_proposal(
                proposal_id=prp["id"],
                head_agent_id="random-builder",
                head_note="Trying to self-vet",
                recommendation="bring_to_owner",
            )

        # Active Head vets proposal cleanly
        vetted = self.engine.review_proposal(
            proposal_id=prp["id"],
            head_agent_id="head-1",
            head_note="Solid optimization; safe as an isolated follow-up.",
            recommendation="bring_to_owner",
        )
        self.assertEqual(vetted["status"], "HEAD_REVIEWED")
        self.assertEqual(vetted["head_recommendation"], "bring_to_owner")
        self.assertEqual(vetted["head_reviewed_by"], "head-1")
        self.assertIn("Solid optimization", vetted["head_note"])

        # Boot & read-only snapshots surface open proposals cleanly
        boot = self.engine.boot(project_id="prp-proj")
        self.assertEqual(len(boot["open_proposals"]), 1)
        self.assertEqual(boot["open_proposals"][0]["id"], "PRP-0001")

        snaps = render_project_snapshots(self.engine, project_id="prp-proj")
        todo_md = Path(snaps["master_todo_path"]).read_text(encoding="utf-8")
        brief_md = Path(snaps["session_brief_path"]).read_text(encoding="utf-8")
        self.assertIn("Open Agent Proposals (1)", todo_md)
        self.assertIn("PRP-0001", todo_md)
        self.assertIn("Cache normalized glob regexes", todo_md)
        self.assertIn("Solid optimization", todo_md)
        self.assertIn("Open Agent Proposals (1)", brief_md)
        self.assertIn("PRP-0001", brief_md)

        # 3. Non-Owner cannot decide a proposal
        with self.assertRaises(OwnerTTYRequiredError):
            self.engine.decide_proposal(
                proposal_id=prp["id"],
                decision="approve",
                owner_tty=False,
            )

        # Owner approves -> automatically promotes into a QUEUED task linked via promoted_task_id!
        decided = self.engine.decide_proposal(
            proposal_id=prp["id"],
            decision="approve",
            owner_note="Great catch, queue for next wave.",
            priority="P1",
            model_tier="mid",
            specialist="perf",
            owner_tty=True,
        )
        self.assertEqual(decided["status"], "OWNER_APPROVED")
        self.assertIsNotNone(decided["promoted_task_id"])
        self.assertEqual(decided["owner_note"], "Great catch, queue for next wave.")

        promoted = self.engine.get_task(decided["promoted_task_id"])
        self.assertEqual(promoted["state"], "QUEUED")
        self.assertEqual(promoted["priority"], 1)
        self.assertEqual(promoted["required_tier"], "mid")
        self.assertEqual(promoted["specialist_tag"], "perf")
        self.assertEqual(promoted["title"], "Cache normalized glob regexes")
        self.assertIn("PRP-0001", promoted["reality_evidence"])
        self.assertIn("Solid optimization", promoted["description"])

        # Double-approval is rejected (cannot spawn duplicate tickets)
        with self.assertRaises(StateTransitionError):
            self.engine.decide_proposal(
                proposal_id=prp["id"],
                decision="approve",
                owner_tty=True,
            )

        # Re-rendered snapshots now show 0 open proposals and the new QUEUED task
        snaps2 = render_project_snapshots(self.engine, project_id="prp-proj")
        todo_md2 = Path(snaps2["master_todo_path"]).read_text(encoding="utf-8")
        self.assertIn("Open Agent Proposals (0)", todo_md2)
        self.assertIn(promoted["id"], todo_md2)

    def test_defer_dismiss_and_validation_guards(self) -> None:
        with self.assertRaises(ValidationError):
            self.engine.propose(
                project_id="prp-proj",
                author_agent="a",
                author_model="m",
                title="Bad impact",
                rationale="r",
                impact="extreme",
            )

        p_def = self.engine.propose(
            project_id="prp-proj",
            author_agent="verifier-grok",
            author_model="grok-3",
            title="Add extra lint check",
            rationale="Would catch unused imports.",
            impact="low",
        )
        deferred = self.engine.decide_proposal(
            proposal_id=p_def["id"],
            decision="defer",
            owner_note="After v1.0",
            owner_tty=True,
        )
        self.assertEqual(deferred["status"], "DEFERRED")
        self.assertIsNone(deferred["promoted_task_id"])

        # Owner can later approve a deferred proposal
        later_approved = self.engine.decide_proposal(
            proposal_id=p_def["id"],
            decision="approve",
            priority=3,
            model_tier="fast",
            owner_tty=True,
        )
        self.assertEqual(later_approved["status"], "OWNER_APPROVED")
        self.assertIsNotNone(later_approved["promoted_task_id"])

        p_dis = self.engine.propose(
            project_id="prp-proj",
            author_agent="builder-codex",
            author_model="codex-1",
            title="Rewrite in COBOL",
            rationale="Just testing dismiss.",
        )
        dismissed = self.engine.decide_proposal(
            proposal_id=p_dis["id"],
            decision="dismiss",
            owner_note="No thanks",
            owner_tty=True,
        )
        self.assertEqual(dismissed["status"], "DISMISSED")
        with self.assertRaises(StateTransitionError):
            self.engine.review_proposal(
                proposal_id=p_dis["id"],
                head_agent_id="head-1",
                head_note="Too late",
            )

    def test_idempotent_v3_to_v4_messages_channel_migration(self) -> None:
        """Upgrading an existing v3 board.db safely migrates messages CHECK constraint to allow 'proposal'."""
        mig_db = self.root / "legacy_v3.db"
        conn = open_connection(mig_db)
        try:
            # Create a genuine v3 projects + messages table without 'proposal' in CHECK
            conn.executescript(
                """
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    repo_path TEXT NOT NULL,
                    live_branch TEXT NOT NULL DEFAULT 'main',
                    ship_branch TEXT NOT NULL DEFAULT 'main',
                    remote_name TEXT NOT NULL DEFAULT 'origin',
                    remote_branch TEXT NOT NULL DEFAULT 'main',
                    live_restart_cmd TEXT,
                    gate_commands_json TEXT NOT NULL DEFAULT '[]',
                    health_commands_json TEXT NOT NULL DEFAULT '[]',
                    state_dir TEXT,
                    default_head_ttl_seconds INTEGER NOT NULL DEFAULT 1200,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    state TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 2,
                    required_tier TEXT NOT NULL DEFAULT 'mid',
                    min_tier_override TEXT,
                    specialist_tag TEXT,
                    cycle_number INTEGER NOT NULL DEFAULT 1,
                    strike_count INTEGER NOT NULL DEFAULT 0,
                    locked_out_agents_json TEXT NOT NULL DEFAULT '[]',
                    locked_out_tiers_json TEXT NOT NULL DEFAULT '[]',
                    requires_owner_escalation INTEGER NOT NULL DEFAULT 0,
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
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                    author_role TEXT NOT NULL CHECK (author_role IN ('owner', 'head', 'builder', 'verifier', 'system')),
                    author_id TEXT NOT NULL,
                    model TEXT,
                    channel TEXT NOT NULL DEFAULT 'board' CHECK (channel IN ('board', 'alert', 'handoff', 'owner')),
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                INSERT INTO projects(id, name, repo_path, created_at, updated_at)
                VALUES ('legacy', 'Legacy', '/tmp', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                INSERT INTO messages(project_id, author_role, author_id, channel, body, created_at)
                VALUES ('legacy', 'system', 'system', 'board', 'Existing v3 note', '2026-01-01T00:00:00+00:00');
                """
            )
            # Confirm 'proposal' fails before migration
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO messages(project_id, author_role, author_id, channel, body, created_at) "
                    "VALUES ('legacy', 'builder', 'b1', 'proposal', 'test', '2026-01-01T00:00:00+00:00')"
                )
            # Run init_db (idempotent migration) twice!
            init_db(conn)
            init_db(conn)
        finally:
            conn.close()

        eng = ControlPlaneEngine(mig_db)
        try:
            prp = eng.propose(
                project_id="legacy",
                author_agent="b1",
                author_model="claude-3-7-sonnet",
                title="Migrated proposal",
                rationale="Works cleanly after v3 -> v4 upgrade.",
            )
            self.assertEqual(prp["id"], "PRP-0001")
            msgs = eng.list_messages(project_id="legacy")
            self.assertEqual(msgs[0]["body"], "Existing v3 note")
            self.assertTrue(any(m["channel"] == "proposal" for m in msgs))
        finally:
            eng.close()

    def test_cli_proposals_commands_and_non_tty_decide_blocked(self) -> None:
        cfg = resolve_config(home_dir=self.root / "cli-ctrl", auto_start_daemon=False)
        daemon = ControlPlaneDaemon(cfg, janitor_interval_seconds=0, reconcile_interval_seconds=0)
        t = threading.Thread(target=daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            client = ControlPlaneClient(cfg, client_kind="cli")
            client.call(
                "create_project",
                {"project_id": "cli-p", "name": "CLI Prop", "repo_path": str(self.repo)},
            )
            client.call(
                "claim_head",
                {"project_id": "cli-p", "agent_id": "h1", "model": "gemini-4-neon"},
            )

            base = [sys.executable, "-m", "nyxus_board.cli", "--home", str(cfg.home_dir), "--no-autostart", "--json"]
            p1 = subprocess.run(
                [
                    *base,
                    "propose",
                    "--project",
                    "cli-p",
                    "--agent-id",
                    "builder-1",
                    "--model",
                    "codex-1",
                    "--title",
                    "CLI submitted idea",
                    "--rationale",
                    "Found an edge case in hooks.",
                    "--area",
                    "hooks",
                    "--impact",
                    "high",
                ],
                capture_output=True,
                text=True,
                cwd=str(ROOT),
                env={"PYTHONPATH": str(ROOT / "src")},
                check=True,
            )
            prp = json.loads(p1.stdout)
            self.assertEqual(prp["id"], "PRP-0001")

            p2 = subprocess.run(
                [
                    *base,
                    "review-proposal",
                    prp["id"],
                    "--agent-id",
                    "h1",
                    "--note",
                    "Verified valid edge case",
                    "--recommendation",
                    "bring_to_owner",
                ],
                capture_output=True,
                text=True,
                cwd=str(ROOT),
                env={"PYTHONPATH": str(ROOT / "src")},
                check=True,
            )
            rev = json.loads(p2.stdout)
            self.assertEqual(rev["status"], "HEAD_REVIEWED")

            p3 = subprocess.run(
                [*base, "proposals", "--project", "cli-p", "--status", "OPEN"],
                capture_output=True,
                text=True,
                cwd=str(ROOT),
                env={"PYTHONPATH": str(ROOT / "src")},
                check=True,
            )
            listed = json.loads(p3.stdout)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["id"], "PRP-0001")

            # Non-TTY subprocess calling decide-proposal MUST be blocked by Owner TTY gate!
            p4 = subprocess.run(
                [*base, "decide-proposal", prp["id"], "--decision", "approve"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                cwd=str(ROOT),
                env={"PYTHONPATH": str(ROOT / "src")},
            )
            self.assertNotEqual(p4.returncode, 0)
            self.assertIn("OWNER_TTY_REQUIRED", p4.stdout + p4.stderr)
        finally:
            daemon.shutdown()
            t.join(timeout=3.0)
            daemon.server_close()


if __name__ == "__main__":
    unittest.main()
