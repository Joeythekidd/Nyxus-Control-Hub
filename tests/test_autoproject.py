#!/usr/bin/env python3
"""Which project the Cockpit, Pocket and nyxus-wake open without --project (PRP-0130).

    python3 tests/test_autoproject.py [-v]

The four steps, in order, each proven on its own and against the ones
before it:

  1. --project, else NYXUS_BOARD_PROJECT (NYX_BOARD_PROJECT and the older
     NYXUS_BOARD32_PROJECT too);
  2. the registered project the current folder belongs to: the repo's
     nyxus-board.json binding, the folder, its git top level, or a linked
     worktree's main checkout, deepest registered root first;
  3. the board's list: an active Head first, then the latest activity, then
     the first one listed;
  4. zero projects: nothing, and an onboarding note. No project name is
     built in anywhere.

The last class runs the real thing (bin/nyxus-board-32 --which-project, the
Board poller, nyxus-wake) against a throwaway board (tests/fakeboard.py).
Nothing here reads or writes the live board.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from nyxus_board32 import autoproject as A  # noqa: E402

PROJECT_VARS = ("NYXUS_BOARD_PROJECT", "NYX_BOARD_PROJECT", "NYXUS_BOARD32_PROJECT")


def git(cwd: str, *args: str) -> str:
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    p = subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args], cwd=cwd,
                       env=env, capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr}")
    return p.stdout


def proj(pid: str, repo: str = "", head: bool = False, updated: str | None = None,
         created: str | None = None, live: str | None = None) -> dict:
    """A project row shaped like `nyx-board --json project list`."""
    return {"id": pid, "name": pid.title(), "repo_path": repo, "live_repo_path": live,
            "created_at": created, "updated_at": updated, "last_reconciled_at": None,
            "active_head": {"agent_id": "head-x", "status": "ACTIVE", "claimed_at": updated or created,
                            "last_heartbeat_at": updated or created} if head else None}


def no_board():
    raise AssertionError("the board must not be asked when the answer is already known")


class Folders(unittest.TestCase):
    """Real folders and real git repos under one temporary directory."""

    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="autoproject-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def repo(self, *parts: str) -> str:
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        git(path, "init", "-q")
        git(path, "commit", "-q", "--allow-empty", "-m", "init")
        return path

    def folder(self, *parts: str) -> str:
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return path


# ── 1. explicit wins ─────────────────────────────────────────────────────
class Step1Explicit(Folders):
    def test_explicit_project_wins_over_env_and_folder(self) -> None:
        app = self.repo("app")
        pick = A.resolve("my-app", env={"NYXUS_BOARD_PROJECT": "from-env"}, cwd=app, lister=no_board)
        self.assertEqual((pick.project, pick.how), ("my-app", "explicit"))
        self.assertEqual(pick.note, "")

    def test_env_var_wins_over_folder_and_board(self) -> None:
        app = self.repo("app")
        for var in PROJECT_VARS:
            with self.subTest(var=var):
                pick = A.resolve(None, env={var: " from-env "}, cwd=app, lister=no_board)
                self.assertEqual((pick.project, pick.how, pick.detail), ("from-env", "env", var))

    def test_env_vars_in_documented_order(self) -> None:
        env = {"NYXUS_BOARD32_PROJECT": "old", "NYX_BOARD_PROJECT": "engine", "NYXUS_BOARD_PROJECT": "new"}
        self.assertEqual(A.resolve(None, env=env, lister=no_board).project, "new")
        del env["NYXUS_BOARD_PROJECT"]
        self.assertEqual(A.resolve(None, env=env, lister=no_board).project, "engine")
        del env["NYX_BOARD_PROJECT"]
        self.assertEqual(A.resolve(None, env=env, lister=no_board).project, "old")

    def test_blank_explicit_and_blank_env_are_ignored(self) -> None:
        rows = [proj("only", self.folder("only"))]
        pick = A.resolve("  ", env={"NYXUS_BOARD_PROJECT": "", "NYX_BOARD_PROJECT": "   "},
                         cwd=self.folder("elsewhere"), lister=lambda: rows)
        self.assertEqual(pick.project, "only")
        self.assertNotIn(pick.how, ("explicit", "env"))


# ── 2. the folder you are in ─────────────────────────────────────────────
class Step2Folder(Folders):
    def test_subfolder_of_a_registered_repo_picks_it_over_an_active_head(self) -> None:
        app, other = self.repo("app"), self.repo("other")
        sub = self.folder("app", "src", "deep")
        rows = [proj("other", other, head=True, updated="2026-12-20T10:00:00+00:00"), proj("app", app)]
        for cwd in (app, sub):
            with self.subTest(cwd=cwd):
                pick = A.resolve(None, env={}, cwd=cwd, lister=lambda: rows)
                self.assertEqual((pick.project, pick.how), ("app", "cwd"))
                self.assertEqual(pick.detail, app)

    def test_a_plain_folder_inside_a_registered_folder_matches_too(self) -> None:
        plain = self.folder("notes")                 # a --tier free project need not be a git repo
        inside = self.folder("notes", "week-51")
        pick = A.resolve(None, env={}, cwd=inside, lister=lambda: [proj("x", self.folder("x")), proj("notes", plain)])
        self.assertEqual((pick.project, pick.how), ("notes", "cwd"))

    def test_deepest_registered_root_wins(self) -> None:
        outer = self.repo("mono")
        inner = self.repo("mono", "packages", "web")       # a nested repo registered on its own
        rows = [proj("mono", outer), proj("web", inner)]
        self.assertEqual(A.resolve(None, env={}, cwd=self.folder("mono", "packages", "web", "src"),
                                   lister=lambda: rows).project, "web")
        self.assertEqual(A.resolve(None, env={}, cwd=self.folder("mono", "docs"), lister=lambda: rows).project, "mono")

    def test_linked_worktree_outside_the_repo_maps_to_its_main_checkout(self) -> None:
        app = self.repo("app")
        wt = os.path.join(self.tmp, "worktrees", "app", "t-0001")
        os.makedirs(os.path.dirname(wt))
        git(app, "worktree", "add", "-q", "-b", "build/t-0001", wt)
        rows = [proj("busy", self.repo("busy"), head=True, updated="2026-12-21T00:00:00+00:00"), proj("app", app)]
        pick = A.resolve(None, env={}, cwd=os.path.join(wt), lister=lambda: rows)
        self.assertEqual((pick.project, pick.how), ("app", "cwd"))
        self.assertIn(app, A.here_paths(wt))

    def test_repo_binding_file_wins(self) -> None:
        app = self.repo("app")
        with open(os.path.join(app, ".git", "nyxus-board.json"), "w") as f:
            json.dump({"project_id": "bound-id", "repo_path": app}, f)
        rows = [proj("app", app), proj("bound-id", self.folder("somewhere-else"))]
        pick = A.resolve(None, env={}, cwd=app, lister=lambda: rows)
        self.assertEqual((pick.project, pick.how, pick.detail), ("bound-id", "cwd", "nyxus-board.json"))

    def test_binding_to_an_unregistered_project_is_ignored(self) -> None:
        app = self.repo("app")
        with open(os.path.join(app, ".git", "nyxus-board.json"), "w") as f:
            json.dump({"project_id": "gone"}, f)
        pick = A.resolve(None, env={}, cwd=app, lister=lambda: [proj("app", app)])
        self.assertEqual(pick.project, "app")

    def test_live_repo_path_counts_as_the_projects_folder(self) -> None:
        live = self.folder("deployed", "shell")
        rows = [proj("os", self.folder("src", "os"), live=live), proj("z", self.folder("z"), head=True)]
        self.assertEqual(A.resolve(None, env={}, cwd=live, lister=lambda: rows).project, "os")

    def test_symlinked_folder_resolves(self) -> None:
        app = self.repo("app")
        link = os.path.join(self.tmp, "app-link")
        os.symlink(app, link)
        self.assertEqual(A.resolve(None, env={}, cwd=link, lister=lambda: [proj("z", self.folder("z")),
                                                                         proj("app", app)]).project, "app")

    def test_a_name_prefix_is_not_a_parent_folder(self) -> None:
        app = self.repo("app")
        sibling = self.folder("app2")
        rows = [proj("app", app)]
        pick = A.resolve(None, env={}, cwd=sibling, lister=lambda: rows)
        self.assertEqual(pick.how, "first", "app2/ is not inside app/")

    def test_a_project_registered_at_root_never_swallows_every_folder(self) -> None:
        rows = [proj("root", "/"), proj("app", self.repo("app"), head=True)]
        self.assertEqual(A.resolve(None, env={}, cwd=self.folder("x"), lister=lambda: rows).how, "active-head")


# ── 3. the board's list ──────────────────────────────────────────────────
class Step3BoardList(Folders):
    def test_active_head_beats_more_recent_activity(self) -> None:
        rows = [proj("recent", self.folder("a"), updated="2026-12-21T12:00:00+00:00"),
                proj("headed", self.folder("b"), head=True, updated="2026-12-01T00:00:00+00:00")]
        pick = A.resolve(None, env={}, cwd=self.folder("elsewhere"), lister=lambda: rows)
        self.assertEqual((pick.project, pick.how), ("headed", "active-head"))

    def test_two_active_heads_the_latest_heartbeat_wins(self) -> None:
        rows = [proj("h1", self.folder("a"), head=True, updated="2026-12-01T00:00:00+00:00"),
                proj("h2", self.folder("b"), head=True, updated="2026-12-02T00:00:00+00:00")]
        self.assertEqual(A.resolve(None, env={}, cwd=self.folder("e"), lister=lambda: rows).project, "h2")

    def test_no_head_most_recent_activity_wins(self) -> None:
        rows = [proj("old", self.folder("a"), created="2026-01-01T00:00:00+00:00"),
                proj("new", self.folder("b"), created="2026-02-01T00:00:00+00:00",
                     updated="2026-12-20T00:00:00+00:00"),
                proj("mid", self.folder("c"), created="2026-06-01T00:00:00+00:00")]
        pick = A.resolve(None, env={}, cwd=self.folder("e"), lister=lambda: rows)
        self.assertEqual((pick.project, pick.how), ("new", "recent"))

    def test_nothing_to_rank_by_the_first_listed(self) -> None:
        rows = [proj("first", self.folder("a")), proj("second", self.folder("b"))]
        pick = A.resolve(None, env={}, cwd=self.folder("e"), lister=lambda: rows)
        self.assertEqual((pick.project, pick.how), ("first", "first"))

    def test_rows_without_an_id_are_skipped(self) -> None:
        rows = [{"repo_path": self.folder("a")}, "junk", {"id": "  "}, proj("real", self.folder("b"))]
        self.assertEqual(A.resolve(None, env={}, cwd=self.folder("e"), lister=lambda: rows).project, "real")


# ── 4. nothing registered ────────────────────────────────────────────────
class Step4Empty(Folders):
    def test_zero_projects_gives_nothing_and_an_onboarding_note(self) -> None:
        for rows in ([], None, [{"name": "no id"}, 7]):
            with self.subTest(rows=rows):
                pick = A.resolve(None, env={}, cwd=self.repo(f"r{id(rows)}"), lister=lambda: rows)
                self.assertEqual((pick.project, pick.how), ("", "none"))
                self.assertEqual(pick.note, A.ONBOARD_NOTE)
                self.assertIn("nyx-hub-init", pick.note)

    def test_unreachable_board_gives_nothing_and_says_so(self) -> None:
        def down():
            raise RuntimeError("Cannot connect to nyx-board-daemon")
        pick = A.resolve(None, env={}, cwd=self.folder("e"), lister=down)
        self.assertEqual((pick.project, pick.how), ("", "unreachable"))
        self.assertIn("Cannot connect", pick.detail)
        self.assertEqual(pick.note, A.OFFLINE_NOTE)

    def test_no_project_name_is_built_in(self) -> None:
        """The old default (one particular project) must never come back as a fallback."""
        default = re.compile(r'''add_argument\(\s*"--project",\s*default=(?!None\b|""\s+if\b)''')
        env_fallback = re.compile(r'''environ\.get\(\s*"NYX\w*_PROJECT"\s*(,\s*"[^"]|\)\s*or\s*"[^"])''')
        for rel in ("nyxus_board32/app.py", "nyxus_board32/pocket.py", "nyxus_board32/wake.py",
                    "nyxus_board32/autoproject.py", "nyxus_board32/board.py", "nyxus_board32/launcher.py"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                src = f.read()
            with self.subTest(file=rel):
                self.assertIsNone(default.search(src), f"{rel} still hardcodes a --project default")
                self.assertIsNone(env_fallback.search(src), f"{rel} reads a project env var with a built-in fallback")


class OfflineThenOnboarding(unittest.TestCase):
    def test_board_says_offline_then_onboarding_never_live(self) -> None:
        from nyxus_board32.board import Board
        b = Board("", cli="/bin/false", note=A.OFFLINE_NOTE)     # a board CLI that always fails
        b._poll_projects()
        snap = b._unregistered("")
        self.assertFalse(b.projects_ok)
        self.assertEqual((snap["ok"], snap["note"], snap["registered"]), (False, A.OFFLINE_NOTE, False))
        self.assertIn("not reachable", snap["error"])
        b.projects_ok, b.projects = True, []                      # the daemon is back, still no project
        snap = b._unregistered("")
        self.assertEqual((snap["ok"], snap["note"]), (True, A.ONBOARD_NOTE))
        b._adopt()
        self.assertEqual(b.project, "", "nothing to adopt yet")
        b.projects = [proj("late", "/nonexistent/late")]
        b._adopt()
        self.assertEqual((b.project, b.registered, b.auto), ("late", True, False))

    def test_a_chosen_project_is_never_replaced(self) -> None:
        from nyxus_board32.board import Board
        b = Board("picked", cli="/bin/false")
        self.assertFalse(b.auto)
        b.projects_ok, b.projects = True, [proj("other", "/nonexistent/o", head=True)]
        b._adopt()
        self.assertEqual(b.project, "picked")
        empty = Board("", cli="/bin/false")
        empty.set_project("local-folder", registered=False, note="LOCAL")   # the cockpit chose a folder
        empty.projects_ok, empty.projects = True, [proj("other", "/nonexistent/o")]
        empty._adopt()
        self.assertEqual(empty.project, "local-folder")


# ── the real thing, against a throwaway board ────────────────────────────
class RealBoard(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fakeboard import FakeBoard
        cls.fb = FakeBoard()
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="autoproject-real-"))
        cls.env = {k: v for k, v in cls.fb.env.items() if k not in PROJECT_VARS}
        cls.env.update(NYXUS_BOARD32_CLI=cls.fb.cli_path, PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1",
                       XDG_CONFIG_HOME=os.path.join(cls.tmp, "config"), XDG_STATE_HOME=os.path.join(cls.tmp, "state"),
                       XDG_RUNTIME_DIR=os.path.join(cls.tmp, "run"), HOME=os.path.join(cls.tmp, "home"))
        for d in ("config", "state", "run", "home"):
            os.makedirs(os.path.join(cls.tmp, d), mode=0o700)
        cls.fb.cli("project", "list")           # starts the throwaway daemon on an empty board

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fb.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def which(self, cwd: str, *extra: str) -> tuple[int, dict]:
        p = subprocess.run([os.path.join(ROOT, "bin", "nyxus-board-32"), "--which-project", *extra], cwd=cwd,
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.stderr, "")
        return p.returncode, json.loads(p.stdout)

    def mkrepo(self, name: str) -> str:
        path = os.path.join(self.tmp, "work", name)
        os.makedirs(path)
        git(path, "init", "-q")
        git(path, "commit", "-q", "--allow-empty", "-m", "init")
        return path

    def test_1_empty_board_onboarding_then_adopts_the_first_project(self) -> None:
        rc, out = self.which(self.tmp)
        self.assertEqual((rc, out["project"], out["how"]), (1, "", "none"))
        self.assertIn("nyx-hub-init", out["note"])

        wake = subprocess.run([os.path.join(ROOT, "bin", "nyxus-wake"), "inbox"], cwd=self.tmp, env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(wake.returncode, 2)
        self.assertIn("no project", wake.stderr)

        # An open board with nothing to show waits, then takes the first project registered.
        from nyxus_board32.board import Board
        saved = {k: os.environ.get(k) for k in ("NYX_BOARD_HOME", "NYXUS_BOARD32_CLI")}
        os.environ.update(NYX_BOARD_HOME=self.fb.home, NYXUS_BOARD32_CLI=self.fb.cli_path)
        try:
            pick = A.resolve(None, env={}, cwd=self.tmp)
            board = Board(pick.project, note=pick.note)
            self.assertEqual((board.registered, board.snap["note"]), (False, A.ONBOARD_NOTE))
            self.assertEqual(board.snap["project"], "no project yet")
            board.start()
            try:
                time.sleep(1.0)
                self.assertEqual(board.project, "", "adopted a project that does not exist")
                self.fb.project("gamma", self.mkrepo("gamma"), "Gamma Project")
                end = time.monotonic() + 20
                while time.monotonic() < end and not (board.project == "gamma" and board.snap.get("ok")
                                                      and board.snap.get("registered")):
                    time.sleep(0.2)
                self.assertEqual(board.project, "gamma")
                self.assertTrue(board.snap.get("ok"), board.snap.get("error"))
                self.assertEqual(board.snap.get("project"), "Gamma Project")
            finally:
                board.stop()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_2_folder_beats_head_and_env_beats_folder(self) -> None:
        alpha, beta = self.mkrepo("alpha"), self.mkrepo("beta")
        self.fb.project("alpha", alpha)
        self.fb.project("beta", beta)
        self.fb.head("beta")
        rc, out = self.which(os.path.join(alpha))
        self.assertEqual((rc, out["project"], out["how"]), (0, "alpha", "cwd"))
        os.makedirs(os.path.join(alpha, "src"))
        self.assertEqual(self.which(os.path.join(alpha, "src"))[1]["project"], "alpha")
        rc, out = self.which(self.tmp)
        self.assertEqual((out["project"], out["how"]), ("beta", "active-head"))
        env_out = subprocess.run([os.path.join(ROOT, "bin", "nyxus-board-32"), "--which-project"], cwd=alpha,
                                 env=dict(self.env, NYXUS_BOARD_PROJECT="beta"), capture_output=True, text=True,
                                 timeout=60)
        self.assertEqual(json.loads(env_out.stdout)["how"], "env")
        rc, out = self.which(alpha, "--project", "gamma")
        self.assertEqual((out["project"], out["how"]), ("gamma", "explicit"))
        # nyxus-wake finds the project from the folder as well.
        wake = subprocess.run([os.path.join(ROOT, "bin", "nyxus-wake"), "inbox"], cwd=alpha, env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((wake.returncode, wake.stderr), (0, ""))
        self.assertEqual(json.loads(wake.stdout)["unread"], 0)


if __name__ == "__main__":
    unittest.main()
