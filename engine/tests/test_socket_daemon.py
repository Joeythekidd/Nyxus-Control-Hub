"""Tests for the UNIX domain socket daemon, client transport, SO_PEERCRED, and concurrency."""

from __future__ import annotations

import concurrent.futures
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from nyxus_board.client import ControlPlaneClient
from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.errors import OwnerTTYRequiredError


class SocketDaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = resolve_config(
            home_dir=Path(self.tmp.name) / "ctrl",
            auto_start_daemon=False,
        )
        self.daemon = ControlPlaneDaemon(self.cfg, janitor_interval_seconds=0)
        self.thread = threading.Thread(
            target=self.daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.daemon.shutdown()
        self.thread.join(timeout=3.0)
        self.daemon.server_close()
        self.tmp.cleanup()

    def test_socket_permissions_and_peercred_ping(self) -> None:
        mode = stat.S_IMODE(os.stat(self.cfg.socket_path).st_mode)
        self.assertEqual(mode, 0o600)

        client = ControlPlaneClient(self.cfg, client_kind="cli")
        pong = client.call("ping")
        self.assertTrue(pong["pong"])
        self.assertIsNotNone(pong["peer"])
        self.assertEqual(pong["peer"]["pid"], os.getpid())
        self.assertEqual(pong["peer"]["uid"], os.getuid())

    def test_forged_owner_tty_rejected_over_socket(self) -> None:
        client = ControlPlaneClient(self.cfg, client_kind="cli")
        client.call(
            "create_project",
            {"project_id": "sec", "name": "Sec", "repo_path": str(Path(self.tmp.name) / "r")},
        )
        client.call(
            "claim_head",
            {"project_id": "sec", "agent_id": "head-1", "model": "gemini-4-neon"},
        )

        # Attempt 1: inject owner_tty=True in params (must be stripped by daemon!)
        with self.assertRaises(OwnerTTYRequiredError):
            client.call(
                "claim_head",
                {
                    "project_id": "sec",
                    "agent_id": "rogue-head",
                    "model": "claude-opus-4-6",
                    "force_owner": True,
                    "owner_tty": True,
                },
            )

        # Attempt 2: forge client_kind='cli_owner_tty' + claim_owner_tty=True without completing server challenge!
        with self.assertRaises(OwnerTTYRequiredError):
            client.call(
                "mint_unlock_token",
                {
                    "project_id": "sec",
                    "action_type": "approve_delete",
                    "target_patterns": ["**"],
                    "reason": "Forged attempt",
                },
                claim_owner_tty=True,
                client_kind_override="cli_owner_tty",
            )

        # Attempt 2b: fake challenge ID/code also rejected!
        with self.assertRaises(OwnerTTYRequiredError):
            client.call(
                "mint_unlock_token",
                {
                    "project_id": "sec",
                    "action_type": "approve_delete",
                    "target_patterns": ["**"],
                    "reason": "Forged challenge",
                },
                claim_owner_tty=True,
                client_kind_override="cli_owner_tty",
                owner_challenge_id="deadbeef",
                owner_challenge_code="FFFF",
            )

        # Attempt 3: MCP client can NEVER claim owner_tty
        mcp_client = ControlPlaneClient(self.cfg, client_kind="mcp")
        with self.assertRaises(OwnerTTYRequiredError):
            mcp_client.call(
                "mint_unlock_token",
                {
                    "project_id": "sec",
                    "action_type": "approve_delete",
                    "target_patterns": ["**"],
                    "reason": "MCP forge",
                },
                claim_owner_tty=True,
            )

        # Attempt 4: Genuine non-TTY child process cannot even obtain a server owner challenge!
        probe_code = (
            "from nyxus_board.client import ControlPlaneClient; "
            "from nyxus_board.config import resolve_config; "
            "from nyxus_board.errors import OwnerTTYRequiredError; "
            f"cfg = resolve_config(home_dir={str(self.cfg.home_dir)!r}, auto_start_daemon=False); "
            "c = ControlPlaneClient(cfg, client_kind='cli'); "
            "c.call('request_owner_challenge', {'action': 'forged'}, claim_owner_tty=True, client_kind_override='cli_owner_tty')"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("OwnerTTYRequiredError", proc.stderr)

    def test_concurrent_socket_clients(self) -> None:
        client = ControlPlaneClient(self.cfg, client_kind="cli")
        client.call(
            "create_project",
            {"project_id": "conc", "name": "Conc", "repo_path": str(Path(self.tmp.name) / "rc")},
        )
        client.call(
            "claim_head",
            {"project_id": "conc", "agent_id": "head-1", "model": "claude-sonnet-4"},
        )

        def post_one(i: int) -> dict:
            c = ControlPlaneClient(self.cfg, client_kind="cli")
            return c.call(
                "post_message",
                {
                    "project_id": "conc",
                    "author_role": "builder",
                    "author_id": f"worker-{i}",
                    "body": f"Concurrent message #{i}",
                },
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(post_one, range(24)))
        self.assertEqual(len(results), 24)
        msgs = client.call("list_messages", {"project_id": "conc", "limit": 50})
        self.assertGreaterEqual(len(msgs), 24)


if __name__ == "__main__":
    unittest.main()
