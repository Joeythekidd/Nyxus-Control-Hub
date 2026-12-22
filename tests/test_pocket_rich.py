#!/usr/bin/env python3
"""Nyxus Pocket v2's rich views: diffs from real throwaway repositories, proposal cards, sparklines, the router.

    python3 tests/test_pocket_rich.py [-v]

Nothing here reads the live board, a real project or the network. Every git
repository is made in a temporary folder with its own HOME and no global config.
"""

from __future__ import annotations

import gc
import http.client
import http.server
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from html.parser import HTMLParser
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "engine", "src"), os.path.dirname(os.path.abspath(__file__))):
    if path not in sys.path:
        sys.path.insert(0, path)

import test_public_clean as hygiene  # noqa: E402
from nyxus_board32 import pocket, pocket_rich as R  # noqa: E402
from nyxus_board32.projects import Project  # noqa: E402

XSS = "<script>alert('x')</script>\"><img src=x onerror=alert(1)>"
OURS = ("nyxus_board32/pocket_rich.py", "docs/POCKET-V2.md", "tests/test_pocket_rich.py")
NOW = 1_800_000_000.0


class Audit(HTMLParser):
    """Parses a fragment the way a browser would and notes anything that must not be there."""

    VOID = {"img", "br", "input", "meta", "link", "hr"}

    def __init__(self, text: str):
        super().__init__()
        self.tags: list[str] = []
        self.bad: list[str] = []
        self.words: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []
        self.stack: list[str] = []
        self.feed(text)
        self.close()
        if self.stack:
            self.bad.append(f"never closed: {self.stack}")

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag in ("script", "img", "iframe", "object", "style", "link", "base", "form"):
            self.bad.append(f"<{tag}>")
        for k, v in attrs:
            self.attrs.append((tag, k, v))
            if k.startswith("on") or k == "style" or (k in ("href", "src") and not (v or "").startswith("/fragment/")):
                self.bad.append(f"{tag} {k}={v}")
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.bad.append(f"</{tag}> does not match")

    def handle_data(self, data):
        self.words.append(data)

    @property
    def text(self) -> str:
        return "".join(self.words)


class Repo:
    def __init__(self, parent: str, name: str = "repo"):
        self.path = os.path.join(parent, name)
        os.makedirs(self.path)
        self.env = {"PATH": os.environ["PATH"], "HOME": parent, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
                    "GIT_AUTHOR_NAME": "Ada Example", "GIT_AUTHOR_EMAIL": "ada@example.invalid",
                    "GIT_COMMITTER_NAME": "Ada Example", "GIT_COMMITTER_EMAIL": "ada@example.invalid",
                    "GIT_AUTHOR_DATE": "2026-03-04T15:06:07+00:00", "GIT_COMMITTER_DATE": "2026-03-04T15:06:07+00:00"}
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        r = subprocess.run(["git", "-C", self.path, *args], env=self.env, capture_output=True, text=True)
        if r.returncode:
            raise AssertionError(f"git {args}: {r.stderr}")
        return r.stdout.strip()

    def write(self, name: str, data: str | bytes) -> None:
        full = os.path.join(self.path, name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="nyxus-rich-")
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, {"HOME": self.tmp, "XDG_CONFIG_HOME": os.path.join(self.tmp, "cfg"),
                                           "NYXUS_BOARD32_LOCKED_WORDS": "vault-secret"})
        env.start()
        self.addCleanup(env.stop)

    def refused(self, status: int, fn, *args, **kw) -> str:
        with self.assertRaises(R.RichError) as e:
            fn(*args, **kw)
        self.assertEqual(e.exception.status, status, e.exception.message)
        return e.exception.message


class T1_Sha(TempCase):
    BAD = ["", None, 7, "abc123", "g" * 40, "a" * 41, "abcdef1\n", "abcdef1 ", " abcdef1", "../abcdef1", "../../etc/passwd",
           "; rm -rf /", "abcdef1; rm -rf ~", "abcdef1 && id", "$(id)", "`id`", "--output=/tmp/x", "-abcdef1", "HEAD", "main",
           "abcdef1..abcdef2", "abcdef1^", "abcdef1:README", "abcdef1\0", "ａｂｃｄｅｆ１", "１２３４５６７"]

    def test_only_hex_of_the_right_length(self) -> None:
        for bad in self.BAD:
            self.assertIsNone(R.valid_sha(bad), repr(bad))
        self.assertEqual(R.valid_sha("ABCDEF1"), "abcdef1")
        self.assertEqual(R.valid_sha("a" * 40), "a" * 40)

    def test_a_bad_sha_never_reaches_git_or_the_project_lookup(self) -> None:
        def boom(*a, **k):
            raise AssertionError("must not be called")
        ctx = R.RichContext(boom, boom, dict, list)
        with mock.patch.object(R.subprocess, "Popen", boom), mock.patch.object(R.subprocess, "run", boom):
            for bad in self.BAD:
                self.refused(400, R.get_commit_diff, self.tmp, bad)
                status, _, _ = R.handle_rich_route("/api/diff", {"project": "x", "sha": bad or ""}, ctx)
                self.assertEqual(status, 400, repr(bad))


class T2_Diff(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = Repo(self.tmp)

    def test_header_stats_and_numbered_lines(self) -> None:
        self.repo.write("app/main.py", "".join(f"line {i}\n" for i in range(1, 21)))
        self.repo.commit("first")
        self.repo.write("app/main.py", "".join(f"line {i}\n" for i in range(1, 21) if i != 10).replace("line 15\n", "line 15\nnew = 1\nmore = 2\n"))
        sha = self.repo.commit("Teach it to count\n\nBecause it could not.")
        d = R.get_commit_diff(self.repo.path, sha[:9])
        self.assertEqual((d["sha"], d["author"], d["subject"], d["body"]), (sha, "Ada Example", "Teach it to count", "Because it could not."))
        self.assertEqual(datetime.fromisoformat(d["date"]).timestamp(), 1772636767)
        self.assertEqual({k: d["stats"][k] for k in ("files", "ins", "del")}, {"files": 1, "ins": 2, "del": 1})
        self.assertFalse(d["truncated"])
        lines = [ln for h in d["files"][0]["hunks"] for ln in h["lines"]]
        self.assertIn({"t": "-", "old": 10, "new": None, "text": "line 10"}, lines)
        self.assertIn({"t": "+", "old": None, "new": 15, "text": "new = 1"}, lines)
        self.assertIn({"t": " ", "old": 16, "new": 17, "text": "line 16"}, lines)
        page = R.render_diff_html(d)
        a = Audit(page)
        self.assertEqual(a.bad, [])
        self.assertIn("Mar 4, 2026 3:06 PM", a.text)
        self.assertIn("+2", a.text)
        self.assertIn('class="rx-l rx-add"', page)
        self.assertIn('class="rx-l rx-rem"', page)
        self.assertNotIn("ada@example.invalid", json.dumps(d) + page, "an e-mail address is not needed on the phone")

    def test_every_kind_of_change(self) -> None:
        r = self.repo
        r.write("gone.txt", "a\nb\n")
        r.write("old name.txt", "".join(f"{i}\n" for i in range(30)))
        r.write("run.sh", "#!/bin/sh\n")
        r.write("pic.bin", b"\0\1\2")
        r.write("swap", "text\n")
        r.write("noeol", "x")
        first = r.commit("base")
        os.unlink(os.path.join(r.path, "gone.txt"))
        os.rename(os.path.join(r.path, "old name.txt"), os.path.join(r.path, "new name.txt"))
        os.chmod(os.path.join(r.path, "run.sh"), 0o755)
        r.write("pic.bin", b"\0\3\4")
        os.unlink(os.path.join(r.path, "swap"))
        os.symlink("run.sh", os.path.join(r.path, "swap"))
        r.write("noeol", "y")
        r.write('caf\u00e9 "q"\t.txt', "hi\n")
        r.write("empty", "")
        r.write("tricky.sql", "")
        d = R.get_commit_diff(r.path, r.commit("everything"))
        by = {f["path"]: f for f in d["files"]}
        self.assertEqual(by["gone.txt"]["status"], "deleted")
        self.assertEqual((by["new name.txt"]["status"], by["new name.txt"]["old_path"]), ("renamed", "old name.txt"))
        self.assertEqual(by["run.sh"]["status"], "mode")
        self.assertTrue(by["pic.bin"]["binary"])
        self.assertEqual(by['caf\u00e9 "q"\t.txt']["status"], "added")
        self.assertEqual((by["empty"]["status"], by["empty"]["hunks"]), ("added", []))
        self.assertIn("swap", by)
        self.assertEqual([ln["t"] for ln in by["noeol"]["hunks"][0]["lines"]], ["-", "\\", "+", "\\"])
        self.assertEqual(Audit(R.render_diff_html(d)).bad, [])
        root = R.get_commit_diff(r.path, first)
        self.assertEqual({f["status"] for f in root["files"]}, {"added"}, "a first commit is shown too")
        none = R.get_commit_diff(r.path, r.commit("nothing at all"))
        self.assertIn("changes no files", Audit(R.render_diff_html(none)).text)

    def test_content_that_looks_like_diff_syntax(self) -> None:
        self.repo.write("q.sql", "-- old comment\n-- a/evil\n@@ -1 +1 @@\nkeep\n")
        self.repo.commit("a")
        self.repo.write("q.sql", "++ b/evil\ndiff --git a/x b/x\nkeep\n")
        d = R.get_commit_diff(self.repo.path, self.repo.commit("b"))
        self.assertEqual([f["path"] for f in d["files"]], ["q.sql"])
        self.assertEqual((d["files"][0]["ins"], d["files"][0]["del"]), (2, 3))
        self.assertEqual((d["stats"]["ins"], d["stats"]["del"]), (2, 3))

    def test_a_merge_is_shown_against_its_first_parent(self) -> None:
        r = self.repo
        r.write("a", "1\n")
        r.commit("base")
        r.git("switch", "-q", "-c", "side")
        r.write("b", "2\n")
        r.commit("side work")
        r.git("switch", "-q", "main")
        r.write("c", "3\n")
        r.commit("main work")
        r.git("merge", "-q", "--no-ff", "-m", "Land it", "side")
        d = R.get_commit_diff(r.path, r.git("rev-parse", "HEAD"))
        self.assertEqual([f["path"] for f in d["files"]], ["b"])
        self.assertIn("first parent", R.render_diff_html(d))

    def test_the_line_cap(self) -> None:
        self.repo.write("a_big.txt", "".join(f"row {i}\n" for i in range(5000)))
        self.repo.write("z_last.txt", "never reached\n")
        d = R.get_commit_diff(self.repo.path, self.repo.commit("big"))
        self.assertTrue(d["truncated"])
        shown = sum(len(h["lines"]) for f in d["files"] for h in f["hunks"])
        self.assertGreater(shown, 1900)
        self.assertLessEqual(shown, R.MAX_DIFF_LINES)
        self.assertEqual((d["stats"]["files"], d["stats"]["ins"]), (2, 5001), "the totals still cover the whole commit")
        self.assertTrue(d["files"][0]["partial"])
        self.assertEqual([o["path"] for o in d["omitted"]], ["z_last.txt"])
        text = Audit(R.render_diff_html(d)).text
        self.assertIn("This diff is cut short", text)
        self.assertIn("z_last.txt", text)

    def test_the_byte_cap_and_long_lines(self) -> None:
        self.repo.write("wide.txt", "".join("\u00e9" * 400 + "\n" for _ in range(1000)))
        sha = self.repo.commit("wide")
        d = R.get_commit_diff(self.repo.path, sha)
        self.assertTrue(d["truncated"])
        got = [ln["text"] for h in d["files"][0]["hunks"] for ln in h["lines"]]
        self.assertLessEqual(sum(len(t.encode()) for t in got), R.MAX_DIFF_BYTES)
        self.assertEqual(set(got), {"\u00e9" * 400}, "never half a line or half a character")
        self.assertTrue(R.get_commit_diff(self.repo.path, sha, max_bytes=50)["truncated"], "even a cap smaller than the first header")
        self.repo.write("min.js", "x" * 50_000 + "\n")
        d = R.get_commit_diff(self.repo.path, self.repo.commit("minified"))
        line = d["files"][0]["hunks"][0]["lines"][0]["text"]
        self.assertLess(len(line), R.MAX_LINE_CHARS + 60)
        self.assertIn("+49000 characters", line)

    def test_exactly_at_the_cap_is_not_called_short(self) -> None:
        self.repo.write("a.txt", "one\ntwo\n")
        sha = self.repo.commit("small")
        n = len(self.repo.git("show", "--format=", "--patch", sha).split("\n"))
        self.assertFalse(R.get_commit_diff(self.repo.path, sha, max_lines=n)["truncated"])
        self.assertTrue(R.get_commit_diff(self.repo.path, sha, max_lines=n - 1)["truncated"])

    def test_a_slow_git_is_stopped(self) -> None:
        self.repo.write("a", "1\n")
        sha = self.repo.commit("a")
        slow = os.path.join(self.tmp, "slow-git")
        with open(slow, "w") as f:
            f.write("#!/bin/sh\nexec sleep 30\n")
        os.chmod(slow, 0o755)
        with mock.patch.dict(os.environ, {"NYXUS_BOARD32_GIT": slow}), mock.patch.object(R, "GIT_TIMEOUT", 0.3):
            t = time.monotonic()
            self.refused(504, R.get_commit_diff, self.repo.path, sha)
            self.assertLess(time.monotonic() - t, 5)

    def test_hostile_text_everywhere_is_neutralised(self) -> None:
        self.repo.git("config", "user.name", XSS)
        self.repo.env.update(GIT_AUTHOR_NAME="Eve <b onclick=1>")
        self.repo.write("<img src=x onerror=alert(2)>.py", f"def f(): return '{XSS}'  # {XSS}\n{XSS}\n")
        sha = self.repo.commit(f"{XSS}\n\nbody {XSS}")
        page = R.render_diff_html(R.get_commit_diff(self.repo.path, sha))
        a = Audit(page)
        self.assertEqual(a.bad, [])
        self.assertNotIn("<script", page.lower())
        self.assertGreaterEqual(a.text.count(XSS), 5, "it is all still there to read, as text")

    def test_invisible_characters_and_tokens(self) -> None:
        token = "unlk_" + "Ab3-_" * 4
        self.repo.write("t.py", f"ok = 1 \u202e# reversed\u2066\nkey = '{token}'\nesc = '\x1b[31m'\nwin\r\n")
        d = R.get_commit_diff(self.repo.path, self.repo.commit(f"use {token}"))
        page = R.render_diff_html(d)
        for text in (json.dumps(d), page):
            self.assertNotIn(token, text)
        self.assertIn("‹U+202E›", Audit(page).text)
        self.assertIn("‹U+001B›[31m", Audit(page).text)
        self.assertIn("win␍", page)
        self.assertFalse(set("\u202e\u2066\x1b\r") & set(page))

    def test_a_repository_cannot_make_the_read_run_anything(self) -> None:
        r, hit = self.repo, os.path.join(self.tmp, "ran")
        trap = os.path.join(self.tmp, "trap")
        with open(trap, "w") as f:
            f.write(f"#!/bin/sh\necho \"$0 $*\" >> {shlex.quote(hit)}\n")
        os.chmod(trap, 0o755)
        r.write(".gitattributes", "*.txt diff=evil\n")
        r.write("a.txt", "one\n")
        r.commit("base")
        r.write("a.txt", "two\n")
        sha = r.commit("change")
        for key in ("diff.external", "diff.evil.command", "diff.evil.textconv", "core.pager", "core.fsmonitor", "gpg.program",
                    "pager.show", "core.sshCommand"):
            r.git("config", key, trap)
        for key, value in (("log.showSignature", "true"), ("color.ui", "always"), ("diff.noprefix", "true"), ("format.pretty", "%H"),
                           ("diff.mnemonicPrefix", "true"), ("log.showRoot", "false"), ("diff.context", "0")):
            r.git("config", key, value)
        elsewhere = Repo(self.tmp, "elsewhere")
        with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(elsewhere.path, ".git"), "GIT_EXTERNAL_DIFF": trap, "GIT_PAGER": trap}):
            d = R.get_commit_diff(r.path, sha)
        self.assertFalse(os.path.exists(hit), "a program named in the repository's config was run")
        self.assertEqual([(f["path"], f["ins"], f["del"]) for f in d["files"]], [("a.txt", 1, 1)])

    def test_reading_leaves_the_repository_as_it_was(self) -> None:
        self.repo.write("a", "1\n")
        sha = self.repo.commit("a")

        def census() -> dict:
            return {os.path.join(d, n): os.stat(os.path.join(d, n)).st_mtime_ns for d, _, names in os.walk(self.repo.path) for n in names}
        before = census()
        R.get_commit_diff(self.repo.path, sha)
        self.assertEqual(census(), before)

    def test_what_is_not_a_commit_here(self) -> None:
        self.repo.write("a", "1\n")
        sha = self.repo.commit("a")
        self.refused(404, R.get_commit_diff, self.repo.path, "f" * 40)
        self.refused(404, R.get_commit_diff, self.repo.path, self.repo.git("rev-parse", "HEAD:a"))      # a file, not a commit
        self.repo.git("branch", "deadbee", sha)
        self.refused(404, R.get_commit_diff, self.repo.path, "deadbee")                                  # a branch, not a SHA
        plain = os.path.join(self.repo.path, "sub")
        os.makedirs(plain)
        self.refused(404, R.get_commit_diff, plain, sha)            # never climbs to a repository further up

    def test_locked_folders_and_files(self) -> None:
        r = Repo(self.tmp, "vault-secret-repo")
        r.write("a", "1\n")
        sha = r.commit("a")
        self.refused(403, R.get_commit_diff, r.path, sha)
        link = os.path.join(self.tmp, "innocent")
        os.symlink(r.path, link)
        self.refused(403, R.get_commit_diff, link, sha)
        worktree = os.path.join(self.tmp, "pointer")
        os.makedirs(worktree)
        with open(os.path.join(worktree, ".git"), "w") as f:
            f.write(f"gitdir: {r.path}/.git\n")
        self.refused(403, R.get_commit_diff, worktree, sha)
        self.repo.write("vault-secret/notes.txt", "the hidden words\n")
        self.repo.write("open.txt", "plain\n")
        d = R.get_commit_diff(self.repo.path, self.repo.commit("mixed"))
        self.assertNotIn("the hidden words", json.dumps(d) + R.render_diff_html(d))
        self.assertIn("contents are not shown", R.render_diff_html(d))
        self.assertIn("plain", R.render_diff_html(d))

    def test_a_linked_worktree_works(self) -> None:
        self.repo.write("a", "1\n")
        sha = self.repo.commit("a")
        wt = os.path.join(self.tmp, "wt")
        self.repo.git("worktree", "add", "-q", "--detach", wt)
        self.assertEqual(R.get_commit_diff(wt, sha)["sha"], sha)

    def test_highlighting_changes_colour_and_nothing_else(self) -> None:
        samples = {"py": "if x < 10 and s == \"a # b\": # why <b>", "js": "const u = 'http://x'; // it's `ok`", "c": "return a->b /* & */ + 0x1F;",
                   "sh": "for f in \"$@\"; do echo ${f#a}; done # end", "conf": '{"a": true, "b": 12}', "": "just <text> & more"}
        for lang, code in samples.items():
            a = Audit(R.highlight(code, lang))
            self.assertEqual((a.text, a.bad), (code, []), lang)
        self.assertIn('<b class="rx-k">if</b>', R.highlight(samples["py"], "py"))
        self.assertIn('<b class="rx-s">&quot;a # b&quot;</b>', R.highlight(samples["py"], "py"))
        self.assertIn('<b class="rx-s">&#x27;http://x&#x27;</b>', R.highlight(samples["js"], "js"))
        t = time.monotonic()
        for nasty in ('"' * 1000, "\\" * 1000, "/*" * 500, "'\\" * 500, "a" * 1000):
            for lang in samples:
                R.highlight(nasty, lang)
        self.assertLess(time.monotonic() - t, 2.0)


def prop(n: int, status: str = "NEW", impact: str = "med", **kw) -> dict:
    return {"id": f"PRP-{n:04d}", "project_id": "demo", "author_agent": "builder-1", "author_model": "model-x", "related_task_id": "T-0001",
            "title": f"Idea {n}", "rationale": f"Because {n}", "area": "docs", "impact": impact, "status": status, "head_recommendation": None,
            "head_reviewed_by": None, "head_note": None, "owner_note": None, "promoted_task_id": None,
            "created_at": f"2026-03-04T15:{n % 60:02d}:00+00:00", "updated_at": f"2026-03-04T15:{n % 60:02d}:00+00:00", **kw}


ROWS = [prop(1), prop(2, impact="high"), prop(3, "HEAD_REVIEWED", "low", head_recommendation="bring_to_owner", head_note="Worth it"),
        prop(4, "OWNER_APPROVED", promoted_task_id="T-0099"), prop(5, "DEFERRED"), prop(6, "DISMISSED", "high"), prop(7, impact="high")]


class T3_Proposals(unittest.TestCase):
    def ids(self, data: dict) -> dict:
        return {g["status"]: [p["id"] for p in g["items"]] for g in data["groups"]}

    def test_groups_and_order(self) -> None:
        d = R.normalize_proposals(ROWS)
        self.assertEqual(self.ids(d), {"OPEN": ["PRP-0003"], "NEW": ["PRP-0007", "PRP-0002", "PRP-0001"], "DEFERRED": ["PRP-0005"],
                                       "ACCEPTED": ["PRP-0004"], "REJECTED": ["PRP-0006"]})
        self.assertEqual([g["status"] for g in d["groups"]][:2], ["OPEN", "NEW"], "what waits on the Owner comes first")
        self.assertEqual(d["counts"]["severity"], {"high": 3, "med": 3, "low": 1})

    def test_filters(self) -> None:
        self.assertEqual(self.ids(R.normalize_proposals(ROWS, "new", "high")), {"NEW": ["PRP-0007", "PRP-0002"]})
        self.assertEqual(set(self.ids(R.normalize_proposals(ROWS, "NEW,OPEN"))), {"NEW", "OPEN"})
        d = R.normalize_proposals(ROWS, "ACCEPTED", "low")
        self.assertEqual((d["groups"], d["matching"], d["total"]), ([], 0, 7))
        self.assertIn("No proposal matches", R.render_proposals_html(d))
        for st, sev in (("bogus", ""), ("", "urgent"), ("NEW,<script>", "")):
            with self.assertRaises(R.RichError) as e:
                R.normalize_proposals(ROWS, st, sev)
            self.assertEqual(e.exception.status, 400)
            self.assertNotIn("<", e.exception.message)

    def test_odd_input_never_breaks_it(self) -> None:
        for raw in (None, [], {}, "text", 5, [None, 3, "x"], {"proposals": None}):
            d = R.normalize_proposals(raw)
            self.assertEqual(d["total"], 0)
            self.assertIn("No proposals on this project", R.render_proposals_html(d))
        d = R.normalize_proposals({"proposals": [{}, {"id": 9, "status": "SOMETHING_NEW", "impact": None, "created_at": 5}]})
        self.assertEqual(d["total"], 2)
        self.assertEqual([g["status"] for g in d["groups"]], ["OPEN", "NEW"], "a state this version does not know is shown, not hidden")
        self.assertEqual(Audit(R.render_proposals_html(d)).bad, [])

    def test_the_commands_are_real_and_exact(self) -> None:
        from nyxus_board.cli import _build_parser
        d = R.normalize_proposals(ROWS)
        by = {p["id"]: p["commands"] for g in d["groups"] for p in g["items"]}
        self.assertEqual([c["command"] for c in by["PRP-0003"]],
                         [f"nyx-board decide-proposal PRP-0003 --decision {v}" for v in ("approve", "defer", "dismiss")])
        self.assertEqual((by["PRP-0004"], by["PRP-0006"]), ([], []), "decided is decided")
        self.assertEqual([c["label"] for c in by["PRP-0005"]], ["Approve", "Dismiss"])
        for c in by["PRP-0003"]:
            args = _build_parser().parse_args(shlex.split(c["command"])[1:])
            self.assertEqual((args.command, args.proposal_id), ("decide-proposal", "PRP-0003"), "the board's own parser takes it")
        page = R.render_proposals_html(d)
        copies = [v for _, k, v in Audit(page).attrs if k == "data-rx-copy"]
        self.assertIn("nyx-board decide-proposal PRP-0003 --decision approve", copies)

    def test_no_command_is_made_from_a_hostile_id(self) -> None:
        for bad in ("PRP-1; rm -rf ~", "PRP-1\nid", "$(id)", "PRP-1 --decision approve", "PRP-", "PRP-１"):
            self.assertEqual(R.decision_commands(bad, "NEW"), [], repr(bad))
            page = R.render_proposals_html(R.normalize_proposals([prop(1, id=bad)]))
            self.assertNotIn("data-rx-copy", page)

    def test_hostile_text_is_neutralised(self) -> None:
        token = "unlk_" + "q" * 24
        bad = prop(8, title=XSS, rationale=XSS * 20 + token, area=XSS, author_agent=XSS, author_model=XSS, related_task_id=XSS,
                   head_note=XSS, head_recommendation=XSS, owner_note=XSS, promoted_task_id=XSS, impact=XSS, status=XSS, id=XSS)
        d = R.normalize_proposals([bad])
        page = R.render_proposals_html(d, project=XSS)
        a = Audit(page)
        self.assertEqual(a.bad, [])
        self.assertNotIn("<script", page.lower())
        self.assertIn(XSS, a.text)
        self.assertNotIn(token, page + json.dumps(d))

    def test_long_lists_and_long_text_are_folded(self) -> None:
        page = R.render_proposals_html(R.normalize_proposals([prop(n, rationale="word " * 300) for n in range(100)]))
        self.assertEqual(page.count("<article"), R.CARDS_PER_GROUP)
        self.assertIn("and 60 more", page)
        self.assertIn("Read all", page)


class T4_Sparklines(unittest.TestCase):
    def curve(self, svg: str) -> list[tuple[float, float]]:
        """Every end point of the visible line."""
        root = ET.fromstring(svg)
        d = [p.get("d") for p in root.iter("{http://www.w3.org/2000/svg}path") if p.get("stroke-width") == "2"][0]
        x0, y0 = re.match(r"M([\d.-]+) ([\d.-]+)", d).groups()
        return [(float(x0), float(y0))] + [(float(c.split()[4]), float(c.split()[5])) for c in re.findall(r"C([^CVZ]+)", d)]

    def test_empty(self) -> None:
        for empty in ([], None, [None, float("nan"), float("inf"), "x", True, 10 ** 400]):
            svg = R.render_sparkline_svg(empty, label="CPU")
            ET.fromstring(svg)
            self.assertIn("no readings yet", svg)
            self.assertNotIn("nan", svg.lower().replace("no readings", ""))
            self.assertEqual(svg.count("<path"), 1, "only the base line")

    def test_a_single_point_is_a_dot(self) -> None:
        svg = R.render_sparkline_svg([42])
        ET.fromstring(svg)
        self.assertIn("h0", svg)
        self.assertNotIn("C", re.sub(r"<title>.*?</title>", "", svg))

    def test_flat_rising_and_falling(self) -> None:
        flat = self.curve(R.render_sparkline_svg([5, 5, 5, 5]))
        self.assertEqual({y for _, y in flat}, {24.0}, "a flat series runs through the middle")
        up = [y for _, y in self.curve(R.render_sparkline_svg([1, 2, 5, 9]))]
        self.assertEqual(up, sorted(up, reverse=True))
        self.assertEqual((up[0], up[-1]), (43.0, 5.0))
        down = [y for _, y in self.curve(R.render_sparkline_svg([9, 5, 2, 1]))]
        self.assertEqual(down, sorted(down))
        xs = [x for x, _ in self.curve(R.render_sparkline_svg([1, 3, 2]))]
        self.assertEqual(xs, sorted(xs))

    def test_a_fixed_scale_and_values_off_it(self) -> None:
        ys = [y for _, y in self.curve(R.render_sparkline_svg([0, 50, 100, 250, -3], lo=0, hi=100))]
        self.assertEqual(ys, [43.0, 24.0, 5.0, 5.0, 43.0])

    def test_the_curve_never_overshoots(self) -> None:
        svg = R.render_sparkline_svg([0, 0, 100, 100, 0, 3, 90, 0], lo=0, hi=100)
        for c in re.findall(r"C([^CVZ\"]+)", svg):
            for y in map(float, c.split()[1::2]):
                self.assertTrue(5.0 <= y <= 43.0, y)

    def test_a_long_series_keeps_its_spike(self) -> None:
        values = [10.0] * 5000
        values[1234] = 99.0
        svg = R.render_sparkline_svg(values, lo=0, hi=100)
        self.assertLessEqual(len(self.curve(svg)), R.MAX_POINTS)
        self.assertAlmostEqual(min(y for _, y in self.curve(svg)), 43 - 0.99 * 38, delta=0.1)
        self.assertIn("highest 99", svg)

    def test_nothing_in_it_can_be_injected_or_fetched(self) -> None:
        svg = R.render_sparkline_svg([1, 2], label=XSS, color=XSS)
        ET.fromstring(svg)
        a = Audit(svg)
        self.assertEqual(a.bad, [])
        self.assertNotIn("url(", svg)
        self.assertEqual(re.findall(r"https?://[^\"]+", svg), ["http://www.w3.org/2000/svg"], "the SVG name space only")

    def test_landing_velocity(self) -> None:
        day = 86400
        tasks = [{"state": "LANDED", "landed": NOW - 60}, {"state": "LANDED", "landed": NOW - day + 5}, {"state": "LANDED", "landed": NOW - 2.5 * day},
                 {"state": "LANDED", "landed": None, "updated": NOW - 13.5 * day}, {"state": "LANDED", "landed": NOW - 14 * day},
                 {"state": "BUILDING", "landed": NOW}, {"state": "LANDED"}, None, {"state": "LANDED", "landed": NOW + 30}]
        self.assertEqual(R.landing_velocity(tasks, NOW), [1] + [0] * 10 + [1, 0, 3])
        self.assertEqual(R.landing_velocity(None, NOW), [0] * 14)

    def test_history_and_panel(self) -> None:
        h = R.VitalsHistory(keep=5)
        h.sample({}, NOW)
        h.sample(None, NOW)
        self.assertEqual(h.series()[1], 0.0)
        for i in range(8):
            h.sample({"cpu": 10.0 * i, "mem_used": 8.0, "mem_total": 32.0, "gpu": {"util": 50.0, "mem_used": 2.0, "mem_total": 8.0} if i % 2 else None},
                     NOW + 60 * i)
        h.sample({"cpu": 99.0}, NOW + 420.5)            # two phones asking at once do not double the points
        got, span = h.series()
        self.assertEqual((got["cpu"], got["ram"], got["vram"], span), ([30.0, 40.0, 50.0, 60.0, 70.0], [25.0] * 5, [25.0] * 3, 240.0))
        data = R.sparkline_data(h, [{"state": "LANDED", "landed": NOW}], NOW)
        json.dumps(data)
        self.assertEqual([s["key"] for s in data["series"]], ["cpu", "gpu", "ram", "vram", "velocity"])
        a = Audit(R.render_vitals_panel_html(data))
        self.assertEqual(a.bad, [])
        for want in ("min 30%", "max 70%", "70%", "1 in 14 days", "last 4 min"):
            self.assertIn(want, a.text)
        empty = Audit(R.render_vitals_panel_html(R.sparkline_data(R.VitalsHistory(), [], NOW)))
        self.assertEqual((empty.bad, empty.text.count("no reading")), ([], 8), "a pill and a title for each of the four")


class T5_Routes(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = Repo(self.tmp, "demo")
        self.repo.write("a.py", "x = 1\n")
        self.sha = self.repo.commit("one")
        self.asked: list[str] = []

        def repo_for(name: str) -> str:
            self.asked.append(name)
            if name not in ("", "demo"):
                raise R.RichError(404, "no such project")
            return self.repo.path
        self.ctx = R.RichContext(repo_for, lambda name: ROWS, lambda: {"cpu": 12.0, "mem_used": 1.0, "mem_total": 4.0}, list)

    def test_json_and_html(self) -> None:
        for view, q in (("diff", {"project": "demo", "sha": self.sha}), ("proposals", {"project": "demo"}), ("sparklines", {})):
            status, body, ctype = R.handle_rich_route(f"/api/{view}", q, self.ctx)
            self.assertEqual((status, ctype), (200, "application/json"), body)
            self.assertIsInstance(json.loads(body), dict)
            status, body, ctype = R.handle_rich_route(f"/fragment/{view}", q, self.ctx)
            self.assertEqual((status, ctype), (200, "text/html; charset=utf-8"))
            self.assertEqual(Audit(body.decode()).bad, [], view)

    def test_query_forms(self) -> None:
        for q in (f"project=demo&sha={self.sha}", {"project": ["demo"], "sha": [self.sha]}, {"sha": self.sha}):
            self.assertEqual(R.handle_rich_route("/api/diff", q, self.ctx)[0], 200, q)
        self.assertEqual(R.handle_rich_route("/api/diff", None, self.ctx)[0], 400)
        self.assertEqual(R.handle_rich_route("/api/diff", {"sha": []}, self.ctx)[0], 400)

    def test_errors_keep_the_shape_of_the_route(self) -> None:
        status, body, _ = R.handle_rich_route("/api/diff", {"project": "nope", "sha": self.sha}, self.ctx)
        self.assertEqual((status, json.loads(body)), (404, {"error": "no such project"}))
        status, body, ctype = R.handle_rich_route("/fragment/proposals", {"status": XSS}, self.ctx)
        self.assertEqual((status, ctype), (400, "text/html; charset=utf-8"))
        self.assertEqual(Audit(body.decode()).bad, [])
        self.assertNotIn(self.tmp, R.handle_rich_route("/api/diff", {"sha": "f" * 40}, self.ctx)[1].decode(), "no path is given away")

    def test_other_paths_are_not_ours(self) -> None:
        for path in ("/", "/api/state", "/api/diff/", "/api/diffs", "/fragment", "/api/../api/diff", "//api/diff"):
            self.assertIsNone(R.handle_rich_route(path, {}, self.ctx), path)

    def test_half_a_surrogate_pair_does_not_break_the_answer(self) -> None:
        self.ctx.proposals_for = lambda name: [prop(1, title="broken \ud83d here")]
        for kind in ("api", "fragment"):
            self.assertEqual(R.handle_rich_route(f"/{kind}/proposals", {}, self.ctx)[0], 200)

    def desk(self) -> types.SimpleNamespace:
        demo, bare, locked = Project("demo", self.repo.path), Project("bare", self.tmp), Project("vault-secret", os.path.join(self.tmp, "vault-secret"))
        demo.board_id = "demo-board"
        cli = os.path.join(self.tmp, "nyx-board")
        with open(cli, "w") as f:
            f.write(f"#!{sys.executable}\nimport json, sys\nopen({cli + '.log'!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\nprint({json.dumps(ROWS)!r})\n")
        os.chmod(cli, 0o755)
        ck = types.SimpleNamespace(project=demo, projects=[demo, bare, locked], vitals=lambda: {"cpu": 33.0})
        board = types.SimpleNamespace(cli=cli, snap={"tasks": [{"state": "LANDED", "landed": time.time()}]})
        return types.SimpleNamespace(lock=threading.RLock(), ck=ck, board=board)

    def test_context_for_a_desk(self) -> None:
        self.assertTrue(Project("vault-secret", "/x/vault-secret").locked)
        desk = self.desk()
        ctx = R.context_for(desk)
        self.addCleanup(ctx.close)
        get = lambda path, **q: R.handle_rich_route(path, q, ctx)          # noqa: E731
        for name in ("demo", "demo-board", ""):
            self.assertEqual(get("/api/diff", project=name, sha=self.sha)[0], 200, name)
        self.assertEqual(get("/api/diff", project="vault-secret", sha=self.sha)[0], 403)
        self.assertEqual(get("/api/diff", project="../demo", sha=self.sha)[0], 404)
        self.assertEqual(get("/api/proposals", project="bare")[0], 404)
        for _ in range(3):
            self.assertEqual(json.loads(get("/api/proposals")[1])["total"], len(ROWS))
        with open(desk.board.cli + ".log") as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(calls, [["--no-autostart", "--json", "proposals", "--project", "demo-board"]], "asked once, read-only, then remembered")
        spark = json.loads(get("/api/sparklines")[1])["series"]
        self.assertEqual((spark[0]["current"], spark[-1]["total"]), (33.0, 1))

    def test_a_board_that_fails(self) -> None:
        bad = os.path.join(self.tmp, "bad-cli")
        with open(bad, "w") as f:
            f.write("#!/bin/sh\necho 'daemon is down' >&2\nexit 3\n")
        os.chmod(bad, 0o755)
        self.assertIn("daemon is down", self.refused(502, R.read_proposals, "demo", bad))
        self.refused(502, R.read_proposals, "demo", "/bin/echo")            # answers, but not with JSON
        self.refused(404, R.read_proposals, "--db=/tmp/x", bad)

    def test_the_sampler_ends_with_its_context(self) -> None:
        seen = []
        ctx = R.RichContext(str, list, lambda: seen.append(1) or {"cpu": 1.0}, list).start(every=0.01)
        thread = next(t for t in threading.enumerate() if t.name == "pocket-rich" and t._args[1] is ctx._stop)
        end = time.monotonic() + 5
        while len(seen) < 3 and time.monotonic() < end:
            time.sleep(0.01)
        self.assertGreaterEqual(len(seen), 3)
        del ctx
        gc.collect()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_wired_into_the_real_pocket_server(self) -> None:
        """The documented wire-in, on pocket.py's own handler: same sign-in, same headers."""
        desk = self.desk()
        rich = R.context_for(desk)
        self.addCleanup(rich.close)
        pk = pocket.Pocket({"pin": pocket.hash_pin("plum-rain-42"), "allow": {}, "allow_logins": [], "hosts": [], "session_hours": 1},
                           desk, os.path.join(self.tmp, "audit.log"))

        class Wired(pocket.make_handler(pk)):
            def _json(self, obj, code=200, extra=None):
                # Where do_GET ends up for a signed-in GET it does not know: the wire-in goes just above that line.
                path, _, query = self.path.partition("?")
                if code == 404 and self.command == "GET" and path in R.RICH_ROUTES:
                    return self._send(*R.handle_rich_route(path, query, rich))
                return super()._json(obj, code, extra)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Wired)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def get(path: str, cookie: str = "", host: str = "127.0.0.1"):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=20)
            c.request("GET", path, headers={"Host": host, **({"Cookie": cookie} if cookie else {})})
            r = c.getresponse()
            body = r.read().decode()
            c.close()
            return r, body
        url = f"/fragment/diff?project=demo&sha={self.sha}"
        self.assertEqual(get(url)[0].status, 401, "nothing without the PIN")
        token, err = pk.gate.sign_in("plum-rain-42")
        self.assertTrue(token, err)
        cookie = f"{pocket.COOKIE}={token}"
        self.assertEqual(get(url, cookie, "evil.example")[0].status, 403)
        r, body = get(url, cookie)
        self.assertEqual(r.status, 200)
        self.assertIn("a.py", body)
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(json.loads(get("/api/proposals?status=NEW", cookie)[1])["matching"], 3)


class T6_Assets(unittest.TestCase):
    def test_the_look_uses_pockets_own_colours_and_nothing_from_outside(self) -> None:
        for name in set(re.findall(r"var\((--[a-z]+)\)", R.POCKET_RICH_CSS)):
            self.assertIn(name + ":", pocket.APP_CSS)
        self.assertEqual(R.POCKET_RICH_CSS.count("{"), R.POCKET_RICH_CSS.count("}"))
        for asset in (R.POCKET_RICH_CSS, R.POCKET_RICH_JS):
            self.assertNotRegex(asset, r"https?://|@import|url\(")

    def test_every_class_in_the_html_has_a_rule(self) -> None:
        d = R.normalize_proposals(ROWS + [prop(9, rationale="w " * 400, owner_note="n")], "NEW")
        pages = [R.render_proposals_html(d), R.render_proposals_html(R.normalize_proposals(ROWS)),
                 R.render_vitals_panel_html(R.sparkline_data(R.VitalsHistory(), [], NOW))]
        used = {c for p in pages for _, k, v in Audit(p).attrs if k == "class" for c in v.split() if c.startswith("rx-")}
        self.assertEqual({c for c in used if f".{c}" not in R.POCKET_RICH_CSS} - {"rx-prps", "rx-vitals"}, set())

    def test_the_script_is_valid_beside_pockets(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as d:
            js = os.path.join(d, "app.js")
            with open(js, "w") as f:
                f.write(pocket.APP_JS + R.POCKET_RICH_JS)
            r = subprocess.run([node, "--check", js], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_personal_data(self) -> None:
        words = hygiene._identity_words() + hygiene._private_words() + hygiene._load_refuse_entries()
        for rel in OURS:
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                text = f.read()
            low = text.lower()
            self.assertEqual([i for i, w in enumerate(words) if w in low], [], f"{rel} has a private word (by position)")
            self.assertIsNone(hygiene.HOME_USER_RE.search(text), rel)
            self.assertIsNone(hygiene.CGNAT_RE.search(text), rel)
            self.assertFalse([m for m in hygiene.EMAIL_RE.finditer(text) if m.group(1).lower() in hygiene.WEBMAIL_DOMAINS], rel)


if __name__ == "__main__":
    unittest.main()
