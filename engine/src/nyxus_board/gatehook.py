"""Hook entrypoint for agent harnesses:
`nyx-board-gate <check|session-start|session-end> [--harness NAME] [--if-new]`.

An agent program runs this before every edit and shell command, so it is
kept light: it imports only the gate logic and the socket client, and it
answers from the cached map without touching the daemon whenever nothing
governed is involved.

The decision is made in Claude Code's terms (exit 0 lets the call through,
exit 2 refuses it with the reason on stderr); `harnesses.py` translates
what each other program sends and expects. `--harness` names the program;
without it the input's shape decides.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any

from .client import ControlPlaneClient
from .config import BoardConfig, resolve_config
from .errors import BoardError, TransportError
from .harnesses import CLAUDE, canonical, detect, hook_config, normalize, render_check, render_session_start
from .writegate import (
    FILE_TOOLS,
    GATED_TOOLS,
    GateMap,
    decide_offline,
    needs_board,
    resolve_path,
)
from .writegate_engine import all_touches

CHECK_TIMEOUT_SECONDS = 3.0


def map_path(cfg: BoardConfig) -> str:
    return str(cfg.db_path.parent / "gate-map.json")


def load_map(cfg: BoardConfig) -> GateMap | None:
    try:
        with open(map_path(cfg), encoding="utf-8") as f:
            return GateMap(json.load(f))
    except (OSError, ValueError):
        return None


def _log_error(cfg: BoardConfig, text: str) -> None:
    try:
        with open(cfg.db_path.parent / "gate-errors.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def slim_hook(hook: dict[str, Any]) -> dict[str, Any]:
    """Only what the decision needs: never ship file contents to the daemon."""
    ti = hook.get("tool_input") if isinstance(hook.get("tool_input"), dict) else {}
    keep: dict[str, Any] = {k: ti[k] for k in ("file_path", "notebook_path", "path", "command")
                            if isinstance(ti.get(k), str)}
    for k in ("paths", "deleted_paths"):
        if isinstance(ti.get(k), list):
            keep[k] = [x for x in ti[k] if isinstance(x, str)]
    out = {k: hook.get(k) for k in ("session_id", "cwd", "tool_name", "hook_event_name", "permission_mode",
                                    "agent_id", "agent_type", "source", "harness") if hook.get(k) is not None}
    if isinstance(hook.get("model"), str):
        out["model"] = hook["model"]
    out["tool_input"] = keep
    return out


def prepare(raw: str, harness: str | None = None, env: Any = None) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """(harness, the hook input in the gate's shape, the input as sent)."""
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    name = canonical(harness) or detect(payload, env)
    return name, normalize(name, payload), payload


def run_check(raw: str, cfg: BoardConfig, *, harness: str | None = None, env: Any = None) -> tuple[int, str]:
    """Decide one pre-tool call. Returns (2, reason) to refuse, (0, "") to allow."""
    return check_hook(prepare(raw, harness, env)[1], cfg)


def check_hook(hook: dict[str, Any], cfg: BoardConfig) -> tuple[int, str]:
    if hook.get("tool_name") not in GATED_TOOLS:
        return 0, ""
    gmap = load_map(cfg)
    touches = None
    if gmap is not None:
        if gmap.gate_off(datetime.now(timezone.utc)):
            return 0, ""
        touches = all_touches(hook, gmap)
        if not needs_board(touches, gmap):
            return 0, ""  # nothing governed is involved: no need to ask the board

    client = ControlPlaneClient(cfg, client_kind="hook", timeout_seconds=CHECK_TIMEOUT_SECONDS)
    try:
        res = client.call("gate_check", {"hook": slim_hook(hook)})
    except BoardError as exc:
        why = ("the board is unreachable" if isinstance(exc, TransportError)
               else f"the board could not answer ({exc.code})")
        if gmap is None or touches is None:
            # Nothing is known to be governed, so nothing is held.
            _log_error(cfg, f"check: {why}; no gate map, allowed: {exc.message}")
            return 0, ""
        d = decide_offline(touches, gmap, why)
        if d.action == "deny" and d.mode == "enforce":
            return 2, d.reason
        if d.action == "deny":
            _log_error(cfg, f"check (observe): would deny {d.rule} {d.path}: {why}")
        return 0, ""
    if isinstance(res, dict) and res.get("action") == "deny":
        return 2, str(res.get("reason") or "Denied by the Nyxus board write gate.")
    return 0, ""


def run_session_start(raw: str, cfg: BoardConfig, *, cwd: str | None = None, harness: str | None = None,
                      if_new: bool = False, env: Any = None) -> tuple[int, str]:
    """Sign the session in and return the short brief, for the harness to put
    in the agent's context.

    `if_new` is for a hook that runs on every turn (Antigravity's
    PreInvocation, which is how a resumed conversation gets signed in): the
    brief is returned only the first time the board sees the session."""
    _name, hook, payload = prepare(raw, harness, env)
    if if_new and payload.get("invocationNum"):
        return 0, ""   # a later model call of the same turn: nothing to do
    hook = slim_hook(hook)
    if not hook.get("cwd"):
        hook["cwd"] = cwd or os.getcwd()
    client = ControlPlaneClient(cfg, client_kind="hook", timeout_seconds=8.0)
    try:
        res = client.call("session_start", {"hook": hook})
        if if_new and not (res.get("created") or res.get("revived")):
            return 0, ""
        return 0, str(res.get("brief") or "")
    except BoardError as exc:
        if if_new:
            _log_error(cfg, f"session-start (if-new): {exc.message}")
            return 0, ""
        gmap = load_map(cfg)
        root = gmap.locate(resolve_path(str(hook["cwd"]), "/")) if gmap is not None else None
        lines = [f"NYXUS BOARD: could not sign this session in ({exc.message})."]
        if root is not None and root.tier != "free":
            lines.append(f"This folder belongs to project {root.project_id} ({root.tier}). "
                         + ("Writes inside it will be refused until the board is back: "
                            if root.mode == "enforce" else "The house rules still apply: ")
                         + "run `nyx-board daemon start`, then `nyx-board session start`.")
        _log_error(cfg, f"session-start: {exc.message}")
        return 0, "\n".join(lines)


def run_session_end(raw: str, cfg: BoardConfig, *, harness: str | None = None, env: Any = None) -> tuple[int, str]:
    name, hook, _payload = prepare(raw, harness, env)
    try:
        ControlPlaneClient(cfg, client_kind="hook", timeout_seconds=CHECK_TIMEOUT_SECONDS).call(
            "session_end", {"harness_session_id": hook.get("session_id"), "harness": name})
    except BoardError:
        pass
    return 0, ""


def hooks_settings(bin_path: str, *, enforce: bool, harness: str = CLAUDE) -> dict[str, Any]:
    """The block that wires the gate into one agent program.

    While observing, a hook that fails must not block work, so Claude Code's
    `onFailure` is left at its default (the call proceeds). Once enforcing, a
    failed or hung hook blocks the call instead (Claude Code 2.1.295 and
    later). Antigravity, Codex and Gemini CLI have no such switch.
    """
    return hook_config(harness, bin_path, enforce=enforce)["config"]


USAGE = ("usage: nyx-board-gate <check|session-start|session-end> [--harness NAME] [--if-new]"
         "   (hook input on stdin)\n")


def _parse_args(argv: list[str]) -> tuple[str, str | None, bool] | None:
    cmd, harness, if_new, i = "", None, False, 0
    while i < len(argv):
        a = argv[i]
        if a == "--harness" and i + 1 < len(argv):
            harness, i = argv[i + 1], i + 1
        elif a.startswith("--harness="):
            harness = a.split("=", 1)[1]
        elif a == "--if-new":
            if_new = True
        elif not cmd and not a.startswith("-"):
            cmd = a
        else:
            return None
        i += 1
    if cmd not in ("check", "session-start", "session-end") or (harness is not None and canonical(harness) is None):
        return None
    return cmd, harness, if_new


def main(argv: list[str] | None = None) -> int:
    parsed = _parse_args(list(sys.argv[1:] if argv is None else argv))
    if parsed is None:
        sys.stderr.write(USAGE)
        return 64
    cmd, harness, if_new = parsed
    # A check never starts the daemon: a board that is down is an answer.
    cfg = resolve_config(auto_start_daemon=False if cmd != "session-start" else None)
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    name = canonical(harness) or CLAUDE
    try:
        name, hook, _payload = prepare(raw, harness)
        if cmd == "check":
            code, out, err = render_check(name, *check_hook(hook, cfg))
        elif cmd == "session-start":
            _code, brief = run_session_start(raw, cfg, harness=name, if_new=if_new)
            code, out, err = 0, render_session_start(name, brief), ""
        else:
            run_session_end(raw, cfg, harness=name)
            code, out, err = 0, "", ""
    except Exception as exc:  # the hook itself broke: hold only if the gate is enforcing
        _log_error(cfg, f"{cmd}: internal error: {type(exc).__name__}: {exc}")
        code, out, err = 0, "", ""
        if cmd == "check":
            gmap = load_map(cfg)
            if gmap is not None and gmap.strictest_mode() == "enforce":
                code, out, err = render_check(name, 2, "Denied: the board's write gate hit an internal error "
                                              f"({type(exc).__name__}). Tell the Owner; see gate-errors.log.")
            else:
                code, out, err = render_check(name, 0, "")
    if out:
        sys.stdout.write(out.rstrip() + "\n")
    if err:
        sys.stderr.write(err.rstrip() + "\n")
    return code


__all__ = ["FILE_TOOLS", "check_hook", "hooks_settings", "load_map", "main", "prepare", "run_check",
           "run_session_start", "run_session_end"]

if __name__ == "__main__":
    raise SystemExit(main())
