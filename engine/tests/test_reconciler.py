"""Sandbox git tests for the 3-way drift, branch, stash, worktree, scratch, and health reconciler."""

from __future__ import annotations

import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.reconciler import generate_systemd_user_units, reconcile_project


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sandbox_git_topology(root: Path) -> tuple[Path, Path, Path]:
    """Create isolated bare origin.git, local ship repo, and separate live checkout."""
    bare = root / "origin.git"
    ship = root / "ship"
    live = root / "live"

    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    ship.mkdir()
    _git(ship, "init", "-b", "main")
    _git(ship, "config", "user.name", "Sandbox Tester")
    _git(ship, "config", "user.email", "tester@sandbox.local")
    (ship / "README.md").write_text("# Sandbox\n", encoding="utf-8")
    _git(ship, "add", "README.md")
    _git(ship, "commit", "-m", "Initial commit")
    _git(ship, "remote", "add", "origin", str(bare))
    _git(ship, "push", "-u", "origin", "main")

    subprocess.run(["git", "clone", str(bare), str(live)], capture_output=True, text=True, check=True)
    _git(live, "config", "user.name", "Sandbox Tester")
    _git(live, "config", "user.email", "tester@sandbox.local")
    return bare, ship, live


class ReconcilerSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bare, self.ship, self.live = _init_sandbox_git_topology(self.root)
        self.state_dir = self.root / "state"
        self.db_path = self.root / "board.db"
        self.health_flag = self.root / "health.ok"
        self.health_flag.write_text("ok\n", encoding="utf-8")

        self.engine = ControlPlaneEngine(self.db_path)
        self.engine.create_project(
            project_id="rec-proj",
            name="Reconcile Sandbox",
            repo_path=str(self.ship),
            live_repo_path=str(self.live),
            state_dir=str(self.state_dir),
            health_commands=[f"test -f {self.health_flag}"],
        )
        self.engine.claim_head(project_id="rec-proj", agent_id="head-1", model="gemini-4-neon")

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_detects_all_anomalies_avoids_duplicates_and_auto_resolves(self) -> None:
        # 1. Baseline clean topology -> IN SYNC, zero open alerts
        clean = reconcile_project(self.engine, project_id="rec-proj")
        self.assertTrue(clean["sync"]["in_sync"])
        self.assertEqual(len(self.engine.list_alerts(project_id="rec-proj", status="OPEN")), 0)
        self.assertTrue(Path(clean["snapshots"]["master_todo_path"]).is_file())

        # 2. Introduce every anomaly inside temp sandbox:
        # (a) Advance ship main ahead of origin and live -> 3WAY_DRIFT
        (self.ship / "new.txt").write_text("ahead\n", encoding="utf-8")
        _git(self.ship, "add", "new.txt")
        _git(self.ship, "commit", "-m", "Ahead commit")

        # (b) Create an unmerged local branch -> UNMERGED_BRANCH
        _git(self.ship, "checkout", "-b", "forgotten-feature")
        (self.ship / "feat.txt").write_text("wip\n", encoding="utf-8")
        _git(self.ship, "add", "feat.txt")
        _git(self.ship, "commit", "-m", "Unmerged branch commit")
        _git(self.ship, "checkout", "main")

        # (c) Create a forgotten git stash -> FORGOTTEN_STASH
        (self.ship / "README.md").write_text("# Stashed edit\n", encoding="utf-8")
        _git(self.ship, "stash", "push", "-m", "forgotten stash")

        # (d) Create a dirty secondary worktree -> DIRTY_WORKTREE
        wt_dirty = self.root / "wt-dirty"
        _git(self.ship, "worktree", "add", "-b", "wt-dirty-br", str(wt_dirty), "main")
        (wt_dirty / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

        # (e) Create a clean merged secondary worktree with no open ticket -> STALE_WORKTREE
        wt_stale = self.root / "wt-stale"
        _git(self.ship, "worktree", "add", "--detach", str(wt_stale), "main")

        # (f) Orphaned scratch vs live-ticket scratch -> ORPHANED_SCRATCH (only orphan!)
        task = self.engine.create_task(
            project_id="rec-proj",
            title="Active task",
            description="For scratch test",
            reality_evidence="Checked scratch.",
            agent_id="head-1",
        )
        scratch_dir = self.state_dir / "scratch"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / f"{task['id']}-keep.log").write_text("active\n", encoding="utf-8")
        orphan_file = scratch_dir / "abandoned-output.log"
        orphan_file.write_text("orphan\n", encoding="utf-8")

        # (g) Failing health probe -> HEALTH_FAILURE
        self.health_flag.unlink()

        rep1 = reconcile_project(self.engine, project_id="rec-proj")
        self.assertFalse(rep1["sync"]["in_sync"])
        self.assertEqual(rep1["sync"]["ship_vs_remote"], "ahead")
        self.assertEqual(len(rep1["unmerged_branches"]), 1)
        self.assertEqual(len(rep1["stashes"]), 1)
        self.assertEqual(len(rep1["dirty_worktrees"]), 1)
        self.assertEqual(len(rep1["stale_worktrees"]), 1)
        self.assertEqual(len(rep1["orphaned_scratch"]), 1)
        self.assertEqual(rep1["health_results"][0]["exit_code"], 1)

        open_types = {a["alert_type"] for a in self.engine.list_alerts(project_id="rec-proj", status="OPEN")}
        self.assertEqual(
            open_types,
            {
                "3WAY_DRIFT",
                "UNMERGED_BRANCH",
                "FORGOTTEN_STASH",
                "DIRTY_WORKTREE",
                "STALE_WORKTREE",
                "ORPHANED_SCRATCH",
                "HEALTH_FAILURE",
            },
        )

        # Re-running reconcile must NOT create duplicate alerts!
        rep2 = reconcile_project(self.engine, project_id="rec-proj")
        self.assertEqual(rep2["opened_alerts"], [])

        # 3. Clean up every anomaly -> ALL reconciler alerts auto-resolve!
        _git(self.ship, "merge", "--ff-only", "forgotten-feature")
        _git(self.ship, "branch", "-d", "forgotten-feature")
        _git(self.ship, "stash", "clear")
        _git(self.ship, "worktree", "remove", "--force", str(wt_dirty))
        _git(self.ship, "branch", "-D", "wt-dirty-br")
        _git(self.ship, "worktree", "remove", "--force", str(wt_stale))
        orphan_file.unlink()
        self.health_flag.write_text("ok\n", encoding="utf-8")
        _git(self.ship, "push", "origin", "main")
        _git(self.live, "pull", "--ff-only", "origin", "main")

        rep3 = reconcile_project(self.engine, project_id="rec-proj")
        self.assertTrue(rep3["sync"]["in_sync"])
        self.assertGreaterEqual(len(rep3["auto_resolved_alerts"]), 7)
        self.assertEqual(len(self.engine.list_alerts(project_id="rec-proj", status="OPEN")), 0)

        todo_md = Path(rep3["snapshots"]["master_todo_path"]).read_text(encoding="utf-8")
        self.assertIn("**IN SYNC**", todo_md)

    def test_daemon_background_reconciler_and_systemd_unit_generator(self) -> None:
        cfg = resolve_config(home_dir=self.root / "ctrl-bg", auto_start_daemon=False)
        daemon = ControlPlaneDaemon(
            cfg,
            janitor_interval_seconds=0,
            reconcile_interval_seconds=0.1,
        )
        daemon.engine.create_project(
            project_id="bg-proj",
            name="BG Proj",
            repo_path=str(self.ship),
            live_repo_path=str(self.live),
            state_dir=str(self.root / "bg-state"),
        )
        daemon.start_janitor()
        t = threading.Thread(target=daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 3.0
            reconciled = None
            while time.monotonic() < deadline:
                p = daemon.engine.get_project("bg-proj")
                if p.get("last_reconciled_at"):
                    reconciled = p
                    break
                time.sleep(0.05)
            self.assertIsNotNone(reconciled)
            self.assertTrue(reconciled["last_sync"]["in_sync"])
        finally:
            daemon.shutdown()
            t.join(timeout=3.0)
            daemon.server_close()

        # Verify systemd --user unit generator: single scheduler only + quoted ExecStart paths with spaces!
        space_cfg = resolve_config(home_dir=self.root / "ctrl home with spaces", auto_start_daemon=False)
        units_timer_dir = self.root / "systemd-timer-preview"
        gen_timer = generate_systemd_user_units(
            space_cfg,
            out_dir=units_timer_dir,
            bin_dir=Path(__file__).resolve().parent.parent / "bin",
            interval_minutes=3,
            scheduler="timer",
        )
        self.assertEqual(len(gen_timer["files"]), 3)
        daemon_txt = (units_timer_dir / "nyx-board-daemon.service").read_text(encoding="utf-8")
        self.assertIn("--reconcile-interval 0", daemon_txt)
        self.assertIn(f'"{space_cfg.home_dir}"', daemon_txt)
        rec_svc_txt = (units_timer_dir / "nyx-board-reconcile.service").read_text(encoding="utf-8")
        self.assertIn(f'"{space_cfg.home_dir}"', rec_svc_txt)

        units_daemon_dir = self.root / "systemd-daemon-preview"
        gen_daemon = generate_systemd_user_units(
            space_cfg,
            out_dir=units_daemon_dir,
            bin_dir=Path(__file__).resolve().parent.parent / "bin",
            interval_minutes=3,
            scheduler="daemon",
        )
        self.assertEqual(len(gen_daemon["files"]), 1)
        daemon_only_txt = (units_daemon_dir / "nyx-board-daemon.service").read_text(encoding="utf-8")
        self.assertIn("--reconcile-interval 180", daemon_only_txt)

    def test_subdir_live_repo_and_scrubbed_public_tree_parity(self) -> None:
        """Regression #2: separate git repo for live_subdir AND scrubbed public branch with distinct SHAs."""
        topo = self.root / "multi-repo"
        topo.mkdir()
        ship = topo / "ship"
        live_qs = topo / "live_quickshell"
        pub_bare = topo / "public.git"
        pub_work = topo / "pub_work"

        # 1. Ship repo has quickshell/ + personal/ (private history)
        ship.mkdir()
        _git(ship, "init", "-b", "main")
        _git(ship, "config", "user.name", "Tester")
        _git(ship, "config", "user.email", "t@sandbox.local")
        (ship / "quickshell").mkdir()
        (ship / "personal").mkdir()
        (ship / "quickshell" / "bar.qml").write_text("Item { id: bar }\n", encoding="utf-8")
        (ship / "README.md").write_text("# Public README\n", encoding="utf-8")
        (ship / "personal" / "private.txt").write_text("my private notes\n", encoding="utf-8")
        _git(ship, "add", "-A")
        _git(ship, "commit", "-m", "Private ship commit")

        # 2. Separate live_quickshell repo (completely independent git history matching ship/quickshell/)
        live_qs.mkdir()
        _git(live_qs, "init", "-b", "main")
        _git(live_qs, "config", "user.name", "Tester")
        _git(live_qs, "config", "user.email", "t@sandbox.local")
        (live_qs / "bar.qml").write_text("Item { id: bar }\n", encoding="utf-8")
        _git(live_qs, "add", "-A")
        _git(live_qs, "commit", "-m", "Unrelated live quickshell history")

        # 3. Scrubbed public repo (independent history with personal/** scrubbed out!)
        pub_bare.mkdir()
        _git(pub_bare, "init", "--bare", "-b", "main")
        pub_work.mkdir()
        _git(pub_work, "init", "-b", "main")
        _git(pub_work, "config", "user.name", "Tester")
        _git(pub_work, "config", "user.email", "t@sandbox.local")
        (pub_work / "quickshell").mkdir()
        (pub_work / "quickshell" / "bar.qml").write_text("Item { id: bar }\n", encoding="utf-8")
        (pub_work / "README.md").write_text("# Public README\n", encoding="utf-8")
        _git(pub_work, "add", "-A")
        _git(pub_work, "commit", "-m", "Scrubbed public mirror commit")
        _git(pub_work, "remote", "add", "origin", str(pub_bare))
        _git(pub_work, "push", "-u", "origin", "main")

        # Point ship's origin at scrubbed pub_bare and fetch
        _git(ship, "remote", "add", "origin", str(pub_bare))
        _git(ship, "fetch", "origin")

        # Verify all 3 SHAs are genuinely distinct!
        self.assertNotEqual(_git(ship, "rev-parse", "main"), _git(live_qs, "rev-parse", "HEAD"))
        self.assertNotEqual(_git(ship, "rev-parse", "main"), _git(ship, "rev-parse", "origin/main"))

        self.engine.create_project(
            project_id="scrubbed-proj",
            name="Scrubbed Multi-Repo",
            repo_path=str(ship),
            live_repo_path=str(live_qs),
            live_subdir="quickshell",
            public_compare_mode="tree",
            public_exclude_globs=["personal/**"],
            state_dir=str(topo / "state"),
        )

        # Even with 3 unrelated SHAs, tree parity proves IN SYNC!
        rep = reconcile_project(self.engine, project_id="scrubbed-proj")
        self.assertTrue(rep["sync"]["in_sync"], rep["sync"])
        self.assertEqual(rep["sync"]["live_vs_ship"], "tree_equal")
        self.assertEqual(rep["sync"]["ship_vs_remote"], "tree_equal")

        # Editing excluded personal/ file keeps public parity tree_equal!
        (ship / "personal" / "private.txt").write_text("updated private notes\n", encoding="utf-8")
        _git(ship, "add", "personal/private.txt")
        _git(ship, "commit", "-m", "Private-only update")
        rep_priv = reconcile_project(self.engine, project_id="scrubbed-proj")
        self.assertTrue(rep_priv["sync"]["in_sync"])
        self.assertEqual(rep_priv["sync"]["ship_vs_remote"], "tree_equal")

        # Editing live_quickshell/bar.qml triggers LIVE tree_drift!
        (live_qs / "bar.qml").write_text("Item { id: drifted }\n", encoding="utf-8")
        _git(live_qs, "add", "bar.qml")
        _git(live_qs, "commit", "-m", "Live drift")
        rep_drift = reconcile_project(self.engine, project_id="scrubbed-proj")
        self.assertFalse(rep_drift["sync"]["in_sync"])
        self.assertEqual(rep_drift["sync"]["live_vs_ship"], "tree_drift")
        self.assertIn("bar.qml", rep_drift["sync"]["live_tree_diff"]["modified"])


if __name__ == "__main__":
    unittest.main()
