"""Headless Textual Pilot tests for solid-black AGY `nyx-board ui` (95x30 + 130x36), Hyprland toggle, and demo."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from nyxus_board.client import ControlPlaneClient
from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon

HAS_TEXTUAL = importlib.util.find_spec("textual") is not None
ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)


@unittest.skipUnless(HAS_TEXTUAL, "textual not available in this Python interpreter")
class TextualUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = resolve_config(home_dir=self.root / "ctrl", auto_start_daemon=False)

        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "UI Tester")
        _git(self.repo, "config", "user.email", "ui@sandbox.local")
        (self.repo / "README.md").write_text("# UI Sandbox\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "Init")

        _git(self.repo, "checkout", "-b", "wip/unmerged-branch")
        (self.repo / "wip.txt").write_text("wip\n", encoding="utf-8")
        _git(self.repo, "add", "wip.txt")
        _git(self.repo, "commit", "-m", "Unmerged branch commit")
        _git(self.repo, "checkout", "main")

        self.daemon = ControlPlaneDaemon(self.cfg, janitor_interval_seconds=0, reconcile_interval_seconds=0)
        self.thread = threading.Thread(
            target=self.daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

        self.client = ControlPlaneClient(self.cfg, client_kind="cli")
        self.client.call(
            "create_project",
            {
                "project_id": "ui-demo",
                "name": "UI Demo Project",
                "repo_path": str(self.repo),
                "target_machine": "build-box",
                "state_dir": str(self.root / "state"),
            },
        )
        self.client.call(
            "create_project",
            {
                "project_id": "ui-second",
                "name": "Second Project",
                "repo_path": str(self.repo),
                "state_dir": str(self.root / "state2"),
            },
        )
        self.client.call(
            "claim_head",
            {"project_id": "ui-demo", "agent_id": "head-ui", "model": "gemini-4-neon"},
        )
        self.client.call(
            "add_lock",
            {
                "project_id": "ui-demo",
                "zone": "FABLE",
                "pattern": "theme/**",
                "specialist_tag": "fable",
                "description": "Fable theme lock",
                "agent_id": "head-ui",
            },
        )
        self.client.call(
            "add_lock",
            {
                "project_id": "ui-demo",
                "zone": "SYSTEM",
                "pattern": "boot/**",
                "description": "System boot lock",
                "agent_id": "head-ui",
            },
        )
        self.t_queued = self.client.call(
            "create_task",
            {
                "project_id": "ui-demo",
                "title": "Queued UI row [with brackets]",
                "description": "Tests rich markup escaping",
                "reality_evidence": "Checked repo cleanly.",
                "required_tier": "mid",
                "agent_id": "head-ui",
            },
        )
        self.t_build = self.client.call(
            "create_task",
            {
                "project_id": "ui-demo",
                "title": "Building roster task",
                "description": "Active builder in roster",
                "reality_evidence": "Checked src/.",
                "required_tier": "mid",
                "agent_id": "head-ui",
            },
        )
        self.client.call(
            "issue_ticket",
            {
                "task_id": self.t_build["id"],
                "role": "builder",
                "worktree_path": str(self.root / "wt-b"),
                "head_agent_id": "head-ui",
                "allowed_write_globs": ["src/**"],
                "assigned_agent_id": "builder-sonnet",
                "assigned_model": "claude-3-7-sonnet",
            },
        )
        self.t_s1 = self.client.call(
            "create_task",
            {
                "project_id": "ui-demo",
                "title": "Stage 1 queued verification task",
                "description": "Staged codex build",
                "reality_evidence": "Checked hooks/.",
                "required_tier": "mid",
                "priority": 1,
                "agent_id": "head-ui",
            },
        )
        tk_s1 = self.client.call(
            "issue_ticket",
            {
                "task_id": self.t_s1["id"],
                "role": "builder",
                "worktree_path": str(self.root / "wt-s1"),
                "head_agent_id": "head-ui",
                "allowed_write_globs": ["src/**"],
                "assigned_agent_id": "builder-codex",
                "assigned_model": "codex-1",
            },
        )
        self.client.call(
            "submit_build",
            {
                "ticket_id": tk_s1["id"],
                "agent_id": "builder-codex",
                "commit_sha": "abc1234567890",
                "touched_paths": ["src/hooks.py"],
                "diff_summary": "Stage 1 candidate ready",
            },
        )
        self.t_s2 = self.client.call(
            "create_task",
            {
                "project_id": "ui-demo",
                "title": "Stage 2 Head verification task",
                "description": "Flagship build awaiting Head review",
                "reality_evidence": "Checked boot/.",
                "required_tier": "flagship",
                "priority": 1,
                "agent_id": "head-ui",
            },
        )
        tk_s2 = self.client.call(
            "issue_ticket",
            {
                "task_id": self.t_s2["id"],
                "role": "builder",
                "worktree_path": str(self.root / "wt-s2"),
                "head_agent_id": "head-ui",
                "allowed_write_globs": ["src/**"],
                "assigned_agent_id": "builder-opus",
                "assigned_model": "claude-opus-4-6",
            },
        )
        self.client.call(
            "submit_build",
            {
                "ticket_id": tk_s2["id"],
                "agent_id": "builder-opus",
                "commit_sha": "def9876543210",
                "touched_paths": ["src/boot.py"],
                "diff_summary": "Stage 2 candidate ready",
            },
        )
        self.client.call(
            "issue_ticket",
            {
                "task_id": self.t_s2["id"],
                "role": "verifier",
                "worktree_path": str(self.root / "wt-s2"),
                "head_agent_id": "head-ui",
                "assigned_agent_id": "verifier-grok",
                "assigned_model": "grok-3",
            },
        )
        self.client.call(
            "submit_verdict",
            {
                "task_id": self.t_s2["id"],
                "stage": 1,
                "agent_id": "verifier-grok",
                "model": "grok-3",
                "verdict": "PASS",
                "diff_commit_sha": "def9876543210",
                "summary": "Independent Stage 1 diff & tests passed cleanly.",
                "checks": [{"command": "unittest", "exit_code": 0, "output": "OK"}],
            },
        )
        self.t_held = self.client.call(
            "create_task",
            {
                "project_id": "ui-demo",
                "title": "Held task for Owner queue",
                "description": "Held task",
                "reality_evidence": "Checked repo cleanly.",
                "agent_id": "head-ui",
            },
        )
        self.client.call(
            "hold_task",
            {"task_id": self.t_held["id"], "reason": "Waiting on Owner", "agent_id": "head-ui"},
        )
        self.client.call(
            "post_message",
            {
                "project_id": "ui-demo",
                "author_role": "head",
                "author_id": "head-ui",
                "model": "gemini-4-neon",
                "body": "Earlier coordinator note [safe brackets]",
            },
        )
        self.latest_msg = self.client.call(
            "post_message",
            {
                "project_id": "ui-demo",
                "author_role": "verifier",
                "author_id": "verifier-grok",
                "model": "grok-3",
                "task_id": self.t_s2["id"],
                "body": "Stage 1 PASS recorded with zero stderr suppression.",
            },
        )
        self.proposal = self.client.call(
            "propose",
            {
                "project_id": "ui-demo",
                "author_agent": "builder-sonnet",
                "author_model": "claude-3-7-sonnet",
                "related_task_id": self.t_build["id"],
                "title": "Add negative-cache telemetry for lock misses",
                "rationale": "Noticed repeated glob misses while building T-0002; clean isolated follow-up.",
                "area": "performance",
                "impact": "med",
            },
        )
        self.client.call(
            "review_proposal",
            {
                "proposal_id": self.proposal["id"],
                "head_agent_id": "head-ui",
                "head_note": "Vetted cleanly; ready to promote to QUEUED.",
                "recommendation": "bring_to_owner",
            },
        )
        # Keep self.latest_msg pointing to the actual latest message on the board feed
        self.latest_msg = self.client.call(
            "post_message",
            {
                "project_id": "ui-demo",
                "author_role": "verifier",
                "author_id": "verifier-grok",
                "model": "grok-3",
                "task_id": self.t_s2["id"],
                "body": "Stage 1 PASS confirmed on latest diff.",
            },
        )

    def tearDown(self) -> None:
        self.daemon.shutdown()
        self.thread.join(timeout=3.0)
        self.daemon.server_close()
        self.tmp.cleanup()

    def test_95x30_full_width_big_banner_mascots_and_view_focus_hotkeys(self) -> None:
        """At 95x30: single full-width stacked layout, big 3-line ASCII art + mascots, 1/2/3 view focus, zero raw JSON."""
        from rich.console import Console
        from textual.containers import Container, Vertical
        from textual.widgets import Input, ListView, Static

        from nyxus_board.tui import (
            ASCII_BANNER_LINES,
            BANNER_SUBTITLE,
            NyxusBoardApp,
            PostRowItem,
        )

        self.assertIn("background: #000000;", NyxusBoardApp.CSS)
        self.client.call("reconcile_project", {"project_id": "ui-demo", "run_health": False})

        def _capture_95x30(app: NyxusBoardApp) -> tuple[str, list[str]]:
            console = Console(
                file=io.StringIO(),
                width=95,
                height=30,
                record=True,
                legacy_windows=False,
                force_terminal=False,
            )
            console.print(app.screen._compositor.render_full_update())
            rendered = console.export_text()
            return rendered, rendered.splitlines()[:30]

        async def _scenario() -> None:
            app = NyxusBoardApp(
                config=self.cfg, project_id="ui-demo", refresh_seconds=0, animate_mascots=False
            )
            async with app.run_test(size=(95, 30)) as pilot:
                await pilot.pause()

                ws = app.query_one("#workspace", Container)
                mh = app.query_one("#masthead", Vertical)
                self.assertTrue(ws.has_class("view-all"))
                self.assertTrue(mh.has_class("banner-standard"))
                # Single full-width stacked layout (zero sidebar / zero Locks & Controls box)
                self.assertEqual(len(app.query("#right-col")), 0)
                self.assertEqual(len(app.query("#locks-pane")), 0)
                self.assertEqual(app.query_one("#agents-pane").region.width, 95)
                self.assertEqual(app.query_one("#board-pane").region.width, 95)
                self.assertEqual(app.query_one("#feed-pane").region.width, 95)

                # Docked bottom prompt & hotkey footer stay strictly inside the 30-row viewport
                prompt_region = app.query_one("#feed-input", Input).region
                footer_region = app.query_one("#keybind-footer", Static).region
                self.assertGreater(prompt_region.height, 0)
                self.assertLessEqual(prompt_region.bottom, 30)
                self.assertGreater(footer_region.height, 0)
                self.assertLessEqual(footer_region.bottom, 30)

                rendered, lines = _capture_95x30(app)

                # Row 1: blank top padding; Rows 2-4: BIG 3-line NYXUS SUXYN art + ringed planet & crescent; Row 5: shooting stars
                self.assertEqual(lines[0].strip(), "")
                self.assertIn(ASCII_BANNER_LINES[0], lines[1])
                self.assertIn("▄█▄╱", lines[1])
                self.assertIn("─━███━─", lines[2])
                self.assertIn("◐", lines[2])
                self.assertIn(BANNER_SUBTITLE, lines[4])
                self.assertIn("·─━✦", lines[4])

                # Row 6: Project + LIVE=SHIP sync | coordinator TTL + alerts + 12h clock (zero right-clip!)
                self.assertIn("LIVE=SHIP", lines[5])
                self.assertIn("coordinator", lines[5])
                self.assertIn("alerts 1", lines[5])
                self.assertRegex(lines[5], r"\b\d{1,2}:\d{2} (AM|PM)\b")

                # Row 7: Always-visible literal armed lock badges + quiet `ideas 1` indicator (non-clipped at 95 cols!)
                self.assertIn("locks: NO-DELETE", lines[6])
                self.assertIn("FABLE", lines[6])
                self.assertIn("SYSTEM", lines[6])
                self.assertIn("ideas 1", lines[6])

                # ALL 5 roster tiles visibly rendered without clipping at 95x30
                for member in ("coordinator ♛", "monitor", "builder-sonnet", "builder-codex", "builder-opus"):
                    self.assertIn(member, rendered)

                # Visible `▸` selection cursor + active-pane indicator (`● Board` active, `○ Posts` muted)
                self.assertIn("● Board", rendered)
                self.assertIn("○ Posts", rendered)
                self.assertIn("▸ [ALERT]", rendered)

                # Right-aligned action hint on Line 1 of detail strip + plain English Line 2 (zero raw JSON)
                self.assertIn("[Enter] inspect · [a] resolve", rendered)
                self.assertIn("Branch 'wip/unmerged-branch' is 1 commit ahead of main", rendered)
                self.assertNotIn("{", rendered)
                self.assertNotIn("}", rendered)

                # Posts ordered newest-first (#N at index 0 > #N-1 at index 1)
                post_items = list(app.query(PostRowItem))
                self.assertGreaterEqual(len(post_items), 2)
                self.assertEqual(post_items[0].msg_data["id"], self.latest_msg["id"])
                self.assertGreater(post_items[0].msg_data["id"], post_items[1].msg_data["id"])
                self.assertIn(f"#{self.latest_msg['id']}", rendered)

                # Bottom 2 rows show docked prompt and full hotkey bar (including 1/2/3 & q quit)
                bottom_text = "\n".join(lines[-3:])
                self.assertIn("> message…", bottom_text)
                self.assertIn("1 all · 2 board · 3 posts", bottom_text)
                self.assertIn("q quit", bottom_text)

                # Quick view-focus hotkeys: `2` expands Board, `3` expands Posts, `1` restores All
                await pilot.press("2")
                await pilot.pause()
                self.assertTrue(ws.has_class("view-board"))
                self.assertGreaterEqual(app.query_one("#board-list", ListView).region.height, 14)
                self.assertEqual(app.query_one("#agents-pane").region.height, 0)
                self.assertEqual(app.query_one("#feed-pane").region.height, 0)

                await pilot.press("3")
                await pilot.pause()
                self.assertTrue(ws.has_class("view-posts"))
                self.assertGreaterEqual(app.query_one("#posts-list", ListView).region.height, 14)
                self.assertGreater(app.query_one("#posts-detail-strip").region.height, 0)
                self.assertEqual(app.query_one("#board-pane").region.height, 0)

                await pilot.press("1")
                await pilot.pause()
                self.assertTrue(ws.has_class("view-all"))
                self.assertGreater(app.query_one("#agents-pane").region.height, 0)
                self.assertGreater(app.query_one("#board-pane").region.height, 0)
                self.assertGreater(app.query_one("#feed-pane").region.height, 0)

                # Typing 2 in feed composer does NOT hijack view mode
                await pilot.press("m")
                await pilot.pause()
                await pilot.press("2")
                await pilot.pause()
                self.assertTrue(ws.has_class("view-all"))
                self.assertEqual(app.query_one("#feed-input", Input).value, "2")
                app.query_one("#feed-input", Input).value = ""
                await pilot.press("escape")
                await pilot.pause()

                # Tab flips active indicator to `● Posts` and moves `▸` cursor onto newest post `#N`
                await pilot.press("tab")
                await pilot.pause()
                rendered_tab, _ = _capture_95x30(app)
                self.assertIn("○ Board", rendered_tab)
                self.assertIn("● Posts", rendered_tab)
                self.assertIn(f"▸ #{self.latest_msg['id']}", rendered_tab)
                self.assertIn("[Enter] full post", rendered_tab)

        asyncio.run(_scenario())

    def test_single_full_width_stacked_layout_across_80x24_100x32_130x42_180x55_and_mascots(self) -> None:
        """Verify unified full-width stacked layout, big ASCII banner (>=20 rows), animated mascots, and auto-fit Roster."""
        from rich.console import Console
        from textual.containers import Horizontal, Vertical
        from textual.widgets import ListView, Static

        from nyxus_board.tui import (
            ASCII_BANNER_LINES,
            BANNER_SUBTITLE,
            COMPACT_BANNER_TEXT,
            NyxusBoardApp,
            _render_banner_with_planet,
            _render_shooting_star_track,
        )

        self.client.call("reconcile_project", {"project_id": "ui-demo", "run_health": False})

        # Pure helper checks for Nyxus Starlight cosmic banner:
        # 1) Ringed planet & crescent hide gracefully at width < 80, show at >= 80, orbiting moon advances when active
        narrow_banner = _render_banner_with_planet(width=76, frame=0, active=True, has_alerts=False)
        self.assertNotIn("─━███━─", narrow_banner)
        self.assertIn(ASCII_BANNER_LINES[0], narrow_banner)
        p_f0 = _render_banner_with_planet(width=100, frame=0, active=True, has_alerts=False)
        p_f4 = _render_banner_with_planet(width=100, frame=4, active=True, has_alerts=False)
        p_idle = _render_banner_with_planet(width=100, frame=0, active=False, has_alerts=False)
        self.assertIn("─", p_f0)
        self.assertIn("╱", p_f0)
        self.assertIn("◐", p_f0)
        self.assertIn("✧", p_f0)
        self.assertNotEqual(p_f0, p_f4)
        self.assertNotIn("•", p_idle)

        # 2) Shooting stars (·─━✦ / ·─━★) streak across starfield track when active & gently twinkle when idle
        star_f0 = _render_shooting_star_track(inner_width=100, frame=0, active=True, has_alerts=False)
        star_f3 = _render_shooting_star_track(inner_width=100, frame=3, active=True, has_alerts=False)
        star_right = _render_shooting_star_track(inner_width=100, frame=32, active=True, has_alerts=False)
        star_idle = _render_shooting_star_track(inner_width=100, frame=0, active=False, has_alerts=False)
        self.assertIn(BANNER_SUBTITLE, star_f0)
        self.assertIn("━", star_f0)
        self.assertIn("✦", star_f0)
        self.assertIn("★", star_right)
        self.assertNotEqual(star_f0, star_f3)
        self.assertNotIn("━", star_idle)

        def _capture(app: NyxusBoardApp, w: int, h: int) -> tuple[str, list[str]]:
            console = Console(
                file=io.StringIO(),
                width=w,
                height=h,
                record=True,
                legacy_windows=False,
                force_terminal=False,
            )
            console.print(app.screen._compositor.render_full_update())
            txt = console.export_text()
            return txt, txt.splitlines()[:h]

        async def _scenario() -> None:
            # 1. Tiny <20-row fallback (80x18): cleanly collapses to 1-line compact banner without crashing
            app_micro = NyxusBoardApp(
                config=self.cfg, project_id="ui-demo", refresh_seconds=0, animate_mascots=False
            )
            async with app_micro.run_test(size=(80, 18)) as pilot:
                await pilot.pause()
                self.assertTrue(app_micro.query_one("#masthead", Vertical).has_class("banner-micro"))
                _, lines_18 = _capture(app_micro, 80, 18)
                self.assertIn(COMPACT_BANNER_TEXT, lines_18[0])
                self.assertIn("q quit", lines_18[-1])

            # 2. Single app resized live across 80x24 -> 100x32 -> 130x42 -> 180x55
            app = NyxusBoardApp(
                config=self.cfg, project_id="ui-demo", refresh_seconds=0, animate_mascots=False
            )
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()

                # 80x24: BIG 3-line ASCII banner + Alien Watcher + UFO STILL shown, 2-col Roster, detail + posts + q quit!
                self.assertEqual(len(app.query("#right-col")), 0)
                self.assertEqual(len(app.query("#locks-pane")), 0)
                self.assertTrue(app.query_one("#masthead", Vertical).has_class("banner-tight"))
                self.assertEqual(app.query_one("#board-pane").region.width, 80)
                self.assertEqual(app.query_one("#feed-pane").region.width, 80)
                self.assertGreater(app.query_one("#detail-strip").region.height, 0)
                self.assertGreater(app.query_one("#posts-list", ListView).region.height, 0)
                roster_rows_80 = list(app.query("#roster-body Horizontal"))
                self.assertEqual(len(roster_rows_80), 3)  # 5 members in 2 cols = 3 rows
                txt_80, lines_80 = _capture(app, 80, 24)
                self.assertIn(ASCII_BANNER_LINES[0], lines_80[0])
                self.assertIn("▄█▄╱", lines_80[0])
                self.assertIn("◐", lines_80[1])
                self.assertIn("·─━✦", lines_80[3])
                self.assertIn("locks: NO-DELETE", lines_80[5])
                self.assertIn("[Enter] inspect · [a] resolve", txt_80)
                self.assertIn("q quit", lines_80[-1])

                # Advance animated mascot frame and confirm UFO position changes cleanly
                sub_before = str(app.query_one("#banner-sub", Static).render())
                app.advance_mascot_frame()
                await pilot.pause()
                sub_after = str(app.query_one("#banner-sub", Static).render())
                self.assertNotEqual(sub_before, sub_after)

                # Live resize -> 100x32: full 100-col width, 3-col Roster (2 rows for 5 members), untruncated titles!
                await pilot.resize_terminal(100, 32)
                await pilot.pause()
                self.assertTrue(app.query_one("#masthead", Vertical).has_class("banner-standard"))
                self.assertEqual(app.query_one("#agents-pane").region.width, 100)
                self.assertEqual(app.query_one("#board-pane").region.width, 100)
                self.assertEqual(app.query_one("#feed-pane").region.width, 100)
                self.assertEqual(len(list(app.query("#roster-body Horizontal"))), 2)  # 5 members in 3 cols = 2 rows
                txt_100, lines_100 = _capture(app, 100, 32)
                self.assertEqual(lines_100[0].strip(), "")
                self.assertIn(ASCII_BANNER_LINES[0], lines_100[1])
                self.assertIn("Stage 1 queued verification task", txt_100)
                self.assertIn("q quit", lines_100[-1])

                # Live resize -> 130x42: full 130-col width, spacious banner, 3-col 3-line AGY Roster, Board hugs tasks!
                await pilot.resize_terminal(130, 42)
                await pilot.pause()
                self.assertTrue(app.query_one("#masthead", Vertical).has_class("banner-spacious"))
                self.assertEqual(app.query_one("#board-pane").region.width, 130)
                self.assertEqual(len(list(app.query("#roster-body Horizontal"))), 2)
                board_lv = app.query_one("#board-list", ListView)
                self.assertEqual(board_lv.region.height, len(board_lv.children))
                self.assertEqual(app.query_one("#detail-strip").region.y, board_lv.region.bottom)
                txt_130, lines_130 = _capture(app, 130, 42)
                self.assertIn(ASCII_BANNER_LINES[0], lines_130[1])
                self.assertIn("Queued UI row [with brackets]", txt_130)

                # Live resize -> 180x55: full 180-col width, ALL 5 members on ONE crisp row, zero dead gap!
                await pilot.resize_terminal(180, 55)
                await pilot.pause()
                self.assertTrue(app.query_one("#masthead", Vertical).has_class("banner-spacious"))
                self.assertEqual(app.query_one("#agents-pane").region.width, 180)
                self.assertEqual(app.query_one("#board-pane").region.width, 180)
                self.assertEqual(app.query_one("#feed-pane").region.width, 180)
                roster_rows_180 = list(app.query("#roster-body Horizontal"))
                self.assertEqual(len(roster_rows_180), 1)  # ALL 5 members on ONE crisp row!
                self.assertEqual(board_lv.region.height, len(board_lv.children))
                self.assertEqual(app.query_one("#detail-strip").region.y, board_lv.region.bottom)

        asyncio.run(_scenario())

    def test_wide_180x55_overlay_full_width_and_modals(self) -> None:
        from rich.console import Console
        from textual.containers import Vertical
        from textual.widgets import Input, ListView, Static

        from nyxus_board.tui import (
            ASCII_BANNER_LINES,
            BANNER_SUBTITLE,
            BoardRowItem,
            IdeasModal,
            NyxusBoardApp,
            OwnerApprovalModal,
            OwnerChallengeModal,
            PostDetailModal,
            PostRowItem,
            ProjectPickerModal,
            RulesModal,
            TaskDetailModal,
        )

        async def _scenario() -> None:
            app = NyxusBoardApp(
                config=self.cfg, project_id="ui-demo", refresh_seconds=0, animate_mascots=False
            )
            async with app.run_test(size=(180, 55)) as pilot:
                await pilot.pause()

                # 1. Full-width overlay: big 3-line ASCII art + mascots, zero sidebar, all 5 roster on 1 row
                mh = app.query_one("#masthead", Vertical)
                self.assertTrue(mh.has_class("banner-spacious"))
                self.assertEqual(len(app.query("#right-col")), 0)
                self.assertEqual(app.query_one("#board-pane").region.width, 180)
                self.assertEqual(len(list(app.query("#roster-body Horizontal"))), 1)

                console = Console(
                    file=io.StringIO(),
                    width=180,
                    height=55,
                    record=True,
                    legacy_windows=False,
                    force_terminal=False,
                )
                console.print(app.screen._compositor.render_full_update())
                overlay_lines = console.export_text().splitlines()[:55]
                self.assertEqual(overlay_lines[0].strip(), "")
                self.assertIn(ASCII_BANNER_LINES[0], overlay_lines[1])
                self.assertIn("▄█▄╱", overlay_lines[1])
                self.assertIn("◐", overlay_lines[2])
                self.assertIn(BANNER_SUBTITLE, overlay_lines[4])
                self.assertIn("·─━✦", overlay_lines[4])
                self.assertEqual(overlay_lines[5].strip(), "")

                # 2. All 5 roster tiles render cleanly on 1 row
                tiles = "\n".join(str(t.render()) for t in app.query(".roster-tile-tall"))
                for member in ("coordinator ♛", "monitor", "builder-sonnet", "builder-codex", "builder-opus"):
                    self.assertIn(member, tiles)

                # 3. Board urgency order: HELD -> STAGE 2 -> STAGE 1 -> BUILDING -> QUEUED
                rows = list(app.query(BoardRowItem))
                self.assertEqual(
                    [r.item_id for r in rows],
                    [self.t_held["id"], self.t_s2["id"], self.t_s1["id"], self.t_build["id"], self.t_queued["id"]],
                )
                row_texts = [str(r.query_one(Static).render()) for r in rows]
                self.assertIn("▸", row_texts[0])
                self.assertIn("[HELD]", row_texts[0])
                self.assertIn("[STAGE 2]", row_texts[1])
                self.assertIn("[STAGE 1]", row_texts[2])
                self.assertIn("[BUILD]", row_texts[3])
                self.assertIn("[QUEUE]", row_texts[4])

                # 4. Inline detail shows HELD + right-aligned hint; down arrow shows STAGE 2 PASS cleanly spaced
                d1 = str(app.query_one("#detail-line-1", Static).render())
                h1 = str(app.query_one("#detail-hint-1", Static).render())
                d2 = str(app.query_one("#detail-line-2", Static).render())
                self.assertIn(self.t_held["id"], d1)
                self.assertIn("[Enter] inspect · [a] approve", h1)
                self.assertIn("Waiting on Owner", d2)

                await pilot.press("down")
                await pilot.pause()
                self.assertIn(self.t_s2["id"], str(app.query_one("#detail-line-1", Static).render()))
                self.assertIn("Stage 1 PASS by verifier-grok", str(app.query_one("#detail-line-2", Static).render()))

                # 5. Tab switches focus to newest-first Posts pane & updates detail; Enter opens PostDetailModal
                await pilot.press("tab")
                await pilot.pause()
                self.assertIs(app.focused, app.query_one("#posts-list", ListView))
                posts = list(app.query(PostRowItem))
                self.assertEqual(posts[0].msg_data["id"], self.latest_msg["id"])
                self.assertIn(f"Post #{self.latest_msg['id']}", str(app.query_one("#detail-line-1", Static).render()))
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, PostDetailModal)
                await pilot.press("escape")
                await pilot.pause()

                # Tab back to Board, select HELD, Enter -> TaskDetailModal -> Owner Unhold -> 4-char challenge!
                await pilot.press("tab")
                await pilot.pause()
                self.assertIs(app.focused, app.query_one("#board-list", ListView))
                await pilot.press("up")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, TaskDetailModal)
                await pilot.click("#btn-owner-unhold")
                await pilot.pause()

                if isinstance(app.screen, OwnerChallengeModal):
                    code = app.screen.expected_code
                    app.screen.query_one("#challenge-input", Input).value = code
                    await pilot.click("#btn-confirm")
                    await pilot.pause()
                    updated_held = self.client.call("get_task", {"task_id": self.t_held["id"]})
                    self.assertEqual(updated_held["state"], "QUEUED")

                # 6. Shortcuts: i (IdeasModal -> Approve -> 4-char challenge -> auto-QUEUED task!), r, a, s, m, p
                await pilot.press("i")
                await pilot.pause()
                self.assertIsInstance(app.screen, IdeasModal)
                await pilot.click("#idea-approve-0")
                await pilot.pause()
                if isinstance(app.screen, OwnerChallengeModal):
                    code = app.screen.expected_code
                    app.screen.query_one("#challenge-input", Input).value = code
                    await pilot.click("#btn-confirm")
                    await pilot.pause()
                    all_props = self.client.call("list_proposals", {"project_id": "ui-demo"})
                    approved_prp = next(pr for pr in all_props if pr["id"] == self.proposal["id"])
                    self.assertEqual(approved_prp["status"], "OWNER_APPROVED")
                    self.assertIsNotNone(approved_prp["promoted_task_id"])
                    promoted_task = self.client.call("get_task", {"task_id": approved_prp["promoted_task_id"]})
                    self.assertEqual(promoted_task["state"], "QUEUED")
                    self.assertIn("ideas 0", str(app.query_one("#status-2-right", Static).render()))

                await pilot.press("r")
                await pilot.pause()
                self.assertIsInstance(app.screen, RulesModal)
                await pilot.press("escape")
                await pilot.pause()

                await pilot.press("a")
                await pilot.pause()
                self.assertIsInstance(app.screen, OwnerApprovalModal)
                self.assertTrue(len(app.screen.query("#tab-proposals")) == 1)
                await pilot.press("escape")
                await pilot.pause()

                await pilot.press("s")
                await pilot.pause()
                self.assertIn("LIVE=SHIP", str(app.query_one("#status-1-left", Static).render()))

                await pilot.press("m")
                await pilot.pause()
                self.assertIs(app.focused, app.query_one("#feed-input", Input))
                await pilot.press("escape")
                await pilot.pause()
                self.assertIs(app.focused, app.query_one("#board-list", ListView))

                await pilot.press("p")
                await pilot.pause()
                self.assertIsInstance(app.screen, ProjectPickerModal)
                await pilot.click("#pick-proj-ui-second")
                await pilot.pause()
                self.assertEqual(app.active_project_id, "ui-second")
                self.assertIn("Second Project", str(app.query_one("#status-1-left", Static).render()))

        asyncio.run(_scenario())

    def test_hyprland_toggle_script_and_snippet(self) -> None:
        from importlib.machinery import SourceFileLoader

        toggle = ROOT / "bin" / "nyx-board-ui-toggle"
        snippet = ROOT / "contrib" / "hyprland-nyx-board.conf"
        self.assertTrue(toggle.is_file())
        self.assertTrue(snippet.is_file())

        # Unit-test monitor resolution font-size auto-scaling directly
        loader = SourceFileLoader("nyx_board_ui_toggle_mod", str(toggle))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        toggle_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(toggle_mod)
        select_fs = toggle_mod._select_font_size_for_monitors
        self.assertEqual(select_fs([]), "11")
        self.assertEqual(select_fs([{"width": 1366, "height": 768, "scale": 1.0, "focused": True}]), "10")
        self.assertEqual(select_fs([{"width": 1440, "height": 900, "scale": 1.0, "focused": True}]), "10")
        self.assertEqual(select_fs([{"width": 2880, "height": 1800, "scale": 2.0, "focused": True}]), "10")
        self.assertEqual(select_fs([{"width": 1920, "height": 1080, "scale": 1.0, "focused": True}]), "11")
        self.assertEqual(select_fs([{"width": 2200, "height": 1400, "scale": 1.0, "focused": True}]), "11")
        self.assertEqual(select_fs([{"width": 2560, "height": 1440, "scale": 1.0, "focused": True}]), "12")
        self.assertEqual(select_fs([{"width": 3840, "height": 2160, "scale": 1.5, "focused": True}]), "12")
        self.assertEqual(
            select_fs(
                [
                    {"width": 1366, "height": 768, "scale": 1.0, "focused": False},
                    {"width": 2560, "height": 1440, "scale": 1.0, "focused": True},
                ]
            ),
            "12",
        )

        proc = subprocess.run(
            [str(toggle), "--print-cmd", "--project", "ui-demo"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dev.nyxus.board", proc.stdout)
        self.assertIn("nyx-board-ui", proc.stdout)
        self.assertIn("--project", proc.stdout)
        if "ghostty" in proc.stdout:
            self.assertRegex(proc.stdout, r"--font-size=(10|11|12)")
            env_ov = dict(os.environ)
            env_ov["NYX_BOARD_FONT_SIZE"] = "13"
            proc_ov = subprocess.run(
                [str(toggle), "--print-cmd", "--project", "ui-demo"],
                capture_output=True,
                text=True,
                timeout=10,
                env=env_ov,
            )
            self.assertEqual(proc_ov.returncode, 0, proc_ov.stderr)
            self.assertIn("--font-size=13", proc_ov.stdout)

        snip_text = snippet.read_text(encoding="utf-8")
        self.assertIn("SUPER SHIFT, B", snip_text)
        self.assertIn("$HOME/.local/bin/nyx-board-ui-toggle", snip_text)
        self.assertNotRegex(snip_text, r"/home/[A-Za-z0-9._-]+/")
        self.assertNotIn("windowrulev2", snip_text)
        self.assertIn(r"windowrule = float on, match:class ^(dev\.nyxus\.board)$", snip_text)
        self.assertIn(r"windowrule = size (monitor_w*0.88) (monitor_h*0.86), match:class ^(dev\.nyxus\.board)$", snip_text)
        self.assertIn(r"windowrule = center on, match:class ^(dev\.nyxus\.board)$", snip_text)
        self.assertIn(r"windowrule = workspace special:nyx-board, match:class ^(dev\.nyxus\.board)$", snip_text)

    def test_demo_seeder_populates_isolated_workspace(self) -> None:
        demo_bin = ROOT / "bin" / "nyx-board-demo"
        self.assertTrue(demo_bin.is_file())
        demo_dir = self.root / "isolated-demo"
        proc = subprocess.run(
            [str(demo_bin), "--demo-dir", str(demo_dir), "--seed-only"],
            capture_output=True,
            text=True,
            timeout=25,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((demo_dir / "ctrl" / "board.db").is_file())
        self.assertTrue((demo_dir / "state" / "MASTER-TODO.md").is_file())
        self.assertTrue((demo_dir / "state" / "SESSION-BRIEF.md").is_file())

        # Verify demo Head lease uses the 120m (7200s) TTL so coordinator stays green during preview
        from nyxus_board.engine import ControlPlaneEngine

        demo_engine = ControlPlaneEngine(demo_dir / "ctrl" / "board.db")
        try:
            lease = demo_engine.get_active_head("demo-board")
            self.assertIsNotNone(lease)
            assert lease is not None
            self.assertEqual(lease["ttl_seconds"], 7200)
            demo_props = demo_engine.list_proposals(project_id="demo-board", status="OPEN")
            self.assertEqual(len(demo_props), 1)
            self.assertEqual(demo_props[0]["status"], "HEAD_REVIEWED")
        finally:
            demo_engine.close()


if __name__ == "__main__":
    unittest.main()
