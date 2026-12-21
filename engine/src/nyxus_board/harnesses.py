"""Thin adapters between agent programs and the write gate.

Each agent program ("harness") sends its hooks a different JSON shape and
expects a different answer. This module turns what a harness sends into the
one shape the gate understands (Claude Code's: `session_id`, `cwd`,
`tool_name`, `tool_input`), and turns the gate's answer back into what that
harness expects. It holds no rules: the decision is the same for everyone.

Shapes recorded on this machine, 2026-12-19:
  antigravity  agy 1.6.1        live run: camelCase, `toolCall.name/args`, JSON reply on stdout
  codex        codex-cli 0.156  live run: Claude-shaped, `apply_patch` carries a patch text
  gemini       gemini-cli 0.74  from its bundled docs (it cannot sign in on this machine)
  grok         grok 1.0.106     from its bundled docs (it is not signed in on this machine)
"""

from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any, Mapping

CLAUDE, ANTIGRAVITY, CODEX, GEMINI, GROK = "claude-code", "antigravity", "codex", "gemini", "grok"
HARNESSES = (CLAUDE, ANTIGRAVITY, CODEX, GEMINI, GROK)
_ALIASES = {"claude": CLAUDE, "claude-code": CLAUDE, "agy": ANTIGRAVITY, "antigravity": ANTIGRAVITY,
            "antigravity-cli": ANTIGRAVITY, "codex": CODEX, "codex-cli": CODEX, "gemini": GEMINI,
            "gemini-cli": GEMINI, "grok": GROK}
# A harness whose one process can host several conversations: a process is
# then not proof of which conversation is calling.
ONE_SESSION_PER_PROCESS = (CLAUDE,)

FILES_TOOL = "Files"   # the gate's own tool name for "these paths are written, those are deleted"


def canonical(name: Any) -> str | None:
    return _ALIASES.get(str(name or "").strip().lower())


def from_comm(comm: Any) -> str | None:
    """The harness a process name belongs to (`agy`, `codex`, `grok`, `claude`)."""
    return _ALIASES.get(str(comm or "").strip().lower())


def detect(payload: Mapping[str, Any], env: Mapping[str, str] | None = None) -> str:
    """Which harness sent this hook input, when the command line did not say.

    Grok runs the hooks in `~/.claude/settings.json` itself, with the command
    exactly as written there, so it has to be told apart by what it sends.
    """
    env = os.environ if env is None else env
    if env.get("GROK_HOOK_EVENT") or ("hookEventName" in payload and "sessionId" in payload):
        return GROK
    if "conversationId" in payload and ("toolCall" in payload or "workspacePaths" in payload
                                        or "rootConversationId" in payload):
        return ANTIGRAVITY
    event = str(payload.get("hook_event_name") or "")
    if event in ("BeforeTool", "AfterTool", "BeforeAgent", "AfterAgent", "BeforeModel", "AfterModel"):
        return GEMINI
    if "turn_id" in payload or payload.get("tool_name") == "apply_patch":
        return CODEX
    return CLAUDE


# ── codex: apply_patch ───────────────────────────────────────────────
_PATCH_LINE = re.compile(r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+?)\s*$")


def parse_patch(text: str) -> tuple[list[str], list[str]]:
    """(paths written, paths deleted) by an `apply_patch` patch text."""
    writes: list[str] = []
    deletes: list[str] = []
    last_update: str | None = None
    for line in str(text or "").splitlines():
        m = _PATCH_LINE.match(line)
        if not m:
            continue
        kind, path = m.group(1), m.group(2)
        if kind == "Add File":
            writes.append(path)
            last_update = None
        elif kind == "Update File":
            writes.append(path)
            last_update = path
        elif kind == "Delete File":
            deletes.append(path)
            last_update = None
        elif kind == "Move to":
            writes.append(path)
            if last_update:
                deletes.append(last_update)
            last_update = None
    return writes, deletes


# ── antigravity: tools are recognised by shape ───────────────────────
_AGY_WRITE = re.compile(r"^(write|edit|create|delete|remove|rename|move|replace|multi_?edit|multi_?replace|apply"
                        r"|notebook_edit|insert|append|patch|overwrite)", re.I)
_AGY_DELETE = re.compile(r"^(delete|remove)", re.I)
_AGY_MOVE = re.compile(r"^(rename|move)", re.I)
_PATH_KEY = re.compile(r"(path|file|directory|folder|notebook)$|^(source|destination|src|dst|dest)$", re.I)
_DEST_KEY = re.compile(r"(new|dest|destination|dst|target|to)", re.I)


def _agy_paths(name: str, args: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    found = [(k, v) for k, v in args.items() if isinstance(v, str) and v.strip() and _PATH_KEY.search(str(k))]
    if _AGY_DELETE.match(name):
        return [], [v for _k, v in found]
    if _AGY_MOVE.match(name):
        dest = [v for k, v in found if _DEST_KEY.search(str(k))]
        src = [v for k, v in found if not _DEST_KEY.search(str(k))]
        if not dest:            # argument names we do not know: every path is both
            return [v for _k, v in found], [v for _k, v in found]
        return dest, src
    return [v for _k, v in found], []


def _join(cwd: str, sub: Any) -> str:
    if isinstance(sub, str) and sub.strip():
        return sub if os.path.isabs(sub) else os.path.join(cwd, sub)
    return cwd


def _command_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return shlex.join(str(x) for x in value)
    return str(value or "")


def _files(paths: list[str], deleted: list[str]) -> tuple[str, dict[str, Any]]:
    if len(paths) == 1 and not deleted:
        return "Write", {"file_path": paths[0]}
    return FILES_TOOL, {"paths": paths, "deleted_paths": deleted}


def normalize(harness: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """The hook input in the gate's own shape. Unknown tools keep their name,
    which the gate does not hold."""
    h = canonical(harness) or CLAUDE
    p = dict(payload) if isinstance(payload, Mapping) else {}
    out: dict[str, Any] = {"harness": h}

    if h == ANTIGRAVITY:
        tc = p.get("toolCall") if isinstance(p.get("toolCall"), Mapping) else {}
        args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
        name = str(tc.get("name") or "")
        roots = p.get("workspacePaths") if isinstance(p.get("workspacePaths"), list) else []
        cwd = str(p.get("cwd") or (roots[0] if roots else "") or "")
        conv, root = p.get("conversationId"), p.get("rootConversationId")
        out.update(session_id=root or conv, cwd=cwd, hook_event_name=p.get("hookEventName"),
                   model=p.get("modelName"), tool_name=name, tool_input={})
        if conv and root and conv != root:
            out["agent_id"] = conv            # a sub-conversation is judged as its root session
        if isinstance(args.get("CommandLine"), str):
            out["tool_name"] = "Bash"
            out["tool_input"] = {"command": args["CommandLine"]}
            out["cwd"] = _join(cwd, args.get("Cwd"))
        elif _AGY_WRITE.match(name):
            paths, deleted = _agy_paths(name, args)
            if paths or deleted:
                out["tool_name"], out["tool_input"] = _files(paths, deleted)
        return _drop_none(out)

    # The other four send Claude's snake_case names (Grok sends both spellings).
    ti = p.get("tool_input") if isinstance(p.get("tool_input"), Mapping) else (
        p.get("toolInput") if isinstance(p.get("toolInput"), Mapping) else {})
    name = str(p.get("tool_name") or p.get("toolName") or "")
    cwd = str(p.get("cwd") or "")
    event = str(p.get("hook_event_name") or "")
    out.update(session_id=p.get("session_id") or p.get("sessionId"), cwd=cwd, hook_event_name=event,
               model=p.get("model") if isinstance(p.get("model"), str) else None, source=p.get("source"),
               permission_mode=p.get("permission_mode") or p.get("permissionMode"),
               agent_id=p.get("agent_id"), agent_type=p.get("agent_type") or p.get("subagentType"),
               tool_name=name, tool_input=dict(ti))

    if h == CODEX:
        if name == "apply_patch":
            paths, deleted = parse_patch(_command_text(ti.get("command") or ti.get("patch") or ti.get("input")))
            out["tool_name"], out["tool_input"] = _files(paths, deleted)
        elif name in ("Bash", "exec_command", "shell", "local_shell", "unified_exec"):
            out["tool_name"] = "Bash"
            out["tool_input"] = {"command": _command_text(ti.get("command") or ti.get("cmd"))}
            out["cwd"] = _join(cwd, ti.get("workdir") or ti.get("cwd"))
    elif h == GEMINI:
        if event == "BeforeTool":
            out["hook_event_name"] = "PreToolUse"
        if name == "run_shell_command":
            out["tool_name"] = "Bash"
            out["tool_input"] = {"command": _command_text(ti.get("command"))}
            out["cwd"] = _join(cwd, ti.get("dir_path") or ti.get("directory"))
        elif name in ("write_file", "replace", "edit"):
            out["tool_name"] = "Write"
            out["tool_input"] = {"file_path": ti.get("file_path") or ti.get("path")}
    elif h == GROK:
        if name in ("run_terminal_command", "Shell", "Bash"):
            out["tool_name"] = "Bash"
            out["tool_input"] = {"command": _command_text(ti.get("command"))}
            out["cwd"] = _join(cwd, ti.get("cwd"))
        elif name in ("search_replace", "write", "hashline_edit", "StrReplace", "Write", "Edit", "MultiEdit",
                      "EditNotebook", "NotebookEdit"):
            out["tool_name"] = "Write"
            out["tool_input"] = {"file_path": (ti.get("file_path") or ti.get("path") or ti.get("target_file")
                                               or ti.get("target_notebook") or ti.get("notebook_path"))}

    # A patch handed to the shell (`apply_patch <<'EOF' …`) names its files in
    # the heredoc, which the shell analysis leaves out: add them.
    if h != CLAUDE and out["tool_name"] == "Bash" and "*** Begin Patch" in str(out["tool_input"].get("command")):
        paths, deleted = parse_patch(out["tool_input"]["command"])
        out["tool_input"]["paths"], out["tool_input"]["deleted_paths"] = paths, deleted
    return _drop_none(out)


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


# ── answers ──────────────────────────────────────────────────────────
def render_check(harness: str, code: int, message: str) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) that tells this harness the decision."""
    h = canonical(harness) or CLAUDE
    denied = code == 2
    if h == ANTIGRAVITY:
        # Antigravity reads a JSON object on stdout and ignores the exit code.
        return 0, json.dumps({"decision": "deny", "reason": message} if denied else {}), ""
    if not denied:
        return 0, "", ""
    if h == GROK:
        message = " ".join(str(message).split())   # Grok shows the model only stderr's first line
    return 2, "", str(message)


def render_session_start(harness: str, brief: str) -> str:
    """What to print so the brief reaches the agent's context."""
    h = canonical(harness) or CLAUDE
    if h == CLAUDE:
        return brief
    if h == ANTIGRAVITY:
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": brief}}]} if brief else {})
    if not brief:
        return ""
    if h == GROK:
        # Grok reads only `systemMessage` here, and shows it to the person, not the model.
        return json.dumps({"systemMessage": brief})
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brief}})


# ── configuration blocks ─────────────────────────────────────────────
def hook_config(harness: str, bin_path: str, *, enforce: bool) -> dict[str, Any]:
    """Where the gate is wired in for one harness, and the block to put there."""
    h = canonical(harness)
    if h is None:
        raise ValueError(f"unknown harness {harness!r}; known: {', '.join(HARNESSES)}")
    flag = "" if h == CLAUDE else f" --harness {h}"
    start, check, end = (f"{bin_path} session-start{flag}", f"{bin_path} check{flag}", f"{bin_path} session-end{flag}")

    if h == CLAUDE:
        chk: dict[str, Any] = {"type": "command", "command": check, "timeout": 5}
        if enforce:
            chk["onFailure"] = "block"
        return {"harness": h, "file": "~/.claude/settings.json", "merge": "add the three events under \"hooks\"",
                "fails": "closed when enforcing (onFailure: block)" if enforce else "open",
                "config": {"hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": start, "timeout": 10}]}],
                    "PreToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash", "hooks": [chk]}],
                    "SessionEnd": [{"hooks": [{"type": "command", "command": end, "timeout": 5}]}]}}}

    if h == ANTIGRAVITY:
        return {"harness": h, "file": "~/.gemini/config/hooks.json",
                "merge": "add the \"nyx-board-gate\" entry beside any others",
                "fails": "open (Antigravity lets a call through when a user hook crashes or times out)",
                "notes": ["SessionStart does not fire when a conversation is resumed; the PreInvocation entry "
                          "signs such a conversation in on its first turn.",
                          "The matcher is * because Antigravity's file tools are recognised by shape, not by a list."],
                "config": {"nyx-board-gate": {
                    "SessionStart": [{"type": "command", "command": start, "timeout": 10}],
                    "PreInvocation": [{"type": "command", "command": start + " --if-new", "timeout": 10}],
                    "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": check, "timeout": 5}]}]}}}

    if h == CODEX:
        return {"harness": h, "file": "~/.codex/hooks.json", "merge": "add the three events under \"hooks\"",
                "fails": "open (Codex lets a call through when a hook crashes or times out)",
                "notes": ["Codex runs a new or changed hook only after it is trusted once: run /hooks in Codex."],
                "config": {"hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": start, "timeout": 10}]}],
                    "PreToolUse": [{"matcher": "Bash|apply_patch",
                                    "hooks": [{"type": "command", "command": check, "timeout": 5}]}],
                    "SessionEnd": [{"hooks": [{"type": "command", "command": end, "timeout": 3}]}]}}}

    if h == GEMINI:
        return {"harness": h, "file": "~/.gemini/settings.json", "merge": "add the three events under \"hooks\"",
                "fails": "open (Gemini CLI continues with a warning when a hook fails)",
                "notes": ["Written from Gemini CLI's own documentation; not run here, because the Gemini CLI "
                          "cannot sign in on this machine.", "Timeouts are in milliseconds."],
                "config": {"hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "name": "nyx-board-sign-in", "command": start,
                                                 "timeout": 10000}]}],
                    "BeforeTool": [{"matcher": "run_shell_command|write_file|replace",
                                    "hooks": [{"type": "command", "name": "nyx-board-gate", "command": check,
                                               "timeout": 5000}]}],
                    "SessionEnd": [{"hooks": [{"type": "command", "name": "nyx-board-sign-out", "command": end,
                                               "timeout": 5000}]}]}}}

    chk = {"type": "command", "command": check, "timeout": 5}
    if enforce:
        chk["failClosed"] = True
    return {"harness": h, "file": "~/.grok/hooks/nyx-board-gate.json",
            "merge": "a file of its own; needed only if Grok's Claude compatibility is switched off",
            "fails": "closed when enforcing (failClosed)" if enforce else "open",
            "notes": ["Grok already runs the hooks in ~/.claude/settings.json, and the gate recognises it there. "
                      "Do not install both: the check would run twice.",
                      "Written from Grok's own documentation; not run here, because Grok is not signed in for "
                      "headless runs on this machine.",
                      "Grok shows a session-start message to the person, not the model: the model learns a rule "
                      "when a call is refused."],
            "config": {"hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": start, "timeout": 10}]}],
                "PreToolUse": [{"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit", "hooks": [chk]}],
                "SessionEnd": [{"hooks": [{"type": "command", "command": end, "timeout": 5}]}]}}}


__all__ = ["ANTIGRAVITY", "CLAUDE", "CODEX", "FILES_TOOL", "GEMINI", "GROK", "HARNESSES", "ONE_SESSION_PER_PROCESS",
           "canonical", "detect", "from_comm", "hook_config", "normalize", "parse_patch", "render_check",
           "render_session_start"]
