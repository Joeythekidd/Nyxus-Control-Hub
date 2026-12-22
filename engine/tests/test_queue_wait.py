"""Queue Deck end-to-end tests through the real pieces: `bin/nyx-board-wait`, the `nyx-board` CLI,
the UNIX socket daemon and (for Owner verbs) a genuine PTY.

Every timing test starts the waiter BEFORE the event it waits for, confirms the daemon holds it
blocked, then fires the event and measures how long the waiter takes to come back.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import stat
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from nyxus_board.client import ControlPlaneClient
from nyxus_board.config import resolve_config
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.errors import LanePausedError, OwnerTTYRequiredError
from nyxus_board.mcp_server import MCP_TOOLS, MCPServer

ROOT = Path(__file__).resolve().parent.parent
CLI_BIN = str(ROOT / "bin" / "nyx-board")
WAIT_BIN = str(ROOT / "bin" / "nyx-board-wait")

HEAD = "head-session"
HEAD_MODEL = "gemini-4-neon"
MID = "claude-3-7-sonnet"
VERIFIER_MODEL = "grok-3"
INSTANT = 2.0  # seconds: the contract's ceiling for "returns immediately"



def _take_controlling_tty() -> None:
    """In the child, after setsid: the pty on fd 0 becomes its controlling terminal,
    as a terminal window's is. The macOS Owner check asks `ps` for it (Linux reads
    /proc/<pid>/fd), so a test pty must be a real controlling terminal on both."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

class QueueWaitBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "ctrl"
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.cfg = resolve_config(home_dir=self.home, auto_start_daemon=False)
        self.daemon = ControlPlaneDaemon(self.cfg, janitor_interval_seconds=0)
        self.thread = threading.Thread(
            target=self.daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()
        self.client = ControlPlaneClient(self.cfg, client_kind="cli")

        self.env = os.environ.copy()
        for var in ("NYX_BOARD_CLI", "NYX_BOARD_DB", "NYX_BOARD_SOCKET", "NYX_BOARD_PID", "NYX_BOARD_PROJECT"):
            self.env.pop(var, None)
        self.env["NYX_BOARD_HOME"] = str(self.home)
        self.env["NYX_BOARD_NO_AUTOSTART"] = "1"  # only ever talk to this test's daemon
        self.procs: list[subprocess.Popen[str]] = []
        self._sha = 0

        self.client.call("create_project", {"project_id": "app", "name": "App", "repo_path": str(self.repo)})
        self.client.call("claim_head", {"project_id": "app", "agent_id": HEAD, "model": HEAD_MODEL})

    def tearDown(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
        self.daemon.shutdown()
        self.thread.join(timeout=3.0)
        self.daemon.server_close()
        self.tmp.cleanup()

    # -- board helpers (over the socket, like any client) --------------
    def _task(self, title: str, *, deps: list[str] | None = None, lane: str | None = None,
              specialist: str | None = None, priority: int = 2) -> dict:
        return self.client.call("create_task", {
            "project_id": "app", "title": title, "description": "", "reality_evidence": "Checked the repo.",
            "required_tier": "fast", "specialist_tag": specialist, "priority": priority, "agent_id": HEAD,
            "depends_on": deps or [], "lane": lane,
        })

    def _ticket(self, task_id: str, *, role: str = "builder", **extra: object) -> dict:
        params: dict = {"task_id": task_id, "role": role, "worktree_path": str(self.repo / f"wt-{task_id}"),
                        "head_agent_id": HEAD}
        if role == "builder":
            params["allowed_write_globs"] = ["src/**"]
        params.update(extra)
        return self.client.call("issue_ticket", params)

    def _next_sha(self) -> str:
        self._sha += 1
        return f"c0ffee{self._sha:06d}"

    def _build(self, task_id: str, *, builder: str = "builder-1", ticket_id: str | None = None) -> str:
        if ticket_id is None:
            ticket_id = self._ticket(task_id)["id"]
        self.client.call("take_ticket", {"ticket_id": ticket_id, "agent_id": builder, "model": MID})
        sha = self._next_sha()
        self.client.call("submit_build", {"ticket_id": ticket_id, "agent_id": builder, "commit_sha": sha,
                                          "touched_paths": ["src/x.py"], "diff_summary": "built"})
        return sha

    def _stage1_pass(self, task_id: str, sha: str, *, verifier: str = "verifier-9") -> None:
        self._ticket(task_id, role="verifier", assigned_agent_id=verifier, assigned_model=VERIFIER_MODEL)
        self.client.call("submit_verdict", {
            "task_id": task_id, "stage": 1, "agent_id": verifier, "model": VERIFIER_MODEL, "verdict": "PASS",
            "diff_commit_sha": sha, "summary": "ok",
            "checks": [{"command": "python3 -m unittest", "exit_code": 0, "output": "OK"}],
        })

    def _stage2_pass(self, task_id: str, sha: str) -> None:
        self.client.call("submit_verdict", {
            "task_id": task_id, "stage": 2, "agent_id": HEAD, "model": HEAD_MODEL, "verdict": "PASS",
            "diff_commit_sha": sha, "summary": "ok",
            "checks": [{"command": "python3 -m unittest", "exit_code": 0, "output": "OK"}],
        })

    def _state(self, task_id: str) -> str:
        return self.client.call("get_task", {"task_id": task_id})["state"]

    # -- process helpers ----------------------------------------------
    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([CLI_BIN, *args], env=self.env, capture_output=True, text=True, timeout=30)

    def _cli_json(self, *args: str) -> Any:
        r = self._cli("--json", *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def _wait_once(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, dict, float]:
        t0 = time.monotonic()
        r = subprocess.run([WAIT_BIN, "--project", "app", *args], env=env or self.env,
                           capture_output=True, text=True, timeout=60)
        return r.returncode, json.loads(r.stdout), time.monotonic() - t0

    def _start_waiter(self, *args: str) -> subprocess.Popen[str]:
        """Start nyx-board-wait and return once the daemon really holds it blocked."""
        already = len(self.daemon.engine.queue_waiters())
        proc = subprocess.Popen([WAIT_BIN, "--project", "app", "--timeout", "45", *args], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(proc)
        deadline = time.monotonic() + 15
        while len(self.daemon.engine.queue_waiters()) <= already:
            if proc.poll() is not None:
                out, err = proc.communicate()
                self.fail(f"waiter exited before blocking: rc={proc.returncode}\n{out}\n{err}")
            if time.monotonic() > deadline:
                self.fail("waiter never reached the daemon")
            time.sleep(0.01)
        time.sleep(0.25)  # let it settle into the wait; it must still be there
        self.assertIsNone(proc.poll(), "waiter returned before anything happened")
        return proc

    def _finish(self, proc: subprocess.Popen[str], t0: float) -> tuple[dict, float]:
        out, err = proc.communicate(timeout=20)
        elapsed = time.monotonic() - t0
        self.assertEqual(proc.returncode, 0, out + err)
        return json.loads(out), elapsed

    def _run_in_pty(self, *args: str, wrong_code: bool = False) -> tuple[int, str]:
        """Run nyx-board on a genuine PTY (its controlling terminal) and answer the daemon's Owner challenge."""
        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen([CLI_BIN, *args], env=self.env, stdin=slave_fd, stdout=slave_fd,
                                    stderr=slave_fd, close_fds=True, start_new_session=True,
                                    preexec_fn=_take_controlling_tty)
            os.close(slave_fd)
            slave_fd = -1
            chunks: list[bytes] = []
            responded = False
            while True:
                rlist, _, _ = select.select([master_fd], [], [], 0.2)
                if rlist:
                    try:
                        data = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                    if not responded:
                        m = re.search(r"Enter code \[([0-9A-F]{4})\]:", b"".join(chunks).decode("utf-8", "replace"))
                        if m:
                            actual = m.group(1)
                            wrong = "FFFF" if actual == "0000" else "0000"
                            os.write(master_fd, f"{wrong if wrong_code else actual}\n".encode("ascii"))
                            responded = True
                elif proc.poll() is not None:
                    break
            return proc.wait(timeout=10), b"".join(chunks).decode("utf-8", "replace")
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)


class ZeroStallHandoffTests(QueueWaitBase):
    def test_verifier_wakes_the_instant_a_builder_submits(self) -> None:
        task = self._task("feature")
        tk = self._ticket(task["id"])
        self.client.call("take_ticket", {"ticket_id": tk["id"], "agent_id": "builder-1", "model": MID})

        waiter = self._start_waiter("--lane", "verifier")  # waiting BEFORE the build exists
        t0 = time.monotonic()
        r = self._cli("--json", "ticket", "submit-build", tk["id"], "--agent-id", "builder-1",
                      "--commit", "abc123def456", "--summary", "built it", "--path", "src/x.py")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        res, elapsed = self._finish(waiter, t0)

        self.assertLess(elapsed, INSTANT, f"verifier woke after {elapsed:.3f}s")
        self.assertEqual(res["status"], "VERIFY_READY")
        self.assertEqual(res["lane"], "verifier")
        self.assertEqual(res["task"]["id"], task["id"])
        self.assertEqual(res["task"]["state"], "STAGE_1_VERIFY")
        self.assertEqual(res["commit_sha"], "abc123def456")
        self.assertEqual(res["builder_agent_id"], "builder-1")

    def test_verifier_with_a_prestaged_ticket_claims_it_the_instant_the_build_lands_in_stage_one(self) -> None:
        task = self._task("feature")
        b_tk = self._ticket(task["id"])
        v_tk = self._ticket(task["id"], role="verifier", prestage=True)  # issued before any build exists
        self.client.call("take_ticket", {"ticket_id": b_tk["id"], "agent_id": "builder-1", "model": MID})

        waiter = self._start_waiter("--lane", "verifier", "--claim", "--agent-id", "verifier-9",
                                    "--model", VERIFIER_MODEL)
        t0 = time.monotonic()
        self.client.call("submit_build", {"ticket_id": b_tk["id"], "agent_id": "builder-1",
                                          "commit_sha": "abc123", "touched_paths": ["src/x.py"],
                                          "diff_summary": "built"})
        res, elapsed = self._finish(waiter, t0)

        self.assertLess(elapsed, INSTANT, f"verifier woke after {elapsed:.3f}s")
        self.assertEqual(res["status"], "TICKET_READY")
        self.assertTrue(res["claimed"])
        self.assertEqual(res["recommended_ticket"]["id"], v_tk["id"])
        self.assertEqual(res["recommended_ticket"]["status"], "ACTIVE")
        self.assertEqual(res["recommended_ticket"]["assigned_agent_id"], "verifier-9")
        self.assertEqual(res["commit_sha"], "abc123")
        # The claim really happened on the board, and the claimed ticket carries the verdict through.
        out = self.client.call("submit_verdict", {
            "task_id": task["id"], "stage": 1, "agent_id": "verifier-9", "model": VERIFIER_MODEL,
            "verdict": "PASS", "diff_commit_sha": "abc123", "summary": "ok", "ticket_id": v_tk["id"],
            "checks": [{"command": "python3 -m unittest", "exit_code": 0, "output": "OK"}],
        })
        self.assertEqual(out["task"]["state"], "STAGE_2_HEAD")

    def test_head_wakes_the_instant_stage_one_passes(self) -> None:
        task = self._task("feature")
        sha = self._build(task["id"])
        v_tk = self._ticket(task["id"], role="verifier", assigned_agent_id="verifier-9",
                            assigned_model=VERIFIER_MODEL)

        waiter = self._start_waiter("--lane", "head")  # waiting BEFORE Stage 1 is decided
        t0 = time.monotonic()
        r = self._cli("--json", "verdict", "submit", "--task", task["id"], "--stage", "1",
                      "--agent-id", "verifier-9", "--model", VERIFIER_MODEL, "--verdict", "PASS",
                      "--commit", sha, "--summary", "verified", "--ticket", v_tk["id"],
                      "--check", "python3 -m unittest::0::OK")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        res, elapsed = self._finish(waiter, t0)

        self.assertLess(elapsed, INSTANT, f"head woke after {elapsed:.3f}s")
        self.assertEqual(res["status"], "HEAD_REVIEW_READY")
        self.assertEqual(res["lane"], "head")
        self.assertEqual(res["task"]["id"], task["id"])
        self.assertEqual(res["task"]["state"], "STAGE_2_HEAD")
        self.assertEqual(res["commit_sha"], sha)
        self.assertEqual(res["stage1_verification"]["verifier_agent_id"], "verifier-9")
        self.assertEqual(res["all_ready_tasks"], [task["id"]])

    def test_builder_goes_straight_to_its_next_job_after_its_own_submit(self) -> None:
        first = self._task("job one", priority=1)
        second = self._task("job two", priority=2)
        tk1 = self._ticket(first["id"])
        tk2 = self._ticket(second["id"])  # the lane's next job, pre-staged

        claim = ("--lane", "opus", "--claim", "--agent-id", "builder-1", "--model", MID)
        rc, got1, _ = self._wait_once(*claim)
        self.assertEqual((rc, got1["status"], got1["claimed"]), (0, "TICKET_READY", True))
        self.assertEqual(got1["recommended_ticket"]["id"], tk1["id"])

        t0 = time.monotonic()
        r = self._cli("--json", "ticket", "submit-build", tk1["id"], "--agent-id", "builder-1",
                      "--commit", "aaa111", "--summary", "job one built", "--path", "src/one.py")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rc, got2, _ = self._wait_once(*claim)  # right after its own submit: no Head in the loop
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, INSTANT, f"submit + next job took {elapsed:.3f}s")
        self.assertEqual((rc, got2["status"], got2["claimed"]), (0, "TICKET_READY", True))
        self.assertEqual(got2["recommended_ticket"]["id"], tk2["id"])
        self.assertEqual(got2["recommended_ticket"]["status"], "ACTIVE")
        self.assertEqual(got2["recommended_ticket"]["assigned_agent_id"], "builder-1")
        self.assertEqual(got2["task"]["id"], second["id"])
        self.assertEqual(self._state(first["id"]), "STAGE_1_VERIFY")
        self.assertEqual(self._state(second["id"]), "BUILDING")
        # Atomic: the ticket was taken exactly once and is no longer on offer.
        rc, got3, _ = self._wait_once("--lane", "opus", "--claim", "--agent-id", "builder-2", "--model", MID,
                                      "--timeout", "0.3")
        self.assertEqual((rc, got3["status"]), (0, "WAIT_AGAIN"))

    def test_two_waiters_racing_for_one_ticket_only_one_gets_it(self) -> None:
        gate = self._task("gate")
        task = self._task("only job", deps=[gate["id"]])
        tk = self._ticket(task["id"])
        w1 = self._start_waiter("--lane", "opus", "--claim", "--agent-id", "builder-1", "--model", MID)
        w2 = self._start_waiter("--lane", "opus", "--claim", "--agent-id", "builder-2", "--model", MID)
        # Head drops the dependency: the one pre-staged ticket becomes takeable for both at once.
        self.client.call("set_task_dependencies", {"task_id": task["id"], "depends_on": [], "agent_id": HEAD})
        deadline = time.monotonic() + 10
        while w1.poll() is None and w2.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.75)  # ample time for the loser to (wrongly) return too
        finished = [w for w in (w1, w2) if w.poll() is not None]
        self.assertEqual(len(finished), 1, "exactly one waiter may be served the single ticket")
        out, err = finished[0].communicate()
        res = json.loads(out)
        self.assertEqual((res["status"], res["claimed"]), ("TICKET_READY", True))
        self.assertEqual(res["recommended_ticket"]["id"], tk["id"])
        holders = self.client.call("list_tickets", {"task_id": task["id"]})
        self.assertEqual([(t["status"], t["assigned_agent_id"]) for t in holders],
                         [("ACTIVE", res["recommended_ticket"]["assigned_agent_id"])])
        taken = [e for e in self.client.call("list_events", {"project_id": "app", "limit": 200})
                 if e["event_type"] == "TICKET_TAKEN"]
        self.assertEqual(len(taken), 1)

    def test_no_ticket_is_claimed_for_a_waiter_that_was_killed(self) -> None:
        gate = self._task("gate")
        task = self._task("job", deps=[gate["id"]])
        tk = self._ticket(task["id"])
        waiter = self._start_waiter("--lane", "opus", "--claim", "--agent-id", "builder-1", "--model", MID)
        # Kill the helper and the CLI under it: nobody is left to hear an answer.
        subprocess.run(["pkill", "-KILL", "-P", str(waiter.pid)], check=False)
        waiter.kill()
        waiter.communicate()
        deadline = time.monotonic() + 5
        while self.daemon.engine.queue_waiters() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.daemon.engine.queue_waiters(), [], "the daemon kept waiting for a dead caller")

        self.client.call("set_task_dependencies", {"task_id": task["id"], "depends_on": [], "agent_id": HEAD})
        time.sleep(0.4)
        held = self.client.call("list_tickets", {"task_id": task["id"]})[0]
        self.assertEqual((held["status"], held["assigned_agent_id"]), ("ISSUED", None))
        # The ticket is still there for a live worker.
        rc, res, _ = self._wait_once("--lane", "opus", "--claim", "--agent-id", "builder-2", "--model", MID)
        self.assertEqual((rc, res["claimed"], res["recommended_ticket"]["id"]), (0, True, tk["id"]))

    def test_asking_again_returns_the_ticket_already_held_not_a_second_one(self) -> None:
        first = self._task("job one", priority=1)
        second = self._task("job two", priority=2)
        tk1 = self._ticket(first["id"])
        tk2 = self._ticket(second["id"])
        claim = ("--lane", "opus", "--claim", "--agent-id", "builder-1", "--model", MID)
        rc, got, _ = self._wait_once(*claim)
        self.assertEqual((got["recommended_ticket"]["id"], got.get("resumed")), (tk1["id"], None))
        # The answer was lost (or the worker simply asks again): same ticket, flagged, nothing new taken.
        rc, again, elapsed = self._wait_once(*claim)
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, INSTANT)
        self.assertEqual((again["status"], again["claimed"], again["resumed"]), ("TICKET_READY", True, True))
        self.assertEqual(again["recommended_ticket"]["id"], tk1["id"])
        self.assertIn("already holds", again["note"])
        self.assertEqual(self.client.call("list_tickets", {"task_id": second["id"]})[0]["status"], "ISSUED")
        # Another agent is not affected and takes the next job.
        rc, other, _ = self._wait_once("--lane", "opus", "--claim", "--agent-id", "builder-2", "--model", MID)
        self.assertEqual(other["recommended_ticket"]["id"], tk2["id"])
        self.assertNotIn("resumed", other)

    def test_prestaged_ticket_is_handed_out_the_instant_its_dependency_lands(self) -> None:
        base = self._task("foundation")
        theme = self._task("theme on top", deps=[base["id"]], specialist="fable")
        self.assertEqual(theme["state"], "STAGED")
        tk = self._ticket(theme["id"])

        # Not takeable while STAGED, by hand or through the wait helper.
        r = self._cli("--json", "ticket", "take", tk["id"], "--agent-id", "fable-1",
                      "--model", "claude-opus-4-6", "--specialist", "fable")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "TASK_STAGED")
        sha = self._build(base["id"])
        self._stage1_pass(base["id"], sha)
        self._stage2_pass(base["id"], sha)

        waiter = self._start_waiter("--lane", "fable", "--claim", "--agent-id", "fable-1",
                                    "--model", "claude-opus-4-6", "--specialist", "fable")
        t0 = time.monotonic()
        r = self._cli("--json", "land", "--task", base["id"], "--agent-id", HEAD, "--commit", sha)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([u["id"] for u in json.loads(r.stdout)["unlocked_tasks"]], [theme["id"]])
        res, elapsed = self._finish(waiter, t0)

        self.assertLess(elapsed, INSTANT, f"unlocked ticket arrived after {elapsed:.3f}s")
        self.assertEqual(res["status"], "TICKET_READY")
        self.assertTrue(res["claimed"])
        self.assertEqual(res["recommended_ticket"]["id"], tk["id"])
        self.assertEqual(res["task"]["lane"], "fable")
        self.assertEqual(self._state(theme["id"]), "BUILDING")

    def test_all_done_wait_again_and_error_answers(self) -> None:
        task = self._task("only one", lane="codex")
        rc, res, elapsed = self._wait_once("--lane", "codex", "--timeout", "0.5")
        self.assertEqual((rc, res["status"], res["remaining_lane_tasks"]), (0, "WAIT_AGAIN", 1))
        self.assertGreaterEqual(elapsed, 0.45)
        self.assertIsInstance(res["cursor"], int)

        sha = self._build(task["id"])
        self._stage1_pass(task["id"], sha)
        self._stage2_pass(task["id"], sha)
        self.client.call("land_task", {"task_id": task["id"], "head_agent_id": HEAD, "landed_commit_sha": sha})
        for lane in ("codex", "verifier", "head", "any"):
            rc, res, elapsed = self._wait_once("--lane", lane, "--timeout", "30")
            self.assertEqual((rc, res["status"], res["lane"]), (0, "ALL_DONE", lane))
            self.assertLess(elapsed, INSTANT)

        r = subprocess.run([WAIT_BIN, "--project", "no-such-project", "--lane", "opus", "--timeout", "5"],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        err = json.loads(r.stdout)
        self.assertEqual((err["status"], err["error"]["code"]), ("ERROR", "NOT_FOUND"))


class LanePauseOverTheWireTests(QueueWaitBase):
    def test_owner_only_queue_verbs_refuse_non_tty_callers(self) -> None:
        task = self._task("job", priority=3)
        self._ticket(task["id"])
        for args in (
            ("queue", "pause", "--project", "app", "--lane", "opus", "--owner", "--reason", "x"),
            ("queue", "pause", "--project", "app", "--lane", "opus"),  # --owner is not what grants it
            ("queue", "resume", "--project", "app", "--lane", "opus", "--owner"),
            ("queue", "priority", task["id"], "1", "--owner"),
            ("queue", "priority", task["id"], "1"),
        ):
            r = self._cli("--json", *args)  # a plain subprocess: no terminal on stdin/stdout
            self.assertEqual(r.returncode, 1, args)
            self.assertEqual(json.loads(r.stdout)["error"]["code"], "OWNER_TTY_REQUIRED", args)

        # Forging it straight over the socket fails too: the daemon strips owner_tty and
        # only trusts its own kernel-verified TTY challenge.
        for kwargs in (
            {},
            {"claim_owner_tty": True, "client_kind_override": "cli_owner_tty"},
            {"claim_owner_tty": True, "client_kind_override": "cli_owner_tty",
             "owner_challenge_id": "deadbeef", "owner_challenge_code": "ABCD"},
        ):
            with self.assertRaises(OwnerTTYRequiredError):
                self.client.call("set_lane_pause", {"project_id": "app", "lane": "opus", "paused": True,
                                                    "owner_tty": True}, **kwargs)
            with self.assertRaises(OwnerTTYRequiredError):
                self.client.call("set_task_priority", {"task_id": task["id"], "priority": 1,
                                                       "owner_tty": True}, **kwargs)
        mcp = ControlPlaneClient(self.cfg, client_kind="mcp")
        with self.assertRaises(OwnerTTYRequiredError):
            mcp.call("set_lane_pause", {"project_id": "app", "lane": "opus", "paused": True})

        deck = self._cli_json("queue", "show", "--project", "app")
        self.assertEqual([(ln["lane"], ln["paused"]) for ln in deck["lanes"]], [("opus", False)])
        self.assertEqual(deck["tasks"][0]["priority"], 3)
        # A real terminal with the wrong confirmation code is refused as well.
        code, out = self._run_in_pty("queue", "pause", "--project", "app", "--lane", "opus", "--owner",
                                     wrong_code=True)
        self.assertEqual(code, 1, out)
        self.assertIn("OWNER_TTY_REQUIRED", out)
        self.assertFalse(self._cli_json("queue", "show", "--project", "app")["lanes"][0]["paused"])

        # The active Head may bump priority with its agent id (no terminal needed); nobody else.
        r = self._cli("--json", "queue", "priority", task["id"], "1", "--agent-id", "some-builder")
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "HEAD_LEASE_ERROR")
        self.assertEqual(self._cli_json("queue", "priority", task["id"], "2", "--agent-id", HEAD)["priority"], 2)
        code, out = self._run_in_pty("queue", "priority", task["id"], "1", "--owner")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.client.call("get_task", {"task_id": task["id"]})["priority"], 1)

    def test_paused_lane_hands_out_nothing_and_resume_restores_it_at_once(self) -> None:
        task = self._task("job")
        tk = self._ticket(task["id"])
        code, out = self._run_in_pty("queue", "pause", "--project", "app", "--lane", "opus", "--owner",
                                     "--reason", "budget burn too high")
        self.assertEqual(code, 0, out)
        self.assertIn("PAUSED", out)

        deck = self._cli_json("queue", "show", "--project", "app")
        lane = deck["lanes"][0]
        self.assertEqual((lane["lane"], lane["paused"], lane["pause_reason"]), ("opus", True, "budget burn too high"))
        self.assertIsNotNone(lane["paused_at"])

        claim = ("--lane", "opus", "--claim", "--agent-id", "builder-1", "--model", MID)
        rc, res, elapsed = self._wait_once(*claim, "--timeout", "1.0")
        self.assertEqual((rc, res["status"]), (0, "LANE_PAUSED"))
        self.assertGreaterEqual(elapsed, 0.9)  # it kept waiting for a resume, it did not spin
        self.assertEqual(res["pause_reason"], "budget burn too high")
        self.assertEqual(res["held_back_tickets"], [tk["id"]])
        self.assertNotIn("recommended_ticket", res)
        r = self._cli("--json", "ticket", "take", tk["id"], "--agent-id", "builder-1", "--model", MID)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "LANE_PAUSED")
        with self.assertRaises(LanePausedError):
            self.client.call("take_ticket", {"ticket_id": tk["id"], "agent_id": "builder-1", "model": MID})
        self.assertEqual(self.client.call("list_tickets", {"task_id": task["id"]})[0]["status"], "ISSUED")
        self.assertEqual(self._state(task["id"]), "QUEUED")

        waiter = self._start_waiter(*claim)  # waits through the pause
        t0 = time.monotonic()
        code, out = self._run_in_pty("queue", "resume", "--project", "app", "--lane", "opus", "--owner")
        self.assertEqual(code, 0, out)
        res, elapsed = self._finish(waiter, t0)
        self.assertLess(elapsed, INSTANT, f"resume reached the waiter after {elapsed:.3f}s")
        self.assertEqual((res["status"], res["claimed"]), ("TICKET_READY", True))
        self.assertEqual(res["recommended_ticket"]["id"], tk["id"])
        self.assertEqual(self._state(task["id"]), "BUILDING")
        self.assertFalse(self._cli_json("queue", "show", "--project", "app")["lanes"][0]["paused"])


class QueueCliContractTests(QueueWaitBase):
    def test_task_and_queue_verbs_speak_the_ui_contract(self) -> None:
        a = self._cli_json("task", "create", "--project", "app", "--title", "A", "--evidence", "checked",
                           "--tier", "fast", "--agent-id", HEAD)
        b = self._cli_json("task", "create", "--project", "app", "--title", "B", "--evidence", "checked",
                           "--tier", "fast", "--agent-id", HEAD, "--depends-on", a["id"], "--lane", "fable")
        c = self._cli_json("task", "create", "--project", "app", "--title", "C", "--evidence", "checked",
                           "--tier", "fast", "--agent-id", HEAD, "--depends-on", a["id"],
                           "--depends-on", b["id"])
        self.assertEqual((a["state"], a["depends_on"], a["lane"]), ("QUEUED", [], "opus"))
        self.assertEqual((b["state"], b["depends_on"], b["lane"]), ("STAGED", [a["id"]], "fable"))
        self.assertEqual((c["state"], c["depends_on"], c["lane"]), ("STAGED", [a["id"], b["id"]], "opus"))

        r = self._cli("--json", "task", "create", "--project", "app", "--title", "bad", "--evidence", "x",
                      "--agent-id", HEAD, "--depends-on", "T-4242")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "DEPENDENCY_ERROR")
        r = self._cli("--json", "task", "depends", a["id"], "--depends-on", c["id"], "--agent-id", HEAD)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "DEPENDENCY_CYCLE")

        rows = self._cli_json("task", "list", "--project", "app")
        self.assertEqual({t["id"]: (t["state"], t["depends_on"], t["lane"]) for t in rows},
                         {a["id"]: ("QUEUED", [], "opus"), b["id"]: ("STAGED", [a["id"]], "fable"),
                          c["id"]: ("STAGED", [a["id"], b["id"]], "opus")})
        staged = self._cli_json("task", "list", "--project", "app", "--state", "STAGED")
        self.assertEqual(len(staged), 2)
        shown = self._cli_json("task", "show", b["id"])
        self.assertEqual((shown["state"], shown["depends_on"], shown["lane"], shown["waiting_on"]),
                         ("STAGED", [a["id"]], "fable", [a["id"]]))

        tk = self._cli_json("ticket", "issue", "--task", b["id"], "--role", "builder",
                            "--worktree", str(self.repo / "wt-b"), "--head-id", HEAD, "--write-glob", "src/**")
        self.assertEqual(tk["status"], "ISSUED")

        deck = self._cli_json("queue", "show", "--project", "app")
        self.assertEqual(list(deck)[:3], ["project_id", "lanes", "tasks"])
        self.assertEqual(deck["project_id"], "app")
        self.assertEqual(
            [{k: ln[k] for k in ("lane", "paused", "pause_reason", "paused_at", "staged", "ready", "building")}
             for ln in deck["lanes"]],
            [{"lane": "fable", "paused": False, "pause_reason": None, "paused_at": None,
              "staged": 1, "ready": 0, "building": 0},
             {"lane": "opus", "paused": False, "pause_reason": None, "paused_at": None,
              "staged": 1, "ready": 1, "building": 0}],
        )
        by_id = {t["id"]: t for t in deck["tasks"]}
        self.assertEqual(
            {k: by_id[b["id"]][k] for k in ("id", "state", "lane", "priority", "depends_on", "waiting_on",
                                           "ticket", "worktree")},
            {"id": b["id"], "state": "STAGED", "lane": "fable", "priority": 2, "depends_on": [a["id"]],
             "waiting_on": [a["id"]], "ticket": tk["id"], "worktree": str(self.repo / "wt-b")},
        )
        self.assertEqual((by_id[a["id"]]["ticket"], by_id[a["id"]]["worktree"]), (None, None))
        self.assertEqual(by_id[c["id"]]["waiting_on"], [a["id"], b["id"]])

        boot = self._cli_json("boot", "--project", "app")
        self.assertEqual(boot["pipeline_counts"]["STAGED"], 2)
        self.assertEqual(boot["pipeline_counts"]["QUEUED"], 1)
        human = self._cli("boot", "--project", "app").stdout
        self.assertIn("STAGED=2", human)
        human_deck = self._cli("queue", "show", "--project", "app")
        self.assertEqual(human_deck.returncode, 0, human_deck.stderr)
        self.assertIn(f"waiting on {a['id']}", human_deck.stdout)
        self.assertIn("lane fable", human_deck.stdout)

        # Head edits: drop B's dependency (unlocks it), move C to another lane.
        dropped = self._cli_json("task", "depends", b["id"], "--clear", "--agent-id", HEAD)
        self.assertEqual((dropped["state"], dropped["depends_on"]), ("QUEUED", []))
        moved = self._cli_json("queue", "lane", c["id"], "codex", "--agent-id", HEAD)
        self.assertEqual(moved["lane"], "codex")
        peek = self._cli_json("queue", "next", "--project", "app", "--lane", "fable")
        self.assertEqual((peek["status"], peek["claimed"], peek["recommended_ticket"]["id"]),
                         ("TICKET_READY", False, tk["id"]))
        ping = self.client.call("ping")
        self.assertEqual(ping["queue_waiters"], [])

    def test_mcp_tools_carry_dependencies_lanes_and_the_queue(self) -> None:
        names = {t["name"] for t in MCP_TOOLS}
        self.assertIn("board_queue", names)
        create_schema = next(t for t in MCP_TOOLS if t["name"] == "board_create_task")["inputSchema"]["properties"]
        self.assertIn("depends_on", create_schema)
        self.assertIn("lane", create_schema)
        server = MCPServer(ControlPlaneClient(self.cfg, client_kind="mcp"))
        a = server._call_tool("board_create_task", {"project_id": "app", "agent_id": HEAD, "title": "A",
                                                    "reality_evidence": "checked"})
        b = server._call_tool("board_create_task", {"project_id": "app", "agent_id": HEAD, "title": "B",
                                                    "reality_evidence": "checked", "depends_on": [a["id"]],
                                                    "lane": "codex"})
        self.assertEqual((a["state"], b["state"], b["lane"]), ("QUEUED", "STAGED", "codex"))
        v_tk = server._call_tool("board_issue_ticket", {"task_id": a["id"], "role": "verifier",
                                                        "worktree_path": str(self.repo / "wt"),
                                                        "head_agent_id": HEAD, "prestage": True})
        self.assertEqual(v_tk["status"], "ISSUED")
        deck = server._call_tool("board_queue", {"project_id": "app"})
        self.assertEqual({t["id"]: t["state"] for t in deck["tasks"]}, {a["id"]: "QUEUED", b["id"]: "STAGED"})
        self.assertEqual([ln["lane"] for ln in deck["lanes"]], ["codex", "opus"])


class WaitScriptPlumbingTests(QueueWaitBase):
    def test_script_has_no_hardcoded_board_path_and_uses_its_sibling_cli(self) -> None:
        source = Path(WAIT_BIN).read_text(encoding="utf-8")
        self.assertNotIn("/home/", source)
        self.assertNotIn(".local/bin", source)
        self.assertIn("NYX_BOARD_CLI", source)
        self.assertTrue(os.stat(WAIT_BIN).st_mode & stat.S_IXUSR)

        # Through a symlink in another folder it still finds the nyx-board beside the real file.
        link_dir = Path(self.tmp.name) / "elsewhere"
        link_dir.mkdir()
        link = link_dir / "nyx-board-wait"
        link.symlink_to(WAIT_BIN)
        task = self._task("job")
        tk = self._ticket(task["id"])
        r = subprocess.run([str(link), "--project", "app", "--lane", "opus", "--timeout", "5"],
                           env=self.env, capture_output=True, text=True, timeout=30, cwd=str(link_dir))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["recommended_ticket"]["id"], tk["id"])

        # NYX_BOARD_HOME decides which board is asked: another home knows nothing of this project.
        other_home = Path(self.tmp.name) / "other-ctrl"
        other_cfg = resolve_config(home_dir=other_home, auto_start_daemon=False)
        other = ControlPlaneDaemon(other_cfg, janitor_interval_seconds=0)
        th = threading.Thread(target=other.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            env = {**self.env, "NYX_BOARD_HOME": str(other_home)}
            rc, res, _ = self._wait_once("--lane", "opus", "--timeout", "5", env=env)
            self.assertEqual((rc, res["status"], res["error"]["code"]), (1, "ERROR", "NOT_FOUND"))
        finally:
            other.shutdown()
            th.join(timeout=3.0)
            other.server_close()

    def test_nyx_board_cli_override_and_fallback_to_polling_on_an_older_board(self) -> None:
        log = Path(self.tmp.name) / "stub.log"
        stub = Path(self.tmp.name) / "old-nyx-board"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "args = sys.argv[1:]\n"
            "if 'queue' in args:\n"
            "    sys.stderr.write(\"nyx-board: error: argument command: invalid choice: 'queue'\\n\")\n"
            "    sys.exit(2)\n"
            "if args[1:3] == ['ticket', 'list']:\n"
            "    print(json.dumps([\n"
            "        {'id': 'TK-0007', 'role': 'builder', 'status': 'ISSUED', 'specialist_tag': 'fable', 'cycle_number': 1},\n"
            "        {'id': 'TK-0008', 'role': 'builder', 'status': 'ISSUED', 'specialist_tag': None, 'cycle_number': 1},\n"
            "    ]))\n"
            "elif args[1:2] == ['feed']:\n"
            "    print('[]')\n"
            "else:\n"
            "    print('[]')\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        env = {**self.env, "NYX_BOARD_CLI": str(stub)}
        rc, res, _ = self._wait_once("--lane", "opus", "--timeout", "5", env=env)
        self.assertEqual(rc, 0)
        self.assertEqual((res["status"], res["recommended_ticket"]["id"]), ("TICKET_READY", "TK-0008"))
        self.assertTrue(res["legacy_polling"])
        calls = log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(calls[0].startswith("--json queue wait --project app --lane opus"), calls[0])
        self.assertIn("--json ticket list --project app --status ISSUED", calls)

        rc, res, _ = self._wait_once("--lane", "fable", "--timeout", "5", env=env)
        self.assertEqual(res["recommended_ticket"]["id"], "TK-0007")
        # What an older board cannot do is refused plainly, never faked.
        rc, res, _ = self._wait_once("--lane", "opus", "--claim", "--agent-id", "a", "--model", MID, env=env)
        self.assertEqual((rc, res["status"], res["error"]["code"]), (1, "ERROR", "QUEUE_DECK_UNAVAILABLE"))


if __name__ == "__main__":
    unittest.main()
