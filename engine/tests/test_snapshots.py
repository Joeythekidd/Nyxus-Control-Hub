"""Tests for read-only MASTER-TODO.md and SESSION-BRIEF.md snapshot rendering."""

from __future__ import annotations

import concurrent.futures
import os
import stat
import tempfile
import unittest
from pathlib import Path

from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.snapshots import render_project_snapshots


class SnapshotRendererTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.repo_dir = Path(self.tmp.name) / "repo"
        self.state_dir = Path(self.tmp.name) / "state"
        self.repo_dir.mkdir()
        self.engine = ControlPlaneEngine(self.db_path)
        self.engine.create_project(
            project_id="snap-proj",
            name="Snapshot Project",
            repo_path=str(self.repo_dir),
            state_dir=str(self.state_dir),
            target_machine="build-box",
            live_restart_cmd="systemctl --user restart demo-app",
            gate_commands=["check-personal"],
        )
        self.engine.claim_head(project_id="snap-proj", agent_id="head-1", model="gemini-4-neon")
        self.engine.add_lock(
            project_id="snap-proj",
            zone="FABLE",
            pattern="theme/**",
            specialist_tag="fable",
            description="Theme files",
            agent_id="head-1",
        )
        self.engine.create_task(
            project_id="snap-proj",
            title="Queued feature",
            description="Do work",
            reality_evidence="Checked repo; missing.",
            agent_id="head-1",
        )
        self.engine.post_message(
            project_id="snap-proj",
            author_role="head",
            author_id="head-1",
            model="gemini-4-neon",
            body="Kickoff status note",
        )
        self.token = self.engine.mint_unlock_token(
            project_id="snap-proj",
            action_type="unlock_path",
            target_patterns=["theme/bar.qml"],
            reason="Scoped test unlock",
            owner_tty=True,
        )

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_renders_readonly_0444_snapshots_redacting_tokens_and_rerenders_cleanly(self) -> None:
        res1 = render_project_snapshots(self.engine, project_id="snap-proj")
        todo_path = Path(res1["master_todo_path"])
        brief_path = Path(res1["session_brief_path"])

        self.assertTrue(todo_path.is_file())
        self.assertTrue(brief_path.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(todo_path).st_mode), 0o444)
        self.assertEqual(stat.S_IMODE(os.stat(brief_path).st_mode), 0o444)

        todo_text = todo_path.read_text(encoding="utf-8")
        brief_text = brief_path.read_text(encoding="utf-8")

        self.assertIn("DO NOT HAND-EDIT", todo_text)
        self.assertIn("Queued feature", todo_text)
        self.assertIn("[LOCK: FABLE]", todo_text)
        self.assertRegex(todo_text, r"\b\d{1,2}:\d{2}:\d{2} (AM|PM)\b")

        self.assertIn("DO NOT HAND-EDIT", brief_text)
        self.assertIn("Active House Rules (12)", brief_text)
        self.assertIn("Kickoff status note", brief_text)
        self.assertIn("systemctl --user restart demo-app", brief_text)
        # Raw cryptographic unlock token MUST NEVER leak in human markdown!
        self.assertNotIn(self.token["token"], brief_text)
        self.assertIn(self.token["token"][:10] + "…", brief_text)

        # Atomic re-render over existing 0444 read-only files must succeed cleanly!
        self.engine.create_task(
            project_id="snap-proj",
            title="Second task added after render",
            description="Verify overwrite",
            reality_evidence="Checked repo again.",
            agent_id="head-1",
        )
        res2 = render_project_snapshots(self.engine, project_id="snap-proj")
        self.assertEqual(res2["master_todo_mode"], "0o444")
        self.assertIn("Second task added after render", todo_path.read_text(encoding="utf-8"))

    def test_concurrent_snapshot_renders_are_thread_safe(self) -> None:
        def render_many(_idx: int) -> list[str]:
            out = []
            for _ in range(3):
                r = render_project_snapshots(self.engine, project_id="snap-proj")
                out.append(r["master_todo_mode"])
            return out

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(render_many, range(8)))

        self.assertEqual(len(results), 8)
        for modes in results:
            self.assertEqual(modes, ["0o444", "0o444", "0o444"])

        # Zero leftover temp files in state_dir
        leftover_tmps = [p.name for p in self.state_dir.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftover_tmps, [])
        self.assertIn("DO NOT HAND-EDIT", (self.state_dir / "MASTER-TODO.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
