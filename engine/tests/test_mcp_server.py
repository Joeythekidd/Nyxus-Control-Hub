"""End-to-end subprocess tests for pure-stdlib `bin/nyx-board-mcp` stdio JSON-RPC 2.0 server."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = str(ROOT / "bin" / "nyx-board")
MCP_BIN = str(ROOT / "bin" / "nyx-board-mcp")


class MCPServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ctrl_home = Path(self.tmp.name) / "ctrl"
        self.repo_dir = Path(self.tmp.name) / "repo"
        self.repo_dir.mkdir()
        self.env = os.environ.copy()
        self.env["NYX_BOARD_HOME"] = str(self.ctrl_home)

        # Pre-create project via CLI (also starts daemon)
        res = subprocess.run(
            [
                CLI_BIN,
                "project",
                "create",
                "mcp-proj",
                "--name",
                "MCP Project",
                "--repo",
                str(self.repo_dir),
            ],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def tearDown(self) -> None:
        subprocess.run(
            [CLI_BIN, "daemon", "stop"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.tmp.cleanup()

    def _run_mcp_session(self, requests: list[dict], *, content_length: bool = False) -> list[dict]:
        proc = subprocess.Popen(
            [MCP_BIN],
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        chunks: list[bytes] = []
        for req in requests:
            raw = json.dumps(req, separators=(",", ":")).encode("utf-8")
            if content_length:
                chunks.append(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
            else:
                chunks.append(raw + b"\n")

        out_bytes, err_bytes = proc.communicate(b"".join(chunks), timeout=20)
        self.assertEqual(proc.returncode, 0, err_bytes.decode("utf-8", errors="replace"))
        self.assertEqual(err_bytes, b"", f"Unexpected stderr: {err_bytes!r}")

        responses: list[dict] = []
        if content_length:
            buf = out_bytes
            while buf:
                hdr_end = buf.find(b"\r\n\r\n")
                self.assertNotEqual(hdr_end, -1)
                hdr = buf[:hdr_end].decode("ascii")
                length = int(hdr.split(":", 1)[1].strip())
                body = buf[hdr_end + 4 : hdr_end + 4 + length]
                responses.append(json.loads(body.decode("utf-8")))
                buf = buf[hdr_end + 4 + length :]
        else:
            for line in out_bytes.decode("utf-8").splitlines():
                if line.strip():
                    responses.append(json.loads(line))
        return responses

    def test_mcp_full_3party_lifecycle_and_owner_exclusion(self) -> None:
        # 1. Handshake + tools/list + resources/read + forbidden owner attempts
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "nyxboard://rules"}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "board_claim_head",
                    "arguments": {
                        "project_id": "mcp-proj",
                        "agent_id": "mcp-head",
                        "model": "gemini-4-neon",
                        "force_owner": True,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "board_post",
                    "arguments": {
                        "project_id": "mcp-proj",
                        "author_role": "owner",
                        "author_id": "spoof",
                        "body": "Trying to spoof owner over MCP",
                    },
                },
            },
        ]
        resps = self._run_mcp_session(reqs)
        by_id = {r["id"]: r for r in resps}

        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "nyxus-board")

        tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
        self.assertTrue(
            {
                "board_boot",
                "board_claim_head",
                "board_list",
                "board_take_ticket",
                "board_submit_verdict",
                "board_post",
                "board_check_locks",
                "board_land",
                "board_propose",
                "board_list_proposals",
                "board_review_proposal",
            }.issubset(tool_names)
        )
        # Ensure ZERO owner-only tools are exposed
        for name in tool_names:
            self.assertNotIn("owner", name)
            self.assertNotIn("unlock", name)
            self.assertNotIn("disable_lock", name)
            self.assertNotIn("decide_proposal", name)

        # Resource read returns the 12 house rules
        rules_json = json.loads(by_id[3]["result"]["contents"][0]["text"])
        self.assertEqual(len(rules_json), 12)

        # force_owner and author_role='owner' are blocked with OWNER_TTY_REQUIRED
        self.assertTrue(by_id[4]["result"]["isError"])
        self.assertEqual(by_id[4]["result"]["structuredContent"]["code"], "OWNER_TTY_REQUIRED")
        self.assertTrue(by_id[5]["result"]["isError"])
        self.assertEqual(by_id[5]["result"]["structuredContent"]["code"], "OWNER_TTY_REQUIRED")

        # 2. Full 3-party lifecycle purely over MCP stdio!
        step1 = self._run_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "board_claim_head",
                        "arguments": {
                            "project_id": "mcp-proj",
                            "agent_id": "mcp-head",
                            "model": "gemini-4-neon",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "board_boot",
                        "arguments": {"project_id": "mcp-proj", "agent_id": "mcp-head"},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "board_create_task",
                        "arguments": {
                            "project_id": "mcp-proj",
                            "agent_id": "mcp-head",
                            "title": "Add MCP feature",
                            "description": "End-to-end test task",
                            "reality_evidence": "Checked repo; feature missing.",
                            "required_tier": "mid",
                        },
                    },
                },
            ]
        )
        s1_by_id = {r["id"]: r for r in step1}
        self.assertFalse(s1_by_id[10]["result"]["isError"])
        self.assertIn("expires_at_12h", s1_by_id[10]["result"]["structuredContent"])
        self.assertIn("server_time_12h", s1_by_id[11]["result"]["structuredContent"])
        task_id = s1_by_id[12]["result"]["structuredContent"]["id"]

        step2 = self._run_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {
                        "name": "board_issue_ticket",
                        "arguments": {
                            "task_id": task_id,
                            "role": "builder",
                            "worktree_path": str(self.repo_dir / "wt-mcp"),
                            "head_agent_id": "mcp-head",
                            "allowed_write_globs": ["src/**"],
                        },
                    },
                }
            ]
        )
        b_ticket_id = step2[0]["result"]["structuredContent"]["id"]

        step3 = self._run_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 30,
                    "method": "tools/call",
                    "params": {
                        "name": "board_take_ticket",
                        "arguments": {
                            "ticket_id": b_ticket_id,
                            "agent_id": "claude-builder",
                            "model": "claude-3-7-sonnet",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 31,
                    "method": "tools/call",
                    "params": {
                        "name": "board_submit_build",
                        "arguments": {
                            "ticket_id": b_ticket_id,
                            "agent_id": "claude-builder",
                            "commit_sha": "deadbeef01",
                            "touched_paths": ["src/mcp.py"],
                            "diff_summary": "Added src/mcp.py",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 32,
                    "method": "tools/call",
                    "params": {
                        "name": "board_issue_ticket",
                        "arguments": {
                            "task_id": task_id,
                            "role": "verifier",
                            "worktree_path": str(self.repo_dir / "wt-mcp"),
                            "head_agent_id": "mcp-head",
                            "assigned_agent_id": "grok-verifier",
                            "assigned_model": "grok-3",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 33,
                    "method": "tools/call",
                    "params": {
                        "name": "board_submit_verdict",
                        "arguments": {
                            "task_id": task_id,
                            "stage": 1,
                            "agent_id": "grok-verifier",
                            "model": "grok-3",
                            "verdict": "PASS",
                            "diff_commit_sha": "deadbeef01",
                            "summary": "Independent Stage 1 verified",
                            "checks": [{"command": "python3 -m unittest", "exit_code": 0, "output": "OK"}],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 34,
                    "method": "tools/call",
                    "params": {
                        "name": "board_submit_verdict",
                        "arguments": {
                            "task_id": task_id,
                            "stage": 2,
                            "agent_id": "mcp-head",
                            "model": "gemini-4-neon",
                            "verdict": "PASS",
                            "diff_commit_sha": "deadbeef01",
                            "summary": "Head Stage 2 verified",
                            "checks": [{"command": "python3 -m unittest", "exit_code": 0, "output": "OK"}],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 35,
                    "method": "tools/call",
                    "params": {
                        "name": "board_land",
                        "arguments": {
                            "task_id": task_id,
                            "head_agent_id": "mcp-head",
                            "landed_commit_sha": "deadbeef01",
                            "sync_live_sha": "deadbeef01",
                            "sync_local_sha": "deadbeef01",
                            "sync_github_sha": "deadbeef01",
                        },
                    },
                },
            ]
        )
        s3 = {r["id"]: r for r in step3}
        for rid in (30, 31, 32, 33, 34, 35):
            self.assertFalse(s3[rid]["result"]["isError"], f"Step {rid} failed: {s3[rid]}")
        self.assertEqual(s3[35]["result"]["structuredContent"]["state"], "LANDED")

        # 3. Agent Recommendations / Proposals over MCP (propose -> list -> Head review; zero Owner decide tool)
        prp_step = self._run_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 90,
                    "method": "tools/call",
                    "params": {
                        "name": "board_propose",
                        "arguments": {
                            "project_id": "mcp-proj",
                            "author_agent": "claude-builder",
                            "author_model": "claude-3-7-sonnet",
                            "title": "Add socket metrics counter",
                            "rationale": "Helpful for daemon latency visibility.",
                            "area": "observability",
                            "impact": "med",
                            "related_task_id": task_id,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {
                        "name": "board_list_proposals",
                        "arguments": {"project_id": "mcp-proj", "status": "OPEN"},
                    },
                },
            ]
        )
        p_by_id = {r["id"]: r for r in prp_step}
        self.assertFalse(p_by_id[90]["result"]["isError"])
        prp_id = p_by_id[90]["result"]["structuredContent"]["id"]
        self.assertEqual(prp_id, "PRP-0001")
        self.assertEqual(len(p_by_id[91]["result"]["structuredContent"]), 1)

        rev_step = self._run_mcp_session(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 92,
                    "method": "tools/call",
                    "params": {
                        "name": "board_review_proposal",
                        "arguments": {
                            "proposal_id": prp_id,
                            "head_agent_id": "mcp-head",
                            "head_note": "Clean telemetry idea for Owner approval.",
                            "recommendation": "bring_to_owner",
                        },
                    },
                }
            ]
        )
        self.assertFalse(rev_step[0]["result"]["isError"])
        self.assertEqual(rev_step[0]["result"]["structuredContent"]["status"], "HEAD_REVIEWED")

    def test_mcp_content_length_framing_compatibility(self) -> None:
        resps = self._run_mcp_session(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            ],
            content_length=True,
        )
        self.assertEqual(len(resps), 2)
        self.assertEqual(resps[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(resps[1]["result"], {})


if __name__ == "__main__":
    unittest.main()
