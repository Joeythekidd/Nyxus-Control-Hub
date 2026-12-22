"""merge-guard --no-ff: "Land T-XXXX" merge commits as a first-class landing mode (PRP-0131).

The default stays --ff-only. With --no-ff the guard runs every check it always
runs (Head lease, Rule 12 ancestry, Stage 1 + Stage 2 on the exact commit,
locks, Rule 5 deletions, project gates) and then records one merge commit on
the ship branch whose tree is exactly the verified tree. The remote's
pre-receive hook accepts that commit because it adds nothing of its own, and
refuses every merge that does.

The sandbox (bare origin with hooks, ship repo with hooks, separate live
checkout, real daemon on a temp socket) is the one test_hooks_and_aw_merge.py
builds; its setUp/tearDown are reused, its tests are not run twice.
"""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

import test_hooks_and_aw_merge as base
from nyxus_board.hooks import land_merge_source

_git = base._git
AW_MERGE_BIN = base.AW_MERGE_BIN
CLI_BIN = base.CLI_BIN


class MergeGuardNoFfTests(unittest.TestCase):
    setUp = base.HooksAndAwMergeSandboxTests.setUp
    tearDown = base.HooksAndAwMergeSandboxTests.tearDown

    # ── helpers ──────────────────────────────────────────────────────
    def env(self) -> dict[str, str]:
        e = os.environ.copy()
        e["NYX_BOARD_HOME"] = str(self.ctrl_home)
        e["NYX_BOARD_NO_AUTOSTART"] = "1"
        for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            e.pop(k, None)
        return e

    def verified(self, branch: str, rel: str, text: str, title: str, *, base_ref: str = "main",
                 verify: bool = True) -> tuple[dict, str]:
        """A task whose builder commit on `branch` passed Stage 1 and Stage 2 (unless verify=False)."""
        task = self.client.call(
            "create_task",
            {"project_id": "sandbox", "title": title, "description": f"Add {rel}",
             "reality_evidence": "Verified missing.", "required_tier": "mid", "agent_id": "head-main"},
        )
        wt = self.root / f"wt-{branch.replace('/', '-')}"
        _git(self.ship, "worktree", "add", "-b", branch, str(wt), base_ref)
        tk = self.client.call(
            "issue_ticket",
            {"task_id": task["id"], "role": "builder", "worktree_path": str(wt), "head_agent_id": "head-main",
             "allowed_write_globs": ["src/**"], "assigned_agent_id": "builder-nf",
             "assigned_model": "claude-3-7-sonnet"},
        )
        (wt / rel).write_text(text, encoding="utf-8")
        _git(wt, "add", rel)
        _git(wt, "commit", "-m", f"Builder commit: {title}")
        sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
        self.client.call(
            "submit_build",
            {"ticket_id": tk["id"], "agent_id": "builder-nf", "commit_sha": sha, "touched_paths": [rel],
             "diff_summary": title},
        )
        if verify:
            self.client.call(
                "issue_ticket",
                {"task_id": task["id"], "role": "verifier", "worktree_path": str(wt), "head_agent_id": "head-main",
                 "assigned_agent_id": "verifier-nf", "assigned_model": "grok-3"},
            )
            checks = [{"command": f"python3 {self.gate_script}", "exit_code": 0, "output": "OK"}]
            self.client.call(
                "submit_verdict",
                {"task_id": task["id"], "stage": 1, "agent_id": "verifier-nf", "model": "grok-3", "verdict": "PASS",
                 "diff_commit_sha": sha, "summary": "S1 OK", "checks": checks},
            )
            self.client.call(
                "submit_verdict",
                {"task_id": task["id"], "stage": 2, "agent_id": "head-main", "model": "gemini-4-neon",
                 "verdict": "PASS", "diff_commit_sha": sha, "summary": "S2 OK", "checks": checks},
            )
        return task, sha

    def guard(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(AW_MERGE_BIN), "--json", "--project", "sandbox", "--agent-id", "head-main", *args],
            env=self.env(), capture_output=True, text=True, timeout=30,
        )

    def rev(self, repo: Path, ref: str) -> str:
        return _git(repo, "rev-parse", ref).stdout.strip()

    def parents(self, repo: Path, sha: str) -> list[str]:
        return _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()[1:]

    def task_state(self, task_id: str) -> str:
        return self.client.call("get_task", {"task_id": task_id})["state"]

    # ── --no-ff lands a pure merge commit ────────────────────────────
    def test_no_ff_records_a_land_merge_commit_checked_out_ship_live_and_push(self) -> None:
        task, sha = self.verified("task/nf1", "src/nf1.py", "NF = 1\n", "Add the nf1 module")
        main_before = self.rev(self.ship, "refs/heads/main")
        self.assertEqual(_git(self.ship, "branch", "--show-current").stdout.strip(), "main")

        r = self.guard("--source", "task/nf1", "--no-ff", "--push")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        merge = out["merge_commit_sha"]
        self.assertEqual(out["merge_mode"], "no-ff")
        self.assertEqual(out["ship_update_strategy"], "no-ff-commit+ff-merge")
        self.assertEqual(out["landed_commit_sha"], sha, "the verified commit is what is recorded as landed")
        self.assertNotEqual(merge, sha)

        # The ship branch now ends in one merge commit: (old tip, verified commit), verified tree, house message.
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), merge)
        self.assertEqual(self.parents(self.ship, merge), [main_before, sha])
        self.assertEqual(self.rev(self.ship, f"{merge}^{{tree}}"), self.rev(self.ship, f"{sha}^{{tree}}"))
        msg = _git(self.ship, "log", "-1", "--format=%s", merge).stdout.strip()
        self.assertEqual(msg, f"Land {task['id']}: Add the nf1 module")
        self.assertEqual(land_merge_source(self.ship, merge), sha)

        # The checked-out ship worktree followed, clean; live and origin carry the same merge commit.
        self.assertEqual((self.ship / "src" / "nf1.py").read_text(encoding="utf-8"), "NF = 1\n")
        self.assertEqual(_git(self.ship, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(self.rev(self.live, "HEAD"), merge)
        self.assertEqual(self.rev(self.bare, "refs/heads/main"), merge, "origin's pre-receive accepted the land merge")
        self.assertEqual((out["sync_local_sha"], out["sync_live_sha"], out["sync_github_sha"]), (merge, merge, merge))
        self.assertEqual(self.task_state(task["id"]), "LANDED")

    def test_no_ff_with_ship_not_checked_out_uses_compare_and_swap_and_custom_message(self) -> None:
        task, sha = self.verified("task/nf2", "src/nf2.py", "NF = 2\n", "Second module")
        main_before = self.rev(self.ship, "refs/heads/main")
        _git(self.ship, "checkout", "-b", "unrelated-wip")
        (self.ship / "docs" / "wip.md").write_text("dirty\n", encoding="utf-8")

        r = self.guard("--source", sha, "--no-ff", "-m", "Land T-custom: hand-written title", "--no-sync-live")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["ship_update_strategy"], "no-ff-commit+update-ref")
        merge = self.rev(self.ship, "refs/heads/main")
        self.assertEqual(merge, out["merge_commit_sha"])
        self.assertEqual(self.parents(self.ship, merge), [main_before, sha])
        self.assertEqual(_git(self.ship, "log", "-1", "--format=%B", merge).stdout.strip(),
                         "Land T-custom: hand-written title")
        self.assertEqual((self.ship / "docs" / "wip.md").read_text(encoding="utf-8"), "dirty\n")
        self.assertEqual(self.task_state(task["id"]), "LANDED")

    def test_no_ff_push_failure_rolls_back_the_merge(self) -> None:
        task, sha = self.verified("task/nf3", "src/nf3.py", "NF = 3\n", "Rollback check")
        main_before = self.rev(self.ship, "refs/heads/main")
        live_before = self.rev(self.live, "HEAD")
        _git(self.ship, "remote", "set-url", "origin", str(self.root / "missing-remote.git"))
        r = self.guard("--source", "task/nf3", "--no-ff", "--push")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("rolled back", r.stdout)
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), main_before)
        self.assertEqual(self.rev(self.live, "HEAD"), live_before)
        self.assertEqual(_git(self.ship, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(self.task_state(task["id"]), "STAGE_2_HEAD")

    def test_no_ff_dry_run_moves_nothing_and_previews_the_message(self) -> None:
        task, _ = self.verified("task/nf4", "src/nf4.py", "NF = 4\n", "Dry run preview")
        main_before = self.rev(self.ship, "refs/heads/main")
        count_before = _git(self.ship, "rev-list", "--all", "--count").stdout.strip()
        r = self.guard("--source", "task/nf4", "--no-ff", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["dry_run"], out["merge_mode"]), (True, "no-ff"))
        self.assertEqual(out["merge_message"], f"Land {task['id']}: Dry run preview")
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), main_before)
        self.assertEqual(_git(self.ship, "rev-list", "--all", "--count").stdout.strip(), count_before)
        human = subprocess.run(
            [str(AW_MERGE_BIN), "--project", "sandbox", "--agent-id", "head-main", "--source", "task/nf4",
             "--no-ff", "--dry-run"], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("mode=no-ff", human.stdout)
        self.assertIn(f"merge message: Land {task['id']}: Dry run preview", human.stdout)

    # ── --ff-only stays the default, and both modes keep every guard ─
    def test_ff_only_is_the_default_and_explicit_flag_matches(self) -> None:
        t1, sha1 = self.verified("task/ff1", "src/ff1.py", "FF = 1\n", "Fast-forward default")
        r = self.guard("--source", "task/ff1", "--no-sync-live")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["merge_mode"], out["merge_commit_sha"]), ("ff-only", None))
        self.assertEqual(out["ship_update_strategy"], "ff-merge")
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), sha1, "no merge commit by default")

        t2, sha2 = self.verified("task/ff2", "src/ff2.py", "FF = 2\n", "Fast-forward explicit")
        r = self.guard("--source", "task/ff2", "--ff-only", "--no-sync-live")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), sha2)
        self.assertEqual(len(self.parents(self.ship, sha2)), 1)
        for t in (t1, t2):
            self.assertEqual(self.task_state(t["id"]), "LANDED")

        both = self.guard("--source", "task/ff2", "--ff-only", "--no-ff")
        self.assertEqual(both.returncode, 2)
        self.assertIn("not allowed with argument", both.stderr)

    def test_no_ff_keeps_rule_12_verification_and_noop_guards(self) -> None:
        # A branch made before main moved on is stale: --no-ff must not paper over it with a merge.
        stale_task, stale_sha = self.verified("task/stale", "src/stale.py", "S = 1\n", "Stale branch")
        _, fresh_sha = self.verified("task/fresh", "src/fresh.py", "F = 1\n", "Fresh branch")
        r = self.guard("--source", "task/fresh", "--no-ff", "--no-sync-live")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        main_now = self.rev(self.ship, "refs/heads/main")
        r = self.guard("--source", "task/stale", "--no-ff", "--no-sync-live")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Rule 12 ancestry", r.stdout)
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), main_now)
        self.assertEqual(self.task_state(stale_task["id"]), "STAGE_2_HEAD")

        # An unverified commit is refused in --no-ff mode exactly as in --ff-only mode.
        _, unverified = self.verified("task/unv", "src/unv.py", "U = 1\n", "Not verified", base_ref="main",
                                      verify=False)
        for mode in ("--no-ff", "--ff-only"):
            r = self.guard("--source", "task/unv", mode, "--no-sync-live")
            self.assertNotEqual(r.returncode, 0, mode)
            self.assertIn("Stage 1", r.stdout, mode)
            self.assertEqual(self.rev(self.ship, "refs/heads/main"), main_now)

        # Landing the ship tip itself with --no-ff would record an empty merge: refused.
        r = self.guard("--source", "main", "--no-ff", "--no-sync-live")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue("nothing to record" in r.stdout or "Stage 1" in r.stdout, r.stdout)
        self.assertEqual(self.rev(self.ship, "refs/heads/main"), main_now)
        self.assertEqual(land_merge_source(self.ship, main_now), fresh_sha)
        self.assertFalse(_git(self.ship, "merge-base", "--is-ancestor", stale_sha, main_now, check=False).returncode == 0)

    # ── origin's pre-receive: pure land merges only ──────────────────
    def test_pre_receive_accepts_a_hand_made_pure_land_merge_and_refuses_impure_ones(self) -> None:
        task, sha = self.verified("task/hand", "src/hand.py", "H = 1\n", "Hand-made land")
        main_before = self.rev(self.ship, "refs/heads/main")
        tree = self.rev(self.ship, f"{sha}^{{tree}}")

        # Impure 1: the merge carries an extra change of its own (tree != verified tree).
        (self.root / "extra").mkdir()
        _git(self.ship, "worktree", "add", "--detach", str(self.root / "extra" / "wt"), sha)
        xwt = self.root / "extra" / "wt"
        (xwt / "src" / "sneaky.py").write_text("SNEAKY = True\n", encoding="utf-8")
        _git(xwt, "add", "src/sneaky.py")
        sneaky_tree = _git(xwt, "write-tree").stdout.strip()
        impure = _git(self.ship, "commit-tree", sneaky_tree, "-p", main_before, "-p", sha, "-m",
                      f"Land {task['id']}: with a rider").stdout.strip()
        self.assertIsNone(land_merge_source(self.ship, impure))
        r = _git(self.ship, "push", "origin", f"{impure}:refs/heads/main", check=False, env=self.env())
        self.assertNotEqual(r.returncode, 0, "a merge with its own changes must not ride on a verified parent")
        self.assertIn("pre-receive refused push to protected ref", r.stderr)
        self.assertIn(f"No task found with signed Stage 1 PASS and Stage 2 PASS for commit {impure!r}", r.stderr)
        self.assertEqual(self.rev(self.bare, "refs/heads/main"), main_before)

        # Impure 2: the second parent is not verified.
        _, unv = self.verified("task/hand-unv", "src/hand_unv.py", "U = 2\n", "Unverified parent", verify=False)
        unv_merge = _git(self.ship, "commit-tree", self.rev(self.ship, f"{unv}^{{tree}}"), "-p", main_before,
                         "-p", unv, "-m", "Land: unverified").stdout.strip()
        self.assertEqual(land_merge_source(self.ship, unv_merge), unv, "pure shape, but its parent is unverified")
        r = _git(self.ship, "push", "origin", f"{unv_merge}:refs/heads/main", check=False, env=self.env())
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pre-receive refused push to protected ref", r.stderr)
        self.assertIn(f"for commit {unv!r}", r.stderr, "judged through its (unverified) second parent")
        self.assertEqual(self.rev(self.bare, "refs/heads/main"), main_before)

        # Pure: what a Head's own `git merge --no-ff` produces. Origin accepts it, then `nyx-board land`.
        _git(self.ship, "merge", "--no-ff", "--no-edit", "-m", f"Land {task['id']}: Hand-made land", "task/hand",
             env=self.env())
        merge = self.rev(self.ship, "refs/heads/main")
        self.assertEqual(self.rev(self.ship, f"{merge}^{{tree}}"), tree)
        self.assertEqual(land_merge_source(self.ship, merge), sha)
        r = _git(self.ship, "push", "origin", "main", check=False, env=self.env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.rev(self.bare, "refs/heads/main"), merge)
        land = subprocess.run(
            [str(CLI_BIN), "--json", "land", "--task", task["id"], "--agent-id", "head-main", "--commit", sha,
             "--local-sha", merge, "--github-sha", merge],
            env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(land.returncode, 0, land.stdout + land.stderr)
        self.assertEqual(self.task_state(task["id"]), "LANDED")

    def test_land_merge_source_shapes(self) -> None:
        _, a = self.verified("task/shape-a", "src/a.py", "A = 1\n", "Shape A")
        _, b = self.verified("task/shape-b", "src/b.py", "B = 1\n", "Shape B")
        main = self.rev(self.ship, "refs/heads/main")
        tree_a = self.rev(self.ship, f"{a}^{{tree}}")
        self.assertIsNone(land_merge_source(self.ship, a), "an ordinary commit is not a land merge")
        # Diverged parents (a real merge of two lines of work): not a pure land.
        diverged = _git(self.ship, "commit-tree", tree_a, "-p", b, "-p", a, "-m", "merge two lines").stdout.strip()
        self.assertIsNone(land_merge_source(self.ship, diverged))
        # Three parents: never.
        octo = _git(self.ship, "commit-tree", tree_a, "-p", main, "-p", a, "-p", b, "-m", "octopus").stdout.strip()
        self.assertIsNone(land_merge_source(self.ship, octo))
        # Parents swapped (verified commit first): the first parent is not an ancestor of the second.
        swapped = _git(self.ship, "commit-tree", tree_a, "-p", a, "-p", main, "-m", "swapped").stdout.strip()
        self.assertIsNone(land_merge_source(self.ship, swapped))
        self.assertIsNone(land_merge_source(self.ship, "0" * 40))
        pure = _git(self.ship, "commit-tree", tree_a, "-p", main, "-p", a, "-m", "Land T: pure").stdout.strip()
        self.assertEqual(land_merge_source(self.ship, pure), a)


if __name__ == "__main__":
    unittest.main()
