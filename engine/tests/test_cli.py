"""End-to-end subprocess tests for `bin/nyx-board` CLI, 12-hour AM/PM output, and real PTY Owner TTY checks."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import subprocess
import tempfile
import termios
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = str(ROOT / "bin" / "nyx-board")



def _take_controlling_tty() -> None:
    """In the child, after setsid: the pty on fd 0 becomes its controlling terminal,
    as a terminal window's is. The macOS Owner check asks `ps` for it (Linux reads
    /proc/<pid>/fd), so a test pty must be a real controlling terminal on both."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

class CLISubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ctrl_home = Path(self.tmp.name) / "ctrl"
        self.repo_dir = Path(self.tmp.name) / "repo"
        self.repo_dir.mkdir()
        self.env = os.environ.copy()
        self.env["NYX_BOARD_HOME"] = str(self.ctrl_home)

    def tearDown(self) -> None:
        # Cleanly stop auto-started user daemon if running
        subprocess.run(
            [CLI_BIN, "daemon", "stop"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.tmp.cleanup()

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [CLI_BIN, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def _run_cli_in_real_pty(
        self, *args: str, respond_wrong_code: bool = False
    ) -> tuple[int, str]:
        """Run nyx-board on a genuine PTY (its controlling terminal) and answer the server challenge."""
        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen(
                [CLI_BIN, *args],
                env=self.env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True,
                preexec_fn=_take_controlling_tty,
            )
            os.close(slave_fd)
            slave_fd = -1
            chunks: list[bytes] = []
            responded = False
            while True:
                rlist, _, _ = select.select([master_fd], [], [], 0.2)
                if rlist:
                    try:
                        data = os.read(master_fd, 4096)
                        if not data:
                            break
                        chunks.append(data)
                        if not responded:
                            so_far = b"".join(chunks).decode("utf-8", errors="replace")
                            m = re.search(r"Enter code \[([0-9A-F]{4})\]:", so_far)
                            if m:
                                actual = m.group(1)
                                wrong = "FFFF" if actual == "0000" else "0000"
                                reply = f"{wrong}\n" if respond_wrong_code else f"{actual}\n"
                                os.write(master_fd, reply.encode("ascii"))
                                responded = True
                    except OSError:
                        break
                elif proc.poll() is not None:
                    break
            code = proc.wait(timeout=10)
            return code, b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)

    def test_cli_autostart_12h_time_and_pty_owner_gate(self) -> None:
        # Project creation auto-starts the UNIX socket daemon cleanly
        r = self._run_cli(
            "--json",
            "project",
            "create",
            "cli-proj",
            "--name",
            "CLI Project",
            "--repo",
            str(self.repo_dir),
            "--machine",
            "build-box",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        proj = json.loads(r.stdout)
        self.assertEqual(proj["id"], "cli-proj")
        self.assertEqual(proj["default_head_ttl_seconds"], 1200)

        # Claim Head (human output must display 12-hour AM/PM time!)
        r2 = self._run_cli(
            "claim-head",
            "--project",
            "cli-proj",
            "--agent-id",
            "head-a",
            "--model",
            "gemini-4-neon",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertRegex(r2.stdout, r"\b\d{1,2}:\d{2}:\d{2} (AM|PM)\b")

        # Boot output shows 12 curated rules and 12-hour AM/PM time
        r_boot = self._run_cli("boot", "--project", "cli-proj", "--agent-id", "head-a")
        self.assertEqual(r_boot.returncode, 0, r_boot.stderr)
        self.assertIn("House Rules (12 active):", r_boot.stdout)
        self.assertRegex(r_boot.stdout, r"\b\d{1,2}:\d{2}:\d{2} (AM|PM)\b")

        # Non-TTY subprocess CANNOT run --force-owner or owner unlock!
        r_forbid = self._run_cli(
            "claim-head",
            "--project",
            "cli-proj",
            "--agent-id",
            "head-b",
            "--model",
            "claude-opus-4-6",
            "--force-owner",
        )
        self.assertNotEqual(r_forbid.returncode, 0)
        self.assertIn("OWNER_TTY_REQUIRED", r_forbid.stderr)

        r_forbid_unlock = self._run_cli(
            "owner",
            "unlock",
            "--project",
            "cli-proj",
            "--action",
            "approve_delete",
            "--target",
            "old.txt",
            "--reason",
            "Non-TTY attempt",
        )
        self.assertNotEqual(r_forbid_unlock.returncode, 0)
        self.assertIn("OWNER_TTY_REQUIRED", r_forbid_unlock.stderr)

        # Wrong challenge code inside PTY is rejected!
        bad_code, bad_out = self._run_cli_in_real_pty(
            "claim-head",
            "--project",
            "cli-proj",
            "--agent-id",
            "head-bad",
            "--model",
            "claude-opus-4-6",
            "--force-owner",
            respond_wrong_code=True,
        )
        self.assertNotEqual(bad_code, 0)
        self.assertIn("OWNER_TTY_REQUIRED", bad_out)

        # Genuine interactive PTY with matching challenge SUCCEEDS for BOTH --force-owner and owner unlock!
        pty_code, pty_out = self._run_cli_in_real_pty(
            "claim-head",
            "--project",
            "cli-proj",
            "--agent-id",
            "head-b",
            "--model",
            "claude-opus-4-6",
            "--force-owner",
        )
        self.assertEqual(pty_code, 0, pty_out)
        self.assertIn("head-b", pty_out)
        self.assertRegex(pty_out, r"\b\d{1,2}:\d{2}:\d{2} (AM|PM)\b")

        pty_code2, pty_out2 = self._run_cli_in_real_pty(
            "owner",
            "unlock",
            "--project",
            "cli-proj",
            "--action",
            "approve_delete",
            "--target",
            "old.txt",
            "--reason",
            "Owner verified archival copy exists",
        )
        self.assertEqual(pty_code2, 0, pty_out2)
        self.assertIn("unlk_", pty_out2)

    def test_cli_full_pipeline_commands(self) -> None:
        self.assertEqual(
            self._run_cli(
                "project", "create", "pipe", "--name", "Pipe", "--repo", str(self.repo_dir)
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_cli(
                "claim-head", "--project", "pipe", "--agent-id", "h1", "--model", "gemini-4-neon"
            ).returncode,
            0,
        )
        t_res = self._run_cli(
            "--json",
            "task",
            "create",
            "--project",
            "pipe",
            "--agent-id",
            "h1",
            "--title",
            "CLI pipeline test",
            "--evidence",
            "Verified missing via ls",
        )
        self.assertEqual(t_res.returncode, 0, t_res.stderr)
        task_id = json.loads(t_res.stdout)["id"]

        b_res = self._run_cli(
            "--json",
            "ticket",
            "issue",
            "--task",
            task_id,
            "--role",
            "builder",
            "--worktree",
            str(self.repo_dir / "wt"),
            "--head-id",
            "h1",
            "--write-glob",
            "src/**",
        )
        self.assertEqual(b_res.returncode, 0, b_res.stderr)
        b_id = json.loads(b_res.stdout)["id"]

        self.assertEqual(
            self._run_cli("ticket", "take", b_id, "--agent-id", "b1", "--model", "claude-3-7-sonnet").returncode,
            0,
        )
        self.assertEqual(
            self._run_cli(
                "ticket",
                "submit-build",
                b_id,
                "--agent-id",
                "b1",
                "--commit",
                "cafebabe01",
                "--path",
                "src/app.py",
                "--summary",
                "Implemented app",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_cli(
                "ticket",
                "issue",
                "--task",
                task_id,
                "--role",
                "verifier",
                "--worktree",
                str(self.repo_dir / "wt"),
                "--head-id",
                "h1",
                "--assign-agent",
                "v1",
                "--assign-model",
                "grok-3",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_cli(
                "verdict",
                "submit",
                "--task",
                task_id,
                "--stage",
                "1",
                "--agent-id",
                "v1",
                "--model",
                "grok-3",
                "--verdict",
                "PASS",
                "--commit",
                "cafebabe01",
                "--summary",
                "Stage 1 green",
                "--check",
                "python3 -m unittest::0::OK",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_cli(
                "verdict",
                "submit",
                "--task",
                task_id,
                "--stage",
                "2",
                "--agent-id",
                "h1",
                "--model",
                "gemini-4-neon",
                "--verdict",
                "PASS",
                "--commit",
                "cafebabe01",
                "--summary",
                "Stage 2 green",
                "--check",
                "python3 -m unittest::0::OK",
            ).returncode,
            0,
        )
        land_res = self._run_cli(
            "--json",
            "land",
            "--task",
            task_id,
            "--agent-id",
            "h1",
            "--commit",
            "cafebabe01",
            "--github-sha",
            "cafebabe01",
        )
        self.assertEqual(land_res.returncode, 0, land_res.stderr)
        self.assertEqual(json.loads(land_res.stdout)["state"], "LANDED")

        # Verify task show, feed, events, and daemon status human renderers all format cleanly in 12h AM/PM
        for cmd in (
            ("task", "show", task_id),
            ("feed", "--project", "pipe"),
            ("events", "--project", "pipe"),
            ("daemon", "status"),
        ):
            r = self._run_cli(*cmd)
            self.assertEqual(r.returncode, 0, f"{cmd} failed: {r.stderr}")
            self.assertRegex(r.stdout, r"\b\d{1,2}:\d{2}:\d{2} (AM|PM)\b", f"Missing 12h time in {cmd}: {r.stdout}")


if __name__ == "__main__":
    unittest.main()
