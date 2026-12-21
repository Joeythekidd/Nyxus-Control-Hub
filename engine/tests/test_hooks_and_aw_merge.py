"""End-to-end sandbox git repo tests for pre-commit, pre-receive, hook installer, and aw-merge guard."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from nyxus_board.client import ControlPlaneClient
from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.hooks import inspect_hooks, install_hooks

ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = ROOT / "bin" / "nyx-board"
AW_MERGE_BIN = ROOT / "bin" / "nyx-aw-merge"
MCP_BIN = ROOT / "bin" / "nyx-board-mcp"


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=check,
        timeout=20,
    )


class HooksAndAwMergeSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ctrl_home = self.root / "ctrl"
        self.cfg = resolve_config(home_dir=self.ctrl_home, auto_start_daemon=False)

        # Start real UNIX socket daemon on temp socket
        self.daemon = ControlPlaneDaemon(self.cfg, janitor_interval_seconds=0, reconcile_interval_seconds=0)
        self.thread = threading.Thread(
            target=self.daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

        # Build isolated sandbox git repos: bare origin.git, local ship, separate live checkout
        self.bare = self.root / "origin.git"
        self.ship = self.root / "ship"
        self.live = self.root / "live"
        self.state_dir = self.root / "state"

        self.bare.mkdir()
        _git(self.bare, "init", "--bare", "-b", "main")

        self.ship.mkdir()
        _git(self.ship, "init", "-b", "main")
        _git(self.ship, "config", "user.name", "Sandbox Dev")
        _git(self.ship, "config", "user.email", "dev@sandbox.local")
        (self.ship / "src").mkdir()
        (self.ship / "theme").mkdir()
        (self.ship / "docs").mkdir()
        (self.ship / "src" / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.ship / "theme" / "bar.qml").write_text("// fable theme\n", encoding="utf-8")
        (self.ship / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
        _git(self.ship, "add", "-A")
        _git(self.ship, "commit", "-m", "Initial sandbox commit")
        _git(self.ship, "remote", "add", "origin", str(self.bare))
        _git(self.ship, "push", "-u", "origin", "main")

        subprocess.run(["git", "clone", str(self.bare), str(self.live)], capture_output=True, text=True, check=True)
        _git(self.live, "config", "user.name", "Sandbox Dev")
        _git(self.live, "config", "user.email", "dev@sandbox.local")

        # Create a real project gate script (simulating check-personal blocking forbidden marker)
        self.gate_script = self.root / "check_personal_gate.py"
        self.gate_script.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "for p in Path('.').rglob('*.py'):\n"
            "    if 'SECRET_PERSONAL_LEAK' in p.read_text(encoding='utf-8'):\n"
            "        sys.stderr.write(f'Personal leak found in {p}\\n')\n"
            "        raise SystemExit(2)\n"
            "print('check-personal OK')\n",
            encoding="utf-8",
        )

        # Register project & Head & locks in board.db via daemon engine
        self.client = ControlPlaneClient(self.cfg, client_kind="cli")
        self.client.call(
            "create_project",
            {
                "project_id": "sandbox",
                "name": "Sandbox Repo",
                "repo_path": str(self.ship),
                "live_repo_path": str(self.live),
                "state_dir": str(self.state_dir),
                "gate_commands": [f"python3 {self.gate_script}"],
            },
        )
        self.client.call(
            "claim_head",
            {"project_id": "sandbox", "agent_id": "head-main", "model": "gemini-4-neon"},
        )
        self.client.call(
            "add_lock",
            {
                "project_id": "sandbox",
                "zone": "FABLE",
                "pattern": "theme/**",
                "specialist_tag": "fable",
                "description": "Fable theme zone",
                "agent_id": "head-main",
            },
        )

        # Pre-seed an existing pre-commit hook to verify Rule 5 archival (never deleted!)
        prior_hook = self.ship / ".git" / "hooks" / "pre-commit"
        prior_hook.write_text("#!/bin/sh\necho prior user hook\n", encoding="utf-8")
        os.chmod(prior_hook, 0o755)

        # Install managed hooks into sandbox ship repo and bare origin.git
        self.install_ship = install_hooks(
            repo_path=self.ship,
            project_id="sandbox",
            config=self.cfg,
            nyx_board_bin=CLI_BIN,
        )
        self.install_bare = install_hooks(
            repo_path=self.bare,
            project_id="sandbox",
            config=self.cfg,
            nyx_board_bin=CLI_BIN,
        )

    def tearDown(self) -> None:
        self.daemon.shutdown()
        self.thread.join(timeout=3.0)
        self.daemon.server_close()
        self.tmp.cleanup()

    def test_hook_installer_archives_prior_hook_and_reports_status(self) -> None:
        self.assertEqual(len(self.install_ship["archived_existing_hooks"]), 1)
        backup = Path(self.install_ship["archived_existing_hooks"][0]["backup"])
        self.assertTrue(backup.is_file())
        self.assertIn("prior user hook", backup.read_text(encoding="utf-8"))

        st_ship = inspect_hooks(self.ship)
        self.assertTrue(st_ship["hooks"]["pre-commit"]["managed"])
        self.assertTrue(st_ship["hooks"]["pre-commit"]["executable"])
        self.assertTrue(st_ship["hooks"]["post-merge"]["managed"])

        st_bare = inspect_hooks(self.bare)
        self.assertTrue(st_bare["is_bare"])
        self.assertTrue(st_bare["hooks"]["pre-receive"]["managed"])

    def test_unbypassable_pre_commit_pre_receive_and_aw_merge_end_to_end(self) -> None:
        # 1. Direct commit on protected `main` MUST be refused by pre-commit!
        (self.ship / "src" / "keep.py").write_text("VALUE = 999\n", encoding="utf-8")
        _git(self.ship, "add", "src/keep.py")
        direct = _git(self.ship, "commit", "-m", "Bypass pipeline on main", check=False)
        self.assertNotEqual(direct.returncode, 0)
        self.assertIn("Direct commits onto protected branch", direct.stderr)
        _git(self.ship, "reset", "--hard", "HEAD")

        # 2. Create task & scoped builder worktree ticket (write boundary: src/**)
        task = self.client.call(
            "create_task",
            {
                "project_id": "sandbox",
                "title": "Add clean feature module",
                "description": "Create src/feature.py cleanly",
                "reality_evidence": "Checked src/; feature.py does not exist.",
                "required_tier": "mid",
                "agent_id": "head-main",
            },
        )
        wt_path = self.root / "wt-t1"
        _git(self.ship, "worktree", "add", "-b", "task/t1", str(wt_path), "main")

        b_tk = self.client.call(
            "issue_ticket",
            {
                "task_id": task["id"],
                "role": "builder",
                "worktree_path": str(wt_path),
                "head_agent_id": "head-main",
                "allowed_write_globs": ["src/**"],
                "assigned_agent_id": "builder-sonnet",
                "assigned_model": "claude-3-7-sonnet",
                "branch_name": "task/t1",
            },
        )

        # 2a. Out-of-boundary edit (docs/guide.md) blocked automatically by worktree->ticket match!
        (wt_path / "docs" / "guide.md").write_text("# Unauthorized edit\n", encoding="utf-8")
        _git(wt_path, "add", "docs/guide.md")
        r_bound = _git(wt_path, "commit", "-m", "Outside ticket boundary", check=False)
        self.assertNotEqual(r_bound.returncode, 0)
        self.assertIn("allowed_write_globs", r_bound.stderr)
        _git(wt_path, "reset", "--hard", "HEAD")

        # 2b. Locked [LOCK: FABLE] file blocked by pre-commit!
        (wt_path / "theme" / "bar.qml").write_text("// hacked theme\n", encoding="utf-8")
        _git(wt_path, "add", "theme/bar.qml")
        r_lock = _git(wt_path, "commit", "-m", "Touch Fable theme", check=False)
        self.assertNotEqual(r_lock.returncode, 0)
        self.assertIn("LOCK: FABLE", r_lock.stderr)
        _git(wt_path, "reset", "--hard", "HEAD")

        # 2c. Rule 5 file deletion blocked by pre-commit without Owner approve_delete token!
        _git(wt_path, "rm", "src/keep.py")
        r_del = _git(wt_path, "commit", "-m", "Delete file without OK", check=False)
        self.assertNotEqual(r_del.returncode, 0)
        self.assertIn("Rule 5", r_del.stderr)
        _git(wt_path, "reset", "--hard", "HEAD")

        # 2d. Failing project gate (check-personal) blocked by pre-commit!
        (wt_path / "src" / "feature.py").write_text("TOKEN = 'SECRET_PERSONAL_LEAK'\n", encoding="utf-8")
        _git(wt_path, "add", "src/feature.py")
        r_gate = _git(wt_path, "commit", "-m", "Leaky commit", check=False)
        self.assertNotEqual(r_gate.returncode, 0)
        self.assertIn("failing project gate", r_gate.stderr)

        # 2e. Clean valid edit inside ticket boundary passes pre-commit!
        (wt_path / "src" / "feature.py").write_text("def greet() -> str:\n    return 'nyxus'\n", encoding="utf-8")
        _git(wt_path, "add", "src/feature.py")
        r_ok = _git(wt_path, "commit", "-m", "Implement clean feature.py", check=False)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        commit_sha = _git(wt_path, "rev-parse", "HEAD").stdout.strip()

        # 3. Unverified push to bare origin main MUST be refused by pre-receive!
        r_push_unverified = _git(wt_path, "push", "origin", "task/t1:main", check=False)
        self.assertNotEqual(r_push_unverified.returncode, 0)
        self.assertIn("pre-receive refused push", r_push_unverified.stderr)

        # 3b. Pushing a non-protected branch works, then deleting it WITHOUT Owner token is refused by pre-receive (Rule 5)!
        r_push_feat = _git(wt_path, "push", "origin", "task/t1:temp-branch", check=False)
        self.assertEqual(r_push_feat.returncode, 0, r_push_feat.stderr)
        r_del_br_blocked = _git(wt_path, "push", "origin", "--delete", "temp-branch", check=False)
        self.assertNotEqual(r_del_br_blocked.returncode, 0)
        self.assertIn("Rule 5", r_del_br_blocked.stderr)

        # Mint Owner approve_delete token directly on engine for branch:temp-branch -> deletion succeeds!
        del_br_tok = self.daemon.engine.mint_unlock_token(
            project_id="sandbox",
            action_type="approve_delete",
            target_patterns=["branch:temp-branch"],
            reason="Owner approved cleaning temp branch",
            single_use=True,
            owner_tty=True,
        )
        env_del = os.environ.copy()
        env_del["NYX_BOARD_UNLOCK_TOKENS"] = del_br_tok["token"]
        r_del_br_ok = _git(wt_path, "push", "origin", "--delete", "temp-branch", env=env_del, check=False)
        self.assertEqual(r_del_br_ok.returncode, 0, r_del_br_ok.stderr)

        # 4. aw-merge BEFORE Stage 1 + Stage 2 verification MUST refuse!
        env_cli = os.environ.copy()
        env_cli["NYX_BOARD_HOME"] = str(self.ctrl_home)
        env_cli["NYX_BOARD_NO_AUTOSTART"] = "1"
        r_aw_early = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "task/t1",
                "--agent-id",
                "head-main",
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(r_aw_early.returncode, 0)
        self.assertIn("GATE_VIOLATION", r_aw_early.stdout)

        # 5. Complete full 3-party verification (Builder submit -> independent Stage 1 -> Head Stage 2)
        self.client.call(
            "submit_build",
            {
                "ticket_id": b_tk["id"],
                "agent_id": "builder-sonnet",
                "commit_sha": commit_sha,
                "touched_paths": ["src/feature.py"],
                "diff_summary": "Added src/feature.py",
            },
        )
        self.client.call(
            "issue_ticket",
            {
                "task_id": task["id"],
                "role": "verifier",
                "worktree_path": str(wt_path),
                "head_agent_id": "head-main",
                "assigned_agent_id": "verifier-grok",
                "assigned_model": "grok-3",
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": task["id"],
                "stage": 1,
                "agent_id": "verifier-grok",
                "model": "grok-3",
                "verdict": "PASS",
                "diff_commit_sha": commit_sha,
                "summary": "Verified feature.py cleanly",
                "checks": [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}],
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": task["id"],
                "stage": 2,
                "agent_id": "head-main",
                "model": "gemini-4-neon",
                "verdict": "PASS",
                "diff_commit_sha": commit_sha,
                "summary": "Head independently verified diff",
                "checks": [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}],
            },
        )

        # 6. aw-merge --dry-run succeeds without changing main
        main_before = _git(self.ship, "rev-parse", "main").stdout.strip()
        r_dry = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "task/t1",
                "--agent-id",
                "head-main",
                "--dry-run",
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stdout + r_dry.stderr)
        self.assertTrue(json.loads(r_dry.stdout)["authorized"])
        self.assertEqual(_git(self.ship, "rev-parse", "main").stdout.strip(), main_before)

        # 7. Real `nyx-aw-merge --push` lands atomically, syncs LIVE + LOCAL + GITHUB, passes bare pre-receive,
        # marks task LANDED, reconciles, and refreshes read-only snapshots!
        r_land = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "task/t1",
                "--agent-id",
                "head-main",
                "--push",
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r_land.returncode, 0, r_land.stdout + r_land.stderr)
        land_out = json.loads(r_land.stdout)
        self.assertTrue(land_out["landed"])
        self.assertEqual(land_out["task"]["state"], "LANDED")
        self.assertEqual(land_out["sync_live_sha"], commit_sha)
        self.assertEqual(land_out["sync_local_sha"], commit_sha)
        self.assertEqual(land_out["sync_github_sha"], commit_sha)
        self.assertTrue(land_out["reconcile"]["sync"]["in_sync"])

        # Verify all 3 git repos physically match commit_sha!
        self.assertEqual(_git(self.ship, "rev-parse", "main").stdout.strip(), commit_sha)
        self.assertEqual(_git(self.live, "rev-parse", "HEAD").stdout.strip(), commit_sha)
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/main").stdout.strip(), commit_sha)

        # Verify read-only snapshots exist and report IN SYNC + LANDED
        todo_md = (self.state_dir / "MASTER-TODO.md").read_text(encoding="utf-8")
        self.assertIn("**IN SYNC**", todo_md)
        self.assertIn(commit_sha[:12], todo_md)

        # 8. Rule 12 ancestry check: stale branch descending from main_before MUST be refused by aw-merge!
        _git(self.ship, "branch", "stale-br", main_before)
        r_stale = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "stale-br",
                "--agent-id",
                "head-main",
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(r_stale.returncode, 0)
        self.assertIn("ancestry check", r_stale.stdout)

        # 8b. Rule 12 force-push history rewrite on bare origin main MUST be refused by pre-receive!
        r_force = _git(self.ship, "push", "--force", "origin", "stale-br:main", check=False)
        self.assertNotEqual(r_force.returncode, 0)
        self.assertIn("non-fast-forward", r_force.stderr)

        # 9. Verify Phase 2a MCP tools (`board_reconcile`, `board_render_snapshots`, `board_verify_commit`)!
        mcp_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "board_verify_commit",
                    "arguments": {
                        "project_id": "sandbox",
                        "commit_sha": commit_sha,
                        "touched_paths": ["src/feature.py"],
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "board_reconcile",
                    "arguments": {"project_id": "sandbox", "run_health": False},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "board_render_snapshots",
                    "arguments": {"project_id": "sandbox"},
                },
            },
        ]
        mcp_proc = subprocess.run(
            [str(MCP_BIN)],
            input="\n".join(json.dumps(r) for r in mcp_reqs) + "\n",
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(mcp_proc.returncode, 0, mcp_proc.stderr)
        resps = {json.loads(ln)["id"]: json.loads(ln) for ln in mcp_proc.stdout.splitlines() if ln.strip()}
        self.assertTrue(resps[2]["result"]["structuredContent"]["authorized"])
        self.assertTrue(resps[3]["result"]["structuredContent"]["sync"]["in_sync"])
        self.assertEqual(resps[4]["result"]["structuredContent"]["master_todo_mode"], "0o444")

    def test_aw_merge_unrelated_dirty_branch_push_rollback_and_strict_sync_live(self) -> None:
        """Regressions #2 & #3: dirty unrelated checkout allowed, failed sync_live/push never silent & rolls back."""
        # Create and verify a clean task on branch task/t2
        task = self.client.call(
            "create_task",
            {
                "project_id": "sandbox",
                "title": "Rollback and update-ref test",
                "description": "Add src/mod2.py",
                "reality_evidence": "Verified missing.",
                "required_tier": "mid",
                "agent_id": "head-main",
            },
        )
        wt = self.root / "wt-t2"
        _git(self.ship, "worktree", "add", "-b", "task/t2", str(wt), "main")
        tk = self.client.call(
            "issue_ticket",
            {
                "task_id": task["id"],
                "role": "builder",
                "worktree_path": str(wt),
                "head_agent_id": "head-main",
                "allowed_write_globs": ["src/**"],
                "assigned_agent_id": "builder-2",
                "assigned_model": "claude-3-7-sonnet",
            },
        )
        (wt / "src" / "mod2.py").write_text("X = 2\n", encoding="utf-8")
        _git(wt, "add", "src/mod2.py")
        _git(wt, "commit", "-m", "Add mod2.py")
        sha = _git(wt, "rev-parse", "HEAD").stdout.strip()

        self.client.call(
            "submit_build",
            {
                "ticket_id": tk["id"],
                "agent_id": "builder-2",
                "commit_sha": sha,
                "touched_paths": ["src/mod2.py"],
                "diff_summary": "Add mod2.py",
            },
        )
        self.client.call(
            "issue_ticket",
            {
                "task_id": task["id"],
                "role": "verifier",
                "worktree_path": str(wt),
                "head_agent_id": "head-main",
                "assigned_agent_id": "verifier-2",
                "assigned_model": "grok-3",
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": task["id"],
                "stage": 1,
                "agent_id": "verifier-2",
                "model": "grok-3",
                "verdict": "PASS",
                "diff_commit_sha": sha,
                "summary": "S1 OK",
                "checks": [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}],
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": task["id"],
                "stage": 2,
                "agent_id": "head-main",
                "model": "gemini-4-neon",
                "verdict": "PASS",
                "diff_commit_sha": sha,
                "summary": "S2 OK",
                "checks": [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}],
            },
        )

        # Switch self.ship onto an UNRELATED branch with dirty uncommitted edits!
        main_before = _git(self.ship, "rev-parse", "refs/heads/main").stdout.strip()
        live_before = _git(self.live, "rev-parse", "HEAD").stdout.strip()
        _git(self.ship, "checkout", "-b", "unrelated-wip")
        (self.ship / "docs" / "scratch-notes.md").write_text("dirty wip notes\n", encoding="utf-8")

        env_cli = os.environ.copy()
        env_cli["NYX_BOARD_HOME"] = str(self.ctrl_home)
        env_cli["NYX_BOARD_NO_AUTOSTART"] = "1"

        # (a) Dirty live checkout MUST fail sync_live loudly (never silently swallow!)
        dirty_live_file = self.live / "untracked-live.txt"
        dirty_live_file.write_text("dirty live\n", encoding="utf-8")
        r_dirty_live = subprocess.run(
            [str(AW_MERGE_BIN), "--json", "--project", "sandbox", "--source", "task/t2", "--agent-id", "head-main"],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(r_dirty_live.returncode, 0)
        self.assertIn("live_repo_path", r_dirty_live.stdout)
        self.assertEqual(_git(self.ship, "rev-parse", "refs/heads/main").stdout.strip(), main_before)
        dirty_live_file.unlink()

        # (b) Simulate push failure -> ship_branch AND live MUST cleanly roll back to pre-merge SHAs!
        _git(self.ship, "remote", "set-url", "origin", str(self.root / "nonexistent-remote.git"))
        r_push_fail = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "task/t2",
                "--agent-id",
                "head-main",
                "--push",
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(r_push_fail.returncode, 0)
        self.assertIn("rolled back", r_push_fail.stdout)
        self.assertEqual(_git(self.ship, "rev-parse", "refs/heads/main").stdout.strip(), main_before)
        self.assertEqual(_git(self.live, "rev-parse", "HEAD").stdout.strip(), live_before)

        # (c) Restore valid origin -> aw-merge lands cleanly via atomic update-ref DESPITE dirty unrelated-wip!
        _git(self.ship, "remote", "set-url", "origin", str(self.bare))
        r_ok = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "task/t2",
                "--agent-id",
                "head-main",
                "--push",
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=25,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        out = json.loads(r_ok.stdout)
        self.assertEqual(out["ship_update_strategy"], "update-ref")
        self.assertEqual(_git(self.ship, "rev-parse", "refs/heads/main").stdout.strip(), sha)
        self.assertEqual(_git(self.live, "rev-parse", "HEAD").stdout.strip(), sha)
        self.assertEqual(_git(self.bare, "rev-parse", "refs/heads/main").stdout.strip(), sha)
        # Unrelated dirty file in self.ship was NOT touched or wiped!
        self.assertEqual((self.ship / "docs" / "scratch-notes.md").read_text(encoding="utf-8"), "dirty wip notes\n")

    def test_single_use_unlock_token_full_hook_lifecycle_and_replay_block(self) -> None:
        """Regression #4: single_use=True token works through pre-commit -> submit_build -> aw-merge -> pre-receive -> land_task, then blocks replay."""
        # Add an obsolete file first on main via a fresh setup repo
        (self.ship / "src" / "obsolete.py").write_text("OLD = 1\n", encoding="utf-8")
        # Commit directly with --no-verify purely for test fixture baseline, then sync bare & live
        _git(self.ship, "add", "src/obsolete.py")
        _git(self.ship, "commit", "--no-verify", "-m", "Fixture: add obsolete.py")
        fixture_sha = _git(self.ship, "rev-parse", "HEAD").stdout.strip()
        # Update bare & live fixtures directly
        _git(self.bare, "fetch", str(self.ship), "main:main")
        _git(self.live, "pull", "--ff-only", "origin", "main")

        # Create Task 1 (touches locked theme/bar.qml + deletes src/obsolete.py)
        task1 = self.client.call(
            "create_task",
            {
                "project_id": "sandbox",
                "title": "Fable edit + delete obsolete",
                "description": "Update theme/bar.qml and remove src/obsolete.py",
                "reality_evidence": "Checked theme/bar.qml and src/obsolete.py exist.",
                "required_tier": "mid",
                "target_paths": ["theme/bar.qml", "src/obsolete.py"],
                "agent_id": "head-main",
            },
        )
        self.assertEqual(task1["specialist_tag"], "fable")

        wt1 = self.root / "wt-singleuse-1"
        _git(self.ship, "worktree", "add", "-b", "task/su1", str(wt1), fixture_sha)
        tk1 = self.client.call(
            "issue_ticket",
            {
                "task_id": task1["id"],
                "role": "builder",
                "worktree_path": str(wt1),
                "head_agent_id": "head-main",
                "allowed_write_globs": ["theme/**", "src/obsolete.py"],
                "assigned_agent_id": "fable-worker",
                "assigned_model": "claude-3-7-sonnet",
                "specialist_tag": "fable",
            },
        )

        # Mint SINGLE-USE Owner tokens scoped to task1
        path_tok = self.daemon.engine.mint_unlock_token(
            project_id="sandbox",
            task_id=task1["id"],
            action_type="unlock_path",
            target_patterns=["theme/bar.qml"],
            reason="Owner approved single-use Fable edit",
            single_use=True,
            owner_tty=True,
        )["token"]
        del_tok = self.daemon.engine.mint_unlock_token(
            project_id="sandbox",
            task_id=task1["id"],
            action_type="approve_delete",
            target_patterns=["src/obsolete.py"],
            reason="Owner approved deleting src/obsolete.py",
            single_use=True,
            owner_tty=True,
        )["token"]

        # Step 1: Real `git commit` triggers pre-commit -> passes AND does NOT burn tokens yet!
        (wt1 / "theme" / "bar.qml").write_text("// updated fable theme\n", encoding="utf-8")
        _git(wt1, "add", "theme/bar.qml")
        _git(wt1, "rm", "src/obsolete.py")
        c_env = os.environ.copy()
        c_env["NYX_BOARD_UNLOCK_TOKENS"] = f"{path_tok},{del_tok}"
        r_cm = _git(wt1, "commit", "-m", "Fable edit + delete obsolete.py", env=c_env, check=False)
        self.assertEqual(r_cm.returncode, 0, r_cm.stderr)
        sha1 = _git(wt1, "rev-parse", "HEAD").stdout.strip()

        # Tokens must STILL have used_count == 0 right after pre-commit!
        active_toks = {t["token"]: t for t in self.daemon.engine.list_unlock_tokens(project_id="sandbox", active_only=False)}
        self.assertEqual(active_toks[path_tok]["used_count"], 0)
        self.assertEqual(active_toks[del_tok]["used_count"], 0)

        # Step 2: submit_build binds tokens to tk1; Stage 1 + Stage 2 PASS
        self.client.call(
            "submit_build",
            {
                "ticket_id": tk1["id"],
                "agent_id": "fable-worker",
                "commit_sha": sha1,
                "touched_paths": ["theme/bar.qml"],
                "deleted_paths": ["src/obsolete.py"],
                "diff_summary": "Updated Fable theme and removed obsolete.py",
                "unlock_tokens": [path_tok, del_tok],
            },
        )
        self.client.call(
            "issue_ticket",
            {
                "task_id": task1["id"],
                "role": "verifier",
                "worktree_path": str(wt1),
                "head_agent_id": "head-main",
                "assigned_agent_id": "verifier-su",
                "assigned_model": "grok-3",
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": task1["id"],
                "stage": 1,
                "agent_id": "verifier-su",
                "model": "grok-3",
                "verdict": "PASS",
                "diff_commit_sha": sha1,
                "summary": "S1 verified",
                "checks": [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}],
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": task1["id"],
                "stage": 2,
                "agent_id": "head-main",
                "model": "gemini-4-neon",
                "verdict": "PASS",
                "diff_commit_sha": sha1,
                "summary": "S2 verified",
                "checks": [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}],
            },
        )

        # Step 3: aw-merge --push runs verify_commit_authorization -> real bare pre-receive -> land_task!
        env_cli = os.environ.copy()
        env_cli["NYX_BOARD_HOME"] = str(self.ctrl_home)
        env_cli["NYX_BOARD_NO_AUTOSTART"] = "1"
        r_land = subprocess.run(
            [
                str(AW_MERGE_BIN),
                "--json",
                "--project",
                "sandbox",
                "--source",
                "task/su1",
                "--agent-id",
                "head-main",
                "--push",
                "--unlock-token",
                path_tok,
                "--unlock-token",
                del_tok,
            ],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=25,
        )
        self.assertEqual(r_land.returncode, 0, r_land.stdout + r_land.stderr)
        self.assertEqual(json.loads(r_land.stdout)["task"]["state"], "LANDED")

        # Step 4: Attempting to REPLAY path_tok on a DIFFERENT task/ticket is BLOCKED at pre-commit!
        task2 = self.client.call(
            "create_task",
            {
                "project_id": "sandbox",
                "title": "Replay attempt on Fable theme",
                "description": "Try reusing single-use token",
                "reality_evidence": "Checked theme/bar.qml",
                "target_paths": ["theme/bar.qml"],
                "agent_id": "head-main",
            },
        )
        wt2 = self.root / "wt-singleuse-2"
        _git(self.ship, "worktree", "add", "-b", "task/su2", str(wt2), "main")
        self.client.call(
            "issue_ticket",
            {
                "task_id": task2["id"],
                "role": "builder",
                "worktree_path": str(wt2),
                "head_agent_id": "head-main",
                "allowed_write_globs": ["theme/**"],
                "assigned_agent_id": "fable-worker-2",
                "assigned_model": "claude-3-7-sonnet",
                "specialist_tag": "fable",
            },
        )
        (wt2 / "theme" / "bar.qml").write_text("// unauthorized replay\n", encoding="utf-8")
        _git(wt2, "add", "theme/bar.qml")
        replay_env = os.environ.copy()
        replay_env["NYX_BOARD_UNLOCK_TOKENS"] = path_tok
        r_replay = _git(wt2, "commit", "-m", "Replay token", env=replay_env, check=False)
        self.assertNotEqual(r_replay.returncode, 0)
        self.assertIn("already consumed", r_replay.stderr)

    def test_require_ticket_for_commits_enforced_in_pre_commit(self) -> None:
        """Regression #6: when require_ticket_for_commits=True, non-Head commits outside an active builder ticket fail."""
        self.client.call(
            "update_project",
            {
                "project_id": "sandbox",
                "agent_id": "head-main",
                "require_ticket_for_commits": True,
            },
        )

        # Create a non-ticket feature worktree
        rogue_wt = self.root / "wt-rogue"
        _git(self.ship, "worktree", "add", "-b", "rogue-feature", str(rogue_wt), "main")
        (rogue_wt / "src" / "rogue.py").write_text("ROGUE = 1\n", encoding="utf-8")
        _git(rogue_wt, "add", "src/rogue.py")

        # 1. Non-Head commit without active ticket -> REFUSED!
        r_no_tk = _git(rogue_wt, "commit", "-m", "Unticketed commit", check=False)
        self.assertNotEqual(r_no_tk.returncode, 0)
        self.assertIn("require_ticket_for_commits", r_no_tk.stderr)

        # 2. Bogus NYX_BOARD_TICKET -> REFUSED!
        bad_env = os.environ.copy()
        bad_env["NYX_BOARD_TICKET"] = "TK-9999"
        r_bad_tk = _git(rogue_wt, "commit", "-m", "Fake ticket commit", env=bad_env, check=False)
        self.assertNotEqual(r_bad_tk.returncode, 0)
        self.assertIn("not an ACTIVE builder ticket", r_bad_tk.stderr)

        # 3. Signed-in active Head on feature branch -> ALLOWED!
        head_env = os.environ.copy()
        head_env["NYX_BOARD_AGENT_ID"] = "head-main"
        r_head = _git(rogue_wt, "commit", "-m", "Head commit on feature branch", env=head_env, check=False)
        self.assertEqual(r_head.returncode, 0, r_head.stderr)

    def test_aw_merge_syncs_separate_live_subdir_repo(self) -> None:
        """Regression #2b: aw-merge mirrors verified subdir changes cleanly into a separate live_repo_path."""
        sub_root = self.root / "subdir-land"
        sub_root.mkdir()
        ship = sub_root / "ship"
        live_qs = sub_root / "live_qs"
        ship.mkdir()
        _git(ship, "init", "-b", "main")
        _git(ship, "config", "user.name", "Tester")
        _git(ship, "config", "user.email", "t@sandbox.local")
        (ship / "quickshell").mkdir()
        (ship / "quickshell" / "panel.qml").write_text("// v1\n", encoding="utf-8")
        _git(ship, "add", "-A")
        _git(ship, "commit", "-m", "Init ship")

        live_qs.mkdir()
        _git(live_qs, "init", "-b", "main")
        _git(live_qs, "config", "user.name", "Tester")
        _git(live_qs, "config", "user.email", "t@sandbox.local")
        (live_qs / "panel.qml").write_text("// v1\n", encoding="utf-8")
        _git(live_qs, "add", "-A")
        _git(live_qs, "commit", "-m", "Init live_qs")

        self.client.call(
            "create_project",
            {
                "project_id": "qs-sub",
                "name": "QS Subdir",
                "repo_path": str(ship),
                "live_repo_path": str(live_qs),
                "live_subdir": "quickshell",
                "state_dir": str(sub_root / "state"),
            },
        )
        self.client.call("claim_head", {"project_id": "qs-sub", "agent_id": "h-qs", "model": "gemini-4-neon"})
        t = self.client.call(
            "create_task",
            {
                "project_id": "qs-sub",
                "title": "Update panel.qml",
                "description": "Bump panel to v2",
                "reality_evidence": "Checked quickshell/panel.qml",
                "agent_id": "h-qs",
            },
        )
        wt = sub_root / "wt-qs"
        _git(ship, "worktree", "add", "-b", "task/qs1", str(wt), "main")
        tk = self.client.call(
            "issue_ticket",
            {
                "task_id": t["id"],
                "role": "builder",
                "worktree_path": str(wt),
                "head_agent_id": "h-qs",
                "allowed_write_globs": ["quickshell/**"],
                "assigned_agent_id": "b-qs",
                "assigned_model": "claude-3-7-sonnet",
            },
        )
        (wt / "quickshell" / "panel.qml").write_text("// v2\n", encoding="utf-8")
        _git(wt, "add", "quickshell/panel.qml")
        _git(wt, "commit", "-m", "Panel v2")
        sha = _git(wt, "rev-parse", "HEAD").stdout.strip()

        self.client.call(
            "submit_build",
            {
                "ticket_id": tk["id"],
                "agent_id": "b-qs",
                "commit_sha": sha,
                "touched_paths": ["quickshell/panel.qml"],
                "diff_summary": "Panel v2",
            },
        )
        self.client.call(
            "issue_ticket",
            {
                "task_id": t["id"],
                "role": "verifier",
                "worktree_path": str(wt),
                "head_agent_id": "h-qs",
                "assigned_agent_id": "v-qs",
                "assigned_model": "grok-3",
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": t["id"],
                "stage": 1,
                "agent_id": "v-qs",
                "model": "grok-3",
                "verdict": "PASS",
                "diff_commit_sha": sha,
                "summary": "Verified",
                "checks": [{"command": "true", "exit_code": 0, "output": "ok"}],
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": t["id"],
                "stage": 2,
                "agent_id": "h-qs",
                "model": "gemini-4-neon",
                "verdict": "PASS",
                "diff_commit_sha": sha,
                "summary": "Head verified",
                "checks": [{"command": "true", "exit_code": 0, "output": "ok"}],
            },
        )

        env_cli = os.environ.copy()
        env_cli["NYX_BOARD_HOME"] = str(self.ctrl_home)
        env_cli["NYX_BOARD_NO_AUTOSTART"] = "1"
        r = subprocess.run(
            [str(AW_MERGE_BIN), "--json", "--project", "qs-sub", "--source", "task/qs1", "--agent-id", "h-qs"],
            env=env_cli,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["landed"])
        self.assertTrue(out["reconcile"]["sync"]["in_sync"])
        self.assertEqual(out["reconcile"]["sync"]["live_vs_ship"], "tree_equal")
        self.assertEqual((live_qs / "panel.qml").read_text(encoding="utf-8"), "// v2\n")


if __name__ == "__main__":
    unittest.main()
