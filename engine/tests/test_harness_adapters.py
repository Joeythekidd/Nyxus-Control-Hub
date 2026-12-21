"""Adapters for agent programs other than Claude Code: Antigravity, Codex, Gemini CLI, Grok.

The Antigravity and Codex inputs below are the shapes those programs sent
on this machine on 2026-12-19 (paths shortened). The Gemini CLI and Grok
inputs follow their bundled documentation."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from nyxus_board import harnesses as H
from nyxus_board import writegate as W
from nyxus_board.config import resolve_config
from nyxus_board.engine import ControlPlaneEngine
from nyxus_board.gatehook import _parse_args, prepare, run_check, run_session_start, slim_hook

from test_writegate import CLI_BIN, GATE_BIN, GateBase, make_repo


# ── what each program sends ──────────────────────────────────────────
def agy(name: str | None = None, args: dict | None = None, *, cwd: str = "/w", conv: str = "c-1",
        root: str | None = None, event: str = "PreToolUse", **extra) -> dict:
    p = {"artifactDirectoryPath": "/srv/agent/.gemini/antigravity-cli/brain/" + conv, "conversationId": conv,
         "cwd": cwd, "hookEventName": event, "lastUserInput": "please DENYME nothing", "modelName": "gemini-4-neon",
         "rootConversationId": root or conv, "transcriptPath": "/t.jsonl", "workspacePaths": [cwd], **extra}
    if name:
        p.update(stepIdx=3, toolCall={"args": args or {}, "id": "call_1", "name": name})
    return p


def codex(name: str | None = None, tool_input: dict | None = None, *, cwd: str = "/w", sid: str = "x-1",
          event: str = "PreToolUse", **extra) -> dict:
    p = {"session_id": sid, "transcript_path": None, "cwd": cwd, "hook_event_name": event, "model": "gpt-5.6",
         "permission_mode": "bypassPermissions", **extra}
    if name:
        p.update(turn_id="t-1", tool_name=name, tool_input=tool_input or {}, tool_use_id="exec-1")
    return p


def gemini(name: str | None = None, tool_input: dict | None = None, *, cwd: str = "/w", sid: str = "g-1",
           event: str = "BeforeTool", **extra) -> dict:
    p = {"session_id": sid, "transcript_path": "/t.json", "cwd": cwd, "hook_event_name": event,
         "timestamp": "2026-12-19T20:00:00Z", **extra}
    if name:
        p.update(tool_name=name, tool_input=tool_input or {})
    return p


def grok(name: str | None = None, tool_input: dict | None = None, *, cwd: str = "/w", sid: str = "k-1",
         event: str = "PreToolUse", aliases: bool = True, **extra) -> dict:
    snake = {"PreToolUse": "pre_tool_use", "SessionStart": "session_start", "SessionEnd": "session_end"}[event]
    p = {"hookEventName": snake, "hook_event_name": event, "sessionId": sid, "cwd": cwd, "workspaceRoot": cwd,
         "permissionMode": "default", "timestamp": "2026-12-19T20:00:00Z", **extra}
    if name:
        p.update(toolName=name, toolInput=tool_input or {}, toolUseId="u-1", toolInputTruncated=False)
    if aliases:
        p.update(session_id=sid, permission_mode="default")
        if name:
            p.update(tool_name=name, tool_input=tool_input or {}, tool_use_id="u-1")
    return p


PATCH = """*** Begin Patch
*** Add File: /w/src/new.py
+x
*** Update File: src/old.py
@@
-a
+b
*** Update File: src/from.py
*** Move to: src/to.py
*** Delete File: src/gone.py
*** End Patch"""


class DetectAndNormalizeTests(unittest.TestCase):
    def test_each_program_is_told_apart_by_what_it_sends(self) -> None:
        none: dict[str, str] = {}
        self.assertEqual(H.detect(agy("write_file", {"Path": "/w/a"}), none), H.ANTIGRAVITY)
        self.assertEqual(H.detect(agy(event="SessionStart"), none), H.ANTIGRAVITY)
        self.assertEqual(H.detect(codex("Bash", {"command": "ls"}), none), H.CODEX)
        self.assertEqual(H.detect(codex("apply_patch", {"command": PATCH}), none), H.CODEX)
        self.assertEqual(H.detect(gemini("write_file", {"file_path": "a"}), none), H.GEMINI)
        self.assertEqual(H.detect(grok("run_terminal_command", {"command": "ls"}, aliases=False), none), H.GROK)
        self.assertEqual(H.detect(grok(event="SessionStart"), none), H.GROK)
        claude = {"session_id": "s", "cwd": "/w", "hook_event_name": "PreToolUse", "tool_name": "Write",
                  "tool_input": {"file_path": "a"}, "permission_mode": "auto", "tool_use_id": "t"}
        self.assertEqual(H.detect(claude, none), H.CLAUDE)
        # Grok runs ~/.claude/settings.json hooks as written there: its environment gives it away.
        self.assertEqual(H.detect(claude, {"GROK_HOOK_EVENT": "pre_tool_use"}), H.GROK)
        self.assertEqual(H.detect({}, none), H.CLAUDE)
        for alias, want in (("agy", H.ANTIGRAVITY), ("Claude", H.CLAUDE), ("codex-cli", H.CODEX), ("nope", None)):
            self.assertEqual(H.canonical(alias), want)
        self.assertEqual((H.from_comm("agy"), H.from_comm("codex"), H.from_comm("bash")), (H.ANTIGRAVITY, H.CODEX, None))

    def test_antigravity_tools(self) -> None:
        n = H.normalize("agy", agy("run_command", {"CommandLine": "echo hi > b.txt", "WaitMsBeforeAsync": 5000,
                                                   "toolSummary": "Write hello"}))
        self.assertEqual((n["harness"], n["session_id"], n["cwd"], n["tool_name"], n["tool_input"], n["model"]),
                         ("antigravity", "c-1", "/w", "Bash", {"command": "echo hi > b.txt"}, "gemini-4-neon"))
        self.assertEqual(H.normalize("agy", agy("run_command", {"CommandLine": "ls", "Cwd": "sub"}))["cwd"], "/w/sub")
        n = H.normalize("agy", agy("write_file", {"Content": "/etc/passwd is only text", "Path": "/w/a.txt"}))
        self.assertEqual((n["tool_name"], n["tool_input"]), ("Write", {"file_path": "/w/a.txt"}))
        # edit_file's Target is the text to replace, not a file
        n = H.normalize("agy", agy("edit_file", {"Path": "/w/a.txt", "Replacement": "y", "Target": "/w/other.txt"}))
        self.assertEqual((n["tool_name"], n["tool_input"]), ("Write", {"file_path": "/w/a.txt"}))
        n = H.normalize("agy", agy("delete_file", {"Path": "/w/a.txt"}))
        self.assertEqual((n["tool_name"], n["tool_input"]), ("Files", {"paths": [], "deleted_paths": ["/w/a.txt"]}))
        n = H.normalize("agy", agy("rename_file", {"Path": "/w/a.txt", "NewPath": "/w/b.txt"}))
        self.assertEqual(n["tool_input"], {"paths": ["/w/b.txt"], "deleted_paths": ["/w/a.txt"]})
        n = H.normalize("agy", agy("move_file", {"File": "/w/a.txt", "Folder": "/w/d"}))
        self.assertEqual(n["tool_input"], {"paths": ["/w/a.txt", "/w/d"], "deleted_paths": ["/w/a.txt", "/w/d"]})
        n = H.normalize("agy", agy("multi_replace_file_content", {"TargetFile": "/w/c.py", "ReplacementChunks": []}))
        self.assertEqual((n["tool_name"], n["tool_input"]), ("Write", {"file_path": "/w/c.py"}))
        for read in ("view_file", "list_dir", "grep_search", "read_url_content", "find_by_name"):
            n = H.normalize("agy", agy(read, {"AbsolutePath": "/w/a.txt", "Path": "/w"}))
            self.assertNotIn(n["tool_name"], W.GATED_TOOLS, read)
        # a sub-conversation is judged as the session that started it
        n = H.normalize("agy", agy("write_file", {"Path": "/w/a"}, conv="child-9", root="c-1"))
        self.assertEqual((n["session_id"], n["agent_id"]), ("c-1", "child-9"))
        n = H.normalize("agy", agy(event="SessionStart"))
        self.assertEqual((n["session_id"], n["cwd"], n["hook_event_name"]), ("c-1", "/w", "SessionStart"))

    def test_codex_tools_and_patches(self) -> None:
        n = H.normalize("codex", codex("Bash", {"command": "echo hello > b.txt"}))
        self.assertEqual((n["harness"], n["session_id"], n["tool_name"], n["tool_input"]),
                         ("codex", "x-1", "Bash", {"command": "echo hello > b.txt"}))
        n = H.normalize("codex", codex("apply_patch", {"command": "*** Begin Patch\n*** Add File: /w/a.txt\n+x\n"
                                                                  "*** End Patch"}))
        self.assertEqual((n["tool_name"], n["tool_input"]), ("Write", {"file_path": "/w/a.txt"}))
        n = H.normalize("codex", codex("apply_patch", {"command": PATCH}))
        self.assertEqual(n["tool_name"], "Files")
        self.assertEqual(n["tool_input"], {"paths": ["/w/src/new.py", "src/old.py", "src/from.py", "src/to.py"],
                                           "deleted_paths": ["src/from.py", "src/gone.py"]})
        # the same patch handed to the shell is still seen
        n = H.normalize("codex", codex("Bash", {"command": "apply_patch <<'EOF'\n" + PATCH + "\nEOF"}))
        self.assertEqual((n["tool_name"], n["tool_input"]["deleted_paths"]), ("Bash", ["src/from.py", "src/gone.py"]))
        self.assertEqual(H.normalize("codex", codex("exec_command", {"cmd": ["git", "push", "origin", "a b"]}))
                         ["tool_input"], {"command": "git push origin 'a b'"})
        self.assertNotIn(H.normalize("codex", codex("update_plan", {"plan": []}))["tool_name"], W.GATED_TOOLS)
        self.assertEqual(H.parse_patch("not a patch"), ([], []))

    def test_gemini_cli_tools(self) -> None:
        n = H.normalize("gemini", gemini("run_shell_command", {"command": "make", "dir_path": "pkg"}))
        self.assertEqual((n["tool_name"], n["tool_input"], n["cwd"], n["hook_event_name"]),
                         ("Bash", {"command": "make"}, "/w/pkg", "PreToolUse"))
        for tool in ("write_file", "replace"):
            n = H.normalize("gemini", gemini(tool, {"file_path": "src/a.py", "content": "c", "old_string": "o"}))
            self.assertEqual((n["tool_name"], n["tool_input"]), ("Write", {"file_path": "src/a.py"}), tool)
        self.assertNotIn(H.normalize("gemini", gemini("read_file", {"file_path": "a"}))["tool_name"], W.GATED_TOOLS)
        self.assertEqual(H.normalize("gemini", gemini(event="SessionStart", source="resume"))["source"], "resume")

    def test_grok_tools_in_both_spellings(self) -> None:
        for aliases in (True, False):
            n = H.normalize("grok", grok("run_terminal_command", {"command": "npm test", "cwd": "/w/app"},
                                         aliases=aliases))
            self.assertEqual((n["session_id"], n["tool_name"], n["tool_input"], n["cwd"]),
                             ("k-1", "Bash", {"command": "npm test"}, "/w/app"), aliases)
        cases = (("search_replace", {"file_path": "a.py", "old_string": "x"}, "a.py"),
                 ("write", {"file_path": "b.py", "content": "x"}, "b.py"),
                 ("hashline_edit", {"file_path": "c.py"}, "c.py"),
                 ("StrReplace", {"path": "d.py"}, "d.py"), ("Write", {"path": "e.py", "contents": "x"}, "e.py"),
                 ("EditNotebook", {"target_notebook": "n.ipynb"}, "n.ipynb"))
        for tool, ti, want in cases:
            n = H.normalize("grok", grok(tool, ti))
            self.assertEqual((n["tool_name"], n["tool_input"]), ("Write", {"file_path": want}), tool)
        self.assertNotIn(H.normalize("grok", grok("read_file", {"file_path": "a"}))["tool_name"], W.GATED_TOOLS)
        self.assertEqual(H.normalize("grok", grok("write", {"file_path": "a"}, subagentType="explore"))["agent_type"],
                         "explore")

    def test_claude_code_input_passes_through_unchanged(self) -> None:
        raw = {"session_id": "s", "cwd": "/w", "hook_event_name": "PreToolUse", "tool_name": "NotebookEdit",
               "tool_input": {"notebook_path": "n.ipynb", "new_source": "x"}, "agent_id": "a1"}
        name, hook, payload = prepare(json.dumps(raw), None, {})
        self.assertEqual(name, "claude-code")
        self.assertEqual({k: hook[k] for k in raw}, raw)
        self.assertEqual(payload, raw)
        self.assertEqual(prepare("not json", None, {})[0], "claude-code")

    def test_file_contents_and_prompts_never_reach_the_board(self) -> None:
        slim = slim_hook(H.normalize("agy", agy("write_file", {"Path": "/w/a", "Content": "SECRET" * 99})))
        self.assertEqual(slim["tool_input"], {"file_path": "/w/a"})
        self.assertNotIn("SECRET", json.dumps(slim))
        self.assertNotIn("DENYME", json.dumps(slim))       # lastUserInput is dropped
        slim = slim_hook(H.normalize("codex", codex("apply_patch", {"command": PATCH + "\n+SECRET"})))
        self.assertEqual(sorted(slim["tool_input"]), ["deleted_paths", "paths"])
        self.assertEqual(slim["harness"], "codex")


class AnswerTests(unittest.TestCase):
    def test_a_refusal_in_each_programs_own_terms(self) -> None:
        msg = "Denied: a.txt is in the main checkout.\nWork in your worktree."
        for h in ("claude-code", "codex", "gemini"):
            self.assertEqual(H.render_check(h, 2, msg), (2, "", msg), h)
            self.assertEqual(H.render_check(h, 0, ""), (0, "", ""), h)
        # Antigravity: always exit 0, the decision is a JSON object on stdout
        code, out, err = H.render_check("antigravity", 2, msg)
        self.assertEqual((code, err, json.loads(out)), (0, "", {"decision": "deny", "reason": msg}))
        self.assertEqual(H.render_check("antigravity", 0, ""), (0, "{}", ""))
        # Grok gives the model only the first line of stderr
        code, out, err = H.render_check("grok", 2, msg)
        self.assertEqual((code, out, err), (2, "", "Denied: a.txt is in the main checkout. Work in your worktree."))

    def test_the_brief_in_each_programs_own_terms(self) -> None:
        brief = "NYXUS BOARD · signed in as S-0001\n 1 Rule one"
        self.assertEqual(H.render_session_start("claude-code", brief), brief)
        self.assertEqual(json.loads(H.render_session_start("antigravity", brief)),
                         {"injectSteps": [{"systemMessage": {"systemMessage": brief}}]})
        self.assertEqual(H.render_session_start("antigravity", ""), "{}")
        for h in ("codex", "gemini"):
            self.assertEqual(json.loads(H.render_session_start(h, brief)),
                             {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brief}})
            self.assertEqual(H.render_session_start(h, ""), "")
        self.assertEqual(json.loads(H.render_session_start("grok", brief)), {"systemMessage": brief})

    def test_config_blocks(self) -> None:
        b = "/opt/nyx-board-gate"
        a = H.hook_config("agy", b, enforce=True)
        entry = a["config"]["nyx-board-gate"]
        self.assertEqual(a["file"], "~/.gemini/config/hooks.json")
        self.assertEqual(entry["SessionStart"], [{"type": "command", "timeout": 10,
                                                  "command": f"{b} session-start --harness antigravity"}])
        self.assertEqual(entry["PreInvocation"][0]["command"], f"{b} session-start --harness antigravity --if-new")
        self.assertEqual(entry["PreToolUse"], [{"matcher": "*", "hooks": [
            {"type": "command", "command": f"{b} check --harness antigravity", "timeout": 5}]}])
        self.assertTrue(a["fails"].startswith("open"))

        c = H.hook_config("codex", b, enforce=True)["config"]["hooks"]
        self.assertEqual(c["PreToolUse"][0]["matcher"], "Bash|apply_patch")
        self.assertEqual(c["PreToolUse"][0]["hooks"][0]["command"], f"{b} check --harness codex")
        self.assertEqual(sorted(c), ["PreToolUse", "SessionEnd", "SessionStart"])

        g = H.hook_config("gemini", b, enforce=False)["config"]["hooks"]
        self.assertEqual(g["BeforeTool"][0]["matcher"], "run_shell_command|write_file|replace")
        self.assertEqual(g["BeforeTool"][0]["hooks"][0]["timeout"], 5000)      # milliseconds
        self.assertNotIn("PreToolUse", g)

        k_obs = H.hook_config("grok", b, enforce=False)
        k_enf = H.hook_config("grok", b, enforce=True)
        self.assertNotIn("failClosed", k_obs["config"]["hooks"]["PreToolUse"][0]["hooks"][0])
        self.assertIs(k_enf["config"]["hooks"]["PreToolUse"][0]["hooks"][0]["failClosed"], True)
        self.assertIn("~/.claude/settings.json", " ".join(k_enf["notes"]))

        cl = H.hook_config("claude", b, enforce=True)["config"]["hooks"]
        self.assertEqual(cl["PreToolUse"][0]["hooks"][0], {"type": "command", "command": f"{b} check", "timeout": 5,
                                                           "onFailure": "block"})
        with self.assertRaises(ValueError):
            H.hook_config("emacs", b, enforce=False)
        for h in H.HARNESSES:
            json.dumps(H.hook_config(h, b, enforce=True))

    def test_command_line(self) -> None:
        self.assertEqual(_parse_args(["check"]), ("check", None, False))
        self.assertEqual(_parse_args(["check", "--harness", "agy"]), ("check", "agy", False))
        self.assertEqual(_parse_args(["session-start", "--harness=codex", "--if-new"]), ("session-start", "codex", True))
        for bad in (["check", "--harness", "emacs"], ["frobnicate"], [], ["check", "--what"], ["check", "--harness"]):
            self.assertIsNone(_parse_args(bad), bad)


# ── through the engine: the same rules for every program ─────────────
class OtherHarnessRulesTests(GateBase):
    def setUp(self) -> None:
        super().setUp()
        for harness_pid, cli_pid, comm in ((84, 104, "agy"), (85, 105, "codex"), (86, 106, "grok")):
            self.proc.spawn(harness_pid, 1, comm)
            self.proc.spawn(cli_pid, harness_pid, "python3")
        self.sign_in("H", 100)
        self.engine.claim_head(project_id="app", agent_id="head-1", model="gemini-4-neon", caller_pid=100)
        self.task = self.engine.create_task(project_id="app", title="Feature", description="Build it",
                                            reality_evidence="Checked: src/x.py does not exist yet.",
                                            agent_id="head-1")
        self.tk = self.engine.issue_ticket(task_id=self.task["id"], role="builder", worktree_path=str(self.wt_a),
                                           head_agent_id="head-1", allowed_write_globs=["src/**"])

    # As the generated configs do, the program is named on the command line (`--harness`).
    def start(self, harness: str, payload: dict, cli_pid: int) -> dict:
        _name, hook, _ = prepare(json.dumps(payload), harness, {})
        return self.engine.session_start(hook=slim_hook(hook), caller_pid=cli_pid)

    def check(self, harness: str, payload: dict, cli_pid: int | None = None) -> dict:
        _name, hook, _ = prepare(json.dumps(payload), harness, {})
        return self.engine.gate_check(hook=slim_hook(hook), caller_pid=cli_pid)

    def take(self, cli_pid: int) -> None:
        self.engine.take_ticket(ticket_id=self.tk["id"], agent_id="builder-1", model="claude-3-7-sonnet",
                                caller_pid=cli_pid)

    def test_antigravity_builder(self) -> None:
        a, r = str(self.wt_a), str(self.repo)
        self.assertDenied(self.check("agy", agy("write_file", {"Path": f"{a}/src/x.py", "Content": "x"}, cwd=a)),
                          "NOT_SIGNED_IN")
        res = self.start("agy", agy(event="SessionStart", cwd=a), 104)
        self.assertEqual((res["session"]["harness"], res["project_id"], res["created"]), ("antigravity", "app", True))
        self.assertIn("signed in as", res["brief"])
        self.take(104)
        self.assertAllowed(self.check("agy", agy("write_file", {"Path": f"{a}/src/x.py", "Content": "x"}, cwd=a)))
        self.assertAllowed(self.check("agy", agy("edit_file", {"Path": f"{a}/src/x.py", "Target": "x", "Replacement": "y"},
                                          cwd=a)))
        self.assertDenied(self.check("agy", agy("write_file", {"Path": f"{a}/docs/x.md", "Content": "x"}, cwd=a)), "LOCK")
        self.assertDenied(self.check("agy", agy("write_file", {"Path": f"{r}/README.md", "Content": "x"}, cwd=a)),
                          "MAIN_CHECKOUT")
        # Inside its own ticket a builder may remove a working file (Rule 5 is applied to the commit);
        # anywhere else a deletion is judged like any other change.
        self.assertAllowed(self.check("agy", agy("delete_file", {"Path": f"{a}/src/x.py"}, cwd=a)))
        self.assertDenied(self.check("agy", agy("delete_file", {"Path": f"{a}/docs/x.md"}, cwd=a)), "LOCK")
        self.assertDenied(self.check("agy", agy("delete_file", {"Path": f"{r}/README.md"}, cwd=a)), "MAIN_CHECKOUT")
        self.assertDenied(self.check("agy", agy("rename_file", {"Path": f"{a}/src/x.py", "NewPath": f"{r}/x.py"},
                                                cwd=a)), "MAIN_CHECKOUT")
        self.assertDenied(self.check("agy", agy("write_file", {"Path": str(self.settings), "Content": "{}"}, cwd=a)),
                          "PROTECTED")
        self.assertAllowed(self.check("agy", agy("run_command", {"CommandLine": "git add -A && git commit -m work"}, cwd=a)))
        self.assertDenied(self.check("agy", agy("run_command", {"CommandLine": "git push origin tk-a"}, cwd=a)), "PUSH")
        self.assertDenied(self.check("agy", agy("run_command", {"CommandLine": "sudo pacman -Syu"}, cwd=a)), "ROOT")
        self.assertDenied(self.check("agy", agy("run_command", {"CommandLine": "echo x > notes.txt", "Cwd": r}, cwd=a)),
                          "MAIN_CHECKOUT")
        self.assertAllowed(self.check("agy", agy("view_file", {"AbsolutePath": f"{r}/README.md"}, cwd=a)))
        self.assertAllowed(self.check("agy", agy("write_file", {"Path": str(self.free / "n.txt"), "Content": "x"}, cwd=a)))
        # a sub-conversation of the same session is the same builder
        self.assertAllowed(self.check("agy", agy("write_file", {"Path": f"{a}/src/sub.py"}, cwd=a, conv="kid", root="c-1")))
        events = self.engine.list_gate_events(project_id="app")
        self.assertIn("antigravity", json.dumps(self.engine.list_sessions()))
        self.assertTrue(all(e["event_type"] == "GATE_DENY" for e in events))

    def test_codex_builder_and_patches(self) -> None:
        a = str(self.wt_a)
        res = self.start("codex", codex(event="SessionStart", cwd=a, source="startup"), 105)
        self.assertEqual((res["session"]["harness"], res["session"]["model"]), ("codex", "gpt-5.6"))
        self.take(105)
        add = "*** Begin Patch\n*** Add File: {}\n+x\n*** End Patch"
        self.assertAllowed(self.check("codex", codex("apply_patch", {"command": add.format(f"{a}/src/n.py")}, cwd=a)))
        self.assertAllowed(self.check("codex", codex("apply_patch", {"command": add.format("src/rel.py")}, cwd=a)))
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": add.format("docs/n.md")}, cwd=a)), "LOCK")
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": add.format(f"{self.repo}/n.py")}, cwd=a)),
                          "MAIN_CHECKOUT")
        two = ("*** Begin Patch\n*** Update File: src/ok.py\n@@\n-a\n+b\n*** Update File: docs/sneaky.md\n@@\n-a\n+b\n"
               "*** End Patch")
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": two}, cwd=a)), "LOCK")
        gone = "*** Begin Patch\n*** Delete File: {}\n*** End Patch"
        self.assertAllowed(self.check("codex", codex("apply_patch", {"command": gone.format("src/n.py")}, cwd=a)))
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": gone.format("docs/n.md")}, cwd=a)),
                          "LOCK")
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": gone.format(f"{self.repo}/README.md")},
                                                    cwd=a)), "MAIN_CHECKOUT")
        moved = "*** Begin Patch\n*** Update File: src/n.py\n*** Move to: ../b/src/n.py\n*** End Patch"
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": moved}, cwd=a)), "OUT_OF_SCOPE")
        heredoc = "apply_patch <<'EOF'\n" + add.format(f"{self.repo}/n.py") + "\nEOF"
        self.assertDenied(self.check("codex", codex("Bash", {"command": heredoc}, cwd=a)), "MAIN_CHECKOUT")
        self.assertAllowed(self.check("codex", codex("Bash", {"command": "python3 -m pytest -q"}, cwd=a)))
        self.assertDenied(self.check("codex", codex("Bash", {"command": "git commit --no-verify -m x"}, cwd=a)), "HOOK_BYPASS")
        self.assertDenied(self.check("codex", codex("Bash", {"command": "codex exec --disable hooks 'do it'"}, cwd=a)),
                          "HOOK_BYPASS")
        self.assertDenied(self.check("codex", codex("Bash", {"command": "codex exec -c features.hooks=false x"}, cwd=a)),
                          "HOOK_BYPASS")
        self.assertAllowed(self.check("codex", codex("Bash", {"command": "codex exec --dangerously-bypass-hook-trust x"},
                                            cwd=a)))

    def test_gemini_and_grok_inputs_reach_the_same_rules(self) -> None:
        r = str(self.repo)
        self.assertDenied(self.check("gemini", gemini("write_file", {"file_path": "README.md", "content": "x"}, cwd=r)),
                          "NOT_SIGNED_IN")
        self.start("gemini", gemini(event="SessionStart", cwd=r, source="startup"), 103)
        self.assertDenied(self.check("gemini", gemini("replace", {"file_path": "README.md"}, cwd=r)), "MAIN_CHECKOUT")
        self.assertDenied(self.check("gemini", gemini("run_shell_command", {"command": "rm README.md", "dir_path": r},
                                            cwd=str(self.free))), "MAIN_CHECKOUT")
        self.assertAllowed(self.check("gemini", gemini("run_shell_command", {"command": "git status"}, cwd=r)))
        self.assertAllowed(self.check("gemini", gemini("write_file", {"file_path": str(self.state / "scratch" / "g.md")},
                                             cwd=r)))
        self.start("grok", grok(event="SessionStart", cwd=r), 106)
        self.assertDenied(self.check("grok", grok("search_replace", {"file_path": "README.md"}, cwd=r)), "MAIN_CHECKOUT")
        self.assertDenied(self.check("grok", grok("run_terminal_command", {"command": "sudo id"}, cwd=r, aliases=False)),
                          "ROOT")
        self.assertAllowed(self.check("grok", grok("read_file", {"file_path": "README.md"}, cwd=r)))
        kinds = {s["harness"] for s in self.engine.list_sessions()}
        self.assertEqual(kinds, {"claude-code", "gemini", "grok"})

    def test_the_same_conversation_id_under_two_programs_is_two_sessions(self) -> None:
        a = str(self.wt_a)
        one = self.start("agy", agy(event="SessionStart", cwd=a, conv="same-id"), 104)
        two = self.start("codex", codex(event="SessionStart", cwd=a, sid="same-id"), 105)
        self.assertNotEqual(one["session"]["id"], two["session"]["id"])
        self.take(104)
        self.assertAllowed(self.check("agy", agy("write_file", {"Path": f"{a}/src/x.py"}, cwd=a, conv="same-id")))
        self.assertDenied(self.check("codex", codex("apply_patch", {"command": "*** Add File: src/x.py\n+x"}, cwd=a,
                                           sid="same-id")), "NO_TICKET")

    def test_a_second_conversation_in_one_program_never_inherits_a_ticket(self) -> None:
        a = str(self.wt_a)
        self.start("agy", agy(event="SessionStart", cwd=a, conv="first"), 104)
        self.take(104)
        w = {"Path": f"{a}/src/x.py", "Content": "x"}
        self.assertAllowed(self.check("agy", agy("write_file", w, cwd=a, conv="first"), 104))
        # unsigned second conversation, same process: not taken for the first
        self.assertDenied(self.check("agy", agy("write_file", w, cwd=a, conv="second"), 104), "NOT_SIGNED_IN")
        res = self.start("agy", agy(event="SessionStart", cwd=a, conv="second"), 104)
        self.assertTrue(res["created"])
        self.assertEqual(res["session"]["tickets"], [])
        self.assertDenied(self.check("agy", agy("write_file", w, cwd=a, conv="second"), 104), "NO_TICKET")
        self.assertAllowed(self.check("agy", agy("write_file", w, cwd=a, conv="first"), 104))
        # with two conversations on one process, the process alone no longer says who is asking
        self.engine.heartbeat_ticket(ticket_id=self.tk["id"], agent_id="builder-1", caller_pid=104)
        self.assertAllowed(self.check("agy", agy("write_file", w, cwd=a, conv="first"), 104))
        self.assertDenied(self.check("agy", agy("write_file", w, cwd=a, conv="second"), 104), "NO_TICKET")
        # Claude Code is one conversation per program: /clear keeps the session
        self.sign_in("N", 103)
        again = self.sign_in("N-after-clear", 103)
        self.assertFalse(again["created"])

    def test_a_resumed_conversation_signs_in_once(self) -> None:
        a = str(self.wt_a)
        first = self.start("agy", agy(event="PreInvocation", cwd=a, conv="resumed", invocationNum=0), 104)
        again = self.start("agy", agy(event="PreInvocation", cwd=a, conv="resumed", invocationNum=0), 104)
        self.assertEqual((first["created"], again["created"], again["revived"]), (True, False, False))
        self.assertEqual(first["session"]["id"], again["session"]["id"])
        # the program exits; the conversation is resumed later in a new process: same session, told again
        self.proc.kill(84)
        self.proc.kill(104)
        self.assertEqual(self.engine.list_sessions(), [s for s in self.engine.list_sessions() if s["harness"] != "antigravity"])
        self.proc.spawn(94, 1, "agy")
        self.proc.spawn(114, 94, "python3")
        back = self.start("agy", agy(event="PreInvocation", cwd=a, conv="resumed", invocationNum=0), 114)
        self.assertEqual((back["created"], back["revived"], back["session"]["id"]), (False, True, first["session"]["id"]))

    def test_sign_in_typed_by_hand_takes_the_programs_name_and_then_its_conversation(self) -> None:
        a = str(self.wt_a)
        res = self.engine.session_start(cwd=a, caller_pid=104)            # `nyx-board session start` inside agy
        self.assertEqual((res["session"]["harness"], res["session"]["harness_session_id"]), ("antigravity", None))
        self.take(104)
        w = agy("write_file", {"Path": f"{a}/src/x.py"}, cwd=a, conv="conv-7")
        self.assertAllowed(self.check("agy", w, 104))                             # the first hook names the conversation
        later = self.start("agy", agy(event="PreInvocation", cwd=a, conv="conv-7"), 104)
        self.assertEqual((later["created"], later["session"]["id"]), (False, res["session"]["id"]))
        self.assertAllowed(self.check("agy", w))
        self.assertEqual(self.engine.session_start(cwd=a, caller_pid=105)["session"]["harness"], "codex")
        self.assertTrue(self.engine.session_end(harness_session_id="conv-7", harness="agy")["ended"])


class OfflineAdapterTests(GateBase):
    def cfg(self):
        return resolve_config(home_dir=str(self.ctrl), auto_start_daemon=False)

    def test_board_down_holds_governed_for_every_program(self) -> None:
        r, f = str(self.repo), str(self.free)
        for payload in (agy("write_file", {"Path": f"{r}/a.txt"}, cwd=r),
                        codex("apply_patch", {"command": "*** Add File: a.txt\n+x"}, cwd=r),
                        gemini("write_file", {"file_path": "a.txt"}, cwd=r),
                        grok("write", {"file_path": "a.txt"}, cwd=r)):
            code, msg = run_check(json.dumps(payload), self.cfg(), env={})
            self.assertEqual(code, 2, payload)
            self.assertIn("unreachable", msg)
        for payload in (agy("write_file", {"Path": f"{f}/a.txt"}, cwd=f),
                        codex("apply_patch", {"command": "*** Add File: a.txt\n+x"}, cwd=f),
                        agy("view_file", {"AbsolutePath": f"{r}/README.md"}, cwd=r),
                        gemini("run_shell_command", {"command": "git status"}, cwd=r)):
            self.assertEqual(run_check(json.dumps(payload), self.cfg(), env={}), (0, ""), payload)

    def test_if_new_is_silent_when_there_is_nothing_to_say(self) -> None:
        later_call = agy(event="PreInvocation", cwd=str(self.repo), invocationNum=2)
        self.assertEqual(run_session_start(json.dumps(later_call), self.cfg(), harness="agy", if_new=True), (0, ""))
        first_call = agy(event="PreInvocation", cwd=str(self.repo), invocationNum=0)   # board is down
        self.assertEqual(run_session_start(json.dumps(first_call), self.cfg(), harness="agy", if_new=True), (0, ""))
        code, text = run_session_start(json.dumps(agy(event="SessionStart", cwd=str(self.repo))), self.cfg(),
                                       harness="agy")
        self.assertIn("could not sign this session in", text)


class AdapterEndToEndTests(unittest.TestCase):
    """The real launcher and a real daemon, fed each program's own input."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.ctrl = self.base / "ctrl"
        self.repo = self.base / "repo"
        make_repo(self.repo, {})
        self.free = self.base / "elsewhere"
        self.free.mkdir()
        eng = ControlPlaneEngine(self.ctrl / "board.db")
        eng.create_project(project_id="app", name="App", repo_path=str(self.repo), state_dir=str(self.base / "state"))
        eng.set_gate_policy(project_id="app", mode="enforce", owner_tty=True)
        eng.close()
        self.env = {**os.environ, "NYX_BOARD_HOME": str(self.ctrl)}
        for k in ("NYX_BOARD_DB", "NYX_BOARD_SOCKET", "NYX_BOARD_PID", "NYX_BOARD_NO_AUTOSTART", "GROK_HOOK_EVENT"):
            self.env.pop(k, None)

    def tearDown(self) -> None:
        subprocess.run([CLI_BIN, "daemon", "stop"], env=self.env, capture_output=True, text=True, timeout=10)
        self.tmp.cleanup()

    def gate(self, *args: str, payload: dict, env: dict | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([GATE_BIN, *args], env={**self.env, **(env or {})}, input=json.dumps(payload),
                              capture_output=True, text=True, timeout=20)

    def test_antigravity(self) -> None:
        r, f = str(self.repo), str(self.free)
        start = self.gate("session-start", "--harness", "antigravity", payload=agy(event="SessionStart", cwd=r))
        self.assertEqual(start.returncode, 0, start.stderr)
        steps = json.loads(start.stdout)["injectSteps"]
        brief = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("signed in as S-0001", brief)
        self.assertIn("write gate: enforce", brief)
        self.assertLessEqual(len(brief), W.BRIEF_LIMIT)
        # first model call of a later turn: already signed in, so an empty object
        pre = self.gate("session-start", "--harness", "antigravity", "--if-new",
                        payload=agy(event="PreInvocation", cwd=r, invocationNum=0))
        self.assertEqual((pre.returncode, pre.stdout.strip()), (0, "{}"))
        # a resumed conversation the board has not seen: signed in on its first turn
        resumed = self.gate("session-start", "--harness", "antigravity", "--if-new",
                            payload=agy(event="PreInvocation", cwd=r, conv="c-resumed"))
        self.assertIn("signed in as S-0002", json.loads(resumed.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])

        deny = self.gate("check", "--harness", "antigravity",
                         payload=agy("write_file", {"Path": f"{r}/a.txt", "Content": "x"}, cwd=r))
        self.assertEqual((deny.returncode, deny.stderr), (0, ""))
        answer = json.loads(deny.stdout)
        self.assertEqual(answer["decision"], "deny")
        self.assertTrue(answer["reason"].startswith("Denied:"), answer)
        self.assertEqual(sorted(answer), ["decision", "reason"])          # Antigravity rejects unknown keys
        ok = self.gate("check", "--harness", "antigravity",
                       payload=agy("write_file", {"Path": f"{f}/a.txt", "Content": "x"}, cwd=f))
        self.assertEqual((ok.returncode, ok.stdout.strip()), (0, "{}"))
        cmd = self.gate("check", "--harness", "antigravity",
                        payload=agy("run_command", {"CommandLine": "sudo id"}, cwd=r))
        self.assertIn("Rule 7", json.loads(cmd.stdout)["reason"])
        auto = self.gate("check", payload=agy("write_file", {"Path": f"{r}/a.txt"}, cwd=r))   # no --harness
        self.assertEqual(json.loads(auto.stdout)["decision"], "deny")

    def test_codex_gemini_and_grok(self) -> None:
        r, f = str(self.repo), str(self.free)
        start = self.gate("session-start", "--harness", "codex", payload=codex(event="SessionStart", cwd=r))
        ctx = json.loads(start.stdout)["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        self.assertIn("signed in as S-0001", ctx["additionalContext"])
        deny = self.gate("check", "--harness", "codex",
                         payload=codex("apply_patch", {"command": "*** Begin Patch\n*** Add File: a.txt\n+x\n"
                                                                  "*** End Patch"}, cwd=r))
        self.assertEqual((deny.returncode, deny.stdout), (2, ""))
        self.assertTrue(deny.stderr.startswith("Denied:"), deny.stderr)
        ok = self.gate("check", "--harness", "codex", payload=codex("Bash", {"command": "echo hi > a.txt"}, cwd=f))
        self.assertEqual((ok.returncode, ok.stdout, ok.stderr), (0, "", ""))
        self.assertEqual(self.gate("session-end", "--harness", "codex",
                                   payload=codex(event="SessionEnd", cwd=r, reason="other")).returncode, 0)

        g = self.gate("session-start", "--harness", "gemini", payload=gemini(event="SessionStart", cwd=r))
        self.assertIn("signed in as S-0002", json.loads(g.stdout)["hookSpecificOutput"]["additionalContext"])
        deny = self.gate("check", "--harness", "gemini",
                         payload=gemini("run_shell_command", {"command": "git commit -am x"}, cwd=r))
        self.assertEqual((deny.returncode, deny.stdout), (2, ""))        # Gemini CLI: nothing but JSON on stdout
        ok = self.gate("check", "--harness", "gemini", payload=gemini("read_file", {"file_path": "README.md"}, cwd=r))
        self.assertEqual((ok.returncode, ok.stdout, ok.stderr), (0, "", ""))

        # Grok runs the Claude settings block as written: no --harness on the command line.
        grok_env = {"GROK_HOOK_EVENT": "session_start", "GROK_SESSION_ID": "k-1"}
        k = self.gate("session-start", payload=grok(event="SessionStart", cwd=r), env=grok_env)
        self.assertIn("signed in as S-0003", json.loads(k.stdout)["systemMessage"])
        deny = self.gate("check", payload=grok("search_replace", {"file_path": "README.md"}, cwd=r, aliases=False),
                         env={"GROK_HOOK_EVENT": "pre_tool_use"})
        self.assertEqual(deny.returncode, 2)
        self.assertEqual(len(deny.stderr.strip().splitlines()), 1)
        self.assertTrue(deny.stderr.startswith("Denied:"))

        listed = subprocess.run([CLI_BIN, "--json", "session", "list"], env=self.env, capture_output=True, text=True,
                                timeout=20)
        self.assertEqual(sorted(s["harness"] for s in json.loads(listed.stdout)), ["gemini", "grok"])  # codex signed out
        log = subprocess.run([CLI_BIN, "gate", "log"], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(log.stdout.count("DENIED"), 3)

    def test_hooks_command_and_bad_harness(self) -> None:
        one = subprocess.run([CLI_BIN, "gate", "hooks", "--harness", "codex", "--bin", "/opt/g"], env=self.env,
                             capture_output=True, text=True, timeout=20)
        data = json.loads(one.stdout)
        self.assertEqual((data["harness"], data["file"]), ("codex", "~/.codex/hooks.json"))
        self.assertEqual(data["config"]["hooks"]["SessionStart"][0]["hooks"][0]["command"],
                         "/opt/g session-start --harness codex")
        every = subprocess.run([CLI_BIN, "gate", "hooks", "--harness", "all"], env=self.env, capture_output=True,
                               text=True, timeout=20)
        self.assertEqual([d["harness"] for d in json.loads(every.stdout)], list(H.HARNESSES))
        plain = subprocess.run([CLI_BIN, "gate", "hooks"], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(sorted(json.loads(plain.stdout)["hooks"]), ["PreToolUse", "SessionEnd", "SessionStart"])
        bad = self.gate("check", "--harness", "emacs", payload={})
        self.assertEqual(bad.returncode, 64)


if __name__ == "__main__":
    unittest.main()
