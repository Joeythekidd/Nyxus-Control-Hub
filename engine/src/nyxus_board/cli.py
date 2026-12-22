"""`nyx-board` CLI — plain-text (12-hour AM/PM) and --json interface over the UNIX socket daemon."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from .client import ControlPlaneClient
from .config import default_machine_name, resolve_config
from .daemon import serve_forever
from .default_locks import default_project_locks, locked_paths_file
from .engine import MAX_QUEUE_WAIT_SECONDS, PIPELINE_STATES, QUEUE_READY_STATUSES
from .errors import BoardError, OwnerTTYRequiredError, ValidationError
from .gatehook import hooks_settings, run_check, slim_hook
from .harnesses import HARNESSES, hook_config
from .hooks import (
    inspect_hooks,
    install_hooks,
    run_aw_merge,
    run_post_merge_hook,
    run_pre_commit_hook,
    run_pre_receive_hook,
)
from .reconciler import generate_systemd_user_units
from .timeutil import format_local_12h, format_remaining, parse_duration_seconds


def _is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _require_local_tty(action: str) -> None:
    if not _is_interactive_tty():
        raise OwnerTTYRequiredError(
            f"Action {action!r} requires an interactive Owner TTY (stdin & stdout must be a real terminal)."
        )


def _parse_check_specs(specs: list[str] | None, checks_json: str | None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    if checks_json:
        try:
            loaded = json.loads(checks_json)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"Invalid --checks-json: {exc}") from exc
        if not isinstance(loaded, list):
            raise ValidationError("--checks-json must decode to a JSON list.")
        checks.extend(loaded)
    for spec in specs or []:
        parts = spec.split("::", 2)
        if len(parts) < 2:
            raise ValidationError(
                f"Invalid --check format {spec!r}. Expected 'command::exit_code' or 'command::exit_code::output'."
            )
        cmd = parts[0].strip()
        try:
            code = int(parts[1].strip())
        except ValueError as exc:
            raise ValidationError(f"Check exit_code must be an integer in {spec!r}.") from exc
        output = parts[2] if len(parts) == 3 else ""
        checks.append({"command": cmd, "exit_code": code, "output": output})
    return checks


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _print_lease(lease: dict[str, Any] | None) -> None:
    if lease is None:
        print("Active Head: NONE (board open for sign-in)")
        return
    print(
        f"Active Head: {lease['agent_id']} | model={lease['model']} ({lease['model_tier']}) "
        f"| lease={lease['id']} | status={lease['status']}"
    )
    print(
        f"  Claimed:   {format_local_12h(lease['claimed_at'])}\n"
        f"  Heartbeat: {format_local_12h(lease['last_heartbeat_at'])}\n"
        f"  Expires:   {format_local_12h(lease['expires_at'])} ({format_remaining(lease['expires_at'])})"
    )


def _print_task_line(t: dict[str, Any]) -> None:
    spec = f" [SPEC:{t['specialist_tag']}]" if t.get("specialist_tag") else ""
    strikes = f" strikes={t['strike_count']}" if t.get("strike_count") else ""
    hold = " [OWNER-ESC]" if t.get("requires_owner_escalation") else ""
    lane = f" | lane={t['lane']}" if t.get("lane") else ""
    deps = f" | after {','.join(t['depends_on'])}" if t.get("depends_on") else ""
    print(
        f"{t['id']} | {t['state']:14s} | P{t['priority']} | tier={t['effective_min_tier']:8s}"
        f"{spec}{strikes}{hold}{lane}{deps} | {t['title']}"
    )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nyx-board",
        description="Nyxus Control Board CLI — standalone, model-agnostic agent control plane.",
    )
    p.add_argument("--home", help="Control-plane home directory (default ~/.nyxus/control)")
    p.add_argument("--db", help="Path to SQLite board.db")
    p.add_argument("--socket", help="Path to UNIX domain socket")
    p.add_argument("--no-autostart", action="store_true", help="Do not auto-start user daemon")
    p.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

    sub = p.add_subparsers(dest="command", required=True)

    # daemon
    d_p = sub.add_parser("daemon", help="Manage the local UNIX socket daemon")
    d_sub = d_p.add_subparsers(dest="daemon_cmd", required=True)
    d_sub.add_parser("start", help="Start the background user daemon")
    d_sub.add_parser("stop", help="Stop the running daemon cleanly over RPC")
    d_sub.add_parser("status", help="Show daemon status")
    d_serve = d_sub.add_parser("serve", help="Run daemon in foreground")
    d_serve.add_argument("--janitor-interval", type=float, default=15.0)
    d_serve.add_argument("--reconcile-interval", type=float, default=0.0)

    # project
    pr_p = sub.add_parser("project", help="Manage registered projects")
    pr_sub = pr_p.add_subparsers(dest="project_cmd", required=True)

    pr_create = pr_sub.add_parser("create", help="Register a project on the control board")
    pr_create.add_argument("project_id", help="Slug identifier (e.g. nyxus-board)")
    pr_create.add_argument("--name", required=True, help="Display name")
    pr_create.add_argument("--repo", required=True, help="Absolute or relative path to git repo")
    pr_create.add_argument("--live-repo", help="Optional separate live checkout path for 3-way sync")
    pr_create.add_argument("--live-subdir", help="Subdir in repo mapped to separate live_repo_path (e.g. quickshell)")
    pr_create.add_argument("--machine", default=None,
                           help="Target machine name (default: $NYXUS_MACHINE, else this host's hostname)")
    pr_create.add_argument("--live-branch", default="main")
    pr_create.add_argument("--ship-branch", default="main")
    pr_create.add_argument("--remote", default="origin")
    pr_create.add_argument("--remote-branch", default="main")
    pr_create.add_argument("--public-compare-mode", choices=("sha", "tree"), default="sha")
    pr_create.add_argument("--public-exclude-glob", action="append", default=[], help="Glob excluded when comparing scrubbed public tree")
    pr_create.add_argument("--require-ticket-for-commits", action="store_true", help="Refuse non-Head commits outside an active builder ticket")
    pr_create.add_argument("--restart-cmd", help="Per-project live restart command (e.g. 'systemctl --user restart my-app')")
    pr_create.add_argument("--gate-cmd", action="append", default=[], help="Required gate command (repeatable)")
    pr_create.add_argument("--health-cmd", action="append", default=[], help="Health probe command (repeatable)")
    pr_create.add_argument("--state-dir", help="Persistent project state directory")
    pr_create.add_argument("--ttl", default="20m", help="Default Head lease TTL (default 20m)")
    pr_create.add_argument("--tier", choices=("governed", "light", "free"), default="governed",
                           help="Write-gate tier (default governed)")
    pr_create.add_argument("--default-locks", action="store_true",
                           help="Also add the starter path locks (see `nyx-board locks defaults`)")

    pr_add = pr_sub.add_parser("add", help="Register a folder as a project in one step (id and name from the folder)")
    pr_add.add_argument("path", help="The project's folder (a git repo for governed/light)")
    pr_add.add_argument("--tier", choices=("governed", "light", "free"), default="governed")
    pr_add.add_argument("--id", dest="new_id", help="Project id (default: the folder name)")
    pr_add.add_argument("--name", help="Display name (default: the folder name)")
    pr_add.add_argument("--state-dir", help="Persistent project state directory")
    pr_add.add_argument("--no-hooks", action="store_true", help="Do not install the git hooks")
    pr_add.add_argument("--no-default-locks", action="store_true",
                        help="Skip the starter path locks (secrets/**, security/**, infra/**, ...; "
                             "see `nyx-board locks defaults`)")

    pr_sub.add_parser("list", help="List all projects")

    pr_show = pr_sub.add_parser("show", help="Show project configuration and active Head")
    pr_show.add_argument("project_id")

    pr_upd = pr_sub.add_parser("update", help="Update project configuration (Head or Owner TTY)")
    pr_upd.add_argument("project_id")
    pr_upd.add_argument("--agent-id", help="Active Head agent_id")
    pr_upd.add_argument("--owner", action="store_true", help="Authenticate via interactive Owner TTY")
    pr_upd.add_argument("--name")
    pr_upd.add_argument("--repo")
    pr_upd.add_argument("--live-repo")
    pr_upd.add_argument("--live-subdir")
    pr_upd.add_argument("--machine")
    pr_upd.add_argument("--live-branch")
    pr_upd.add_argument("--ship-branch")
    pr_upd.add_argument("--remote")
    pr_upd.add_argument("--remote-branch")
    pr_upd.add_argument("--public-compare-mode", choices=("sha", "tree"))
    pr_upd.add_argument("--public-exclude-glob", action="append")
    pr_upd.add_argument("--require-ticket-for-commits", action="store_true", default=None)
    pr_upd.add_argument("--no-require-ticket-for-commits", dest="require_ticket_for_commits", action="store_false")
    pr_upd.add_argument("--restart-cmd")
    pr_upd.add_argument("--gate-cmd", action="append", help="Replace gate commands (repeatable)")
    pr_upd.add_argument("--health-cmd", action="append", help="Replace health commands (repeatable)")
    pr_upd.add_argument("--state-dir")
    pr_upd.add_argument("--ttl", help="Default Head lease TTL (e.g. 20m)")

    # session (write-gate sign-in)
    se_p = sub.add_parser("session", help="Agent session sign-in for the write gate")
    se_sub = se_p.add_subparsers(dest="session_cmd", required=True)
    se_start = se_sub.add_parser("start", help="Sign this session in and print the short brief (hook input on stdin)")
    se_start.add_argument("--cwd", help="Working folder (default: from the hook input, else the current folder)")
    se_list = se_sub.add_parser("list", help="List signed-in sessions")
    se_list.add_argument("--project")
    se_list.add_argument("--all", action="store_true", help="Include ended sessions")
    se_end = se_sub.add_parser("end", help="Mark a session ended")
    se_end.add_argument("--session", help="Session id (default: the calling session)")

    # gate (write gate)
    g_p = sub.add_parser("gate", help="Write gate: check a tool call, show status, set policy")
    g_sub = g_p.add_subparsers(dest="gate_cmd", required=True)
    g_sub.add_parser("check", help="Decide one PreToolUse call (hook input on stdin; exit 2 = denied)")
    g_st = g_sub.add_parser("status", help="Tiers, modes, the Owner's gate-off, and refusals in the last 24 hours")
    g_st.add_argument("--project")
    g_log = g_sub.add_parser("log", help="Recent refusals (and would-be refusals while observing)")
    g_log.add_argument("--project")
    g_log.add_argument("--limit", type=int, default=30)
    g_mode = g_sub.add_parser("mode", help="Set a project's gate mode (Owner TTY only)")
    g_mode.add_argument("project_id")
    g_mode.add_argument("mode", choices=("off", "observe", "enforce"))
    g_tier = g_sub.add_parser("tier", help="Set a project's tier (Owner TTY only)")
    g_tier.add_argument("project_id")
    g_tier.add_argument("tier", choices=("governed", "light", "free"))
    g_roots = g_sub.add_parser("roots", help="Set a project's extra governed folders (Owner TTY only)")
    g_roots.add_argument("project_id")
    g_roots.add_argument("--root", action="append", default=[], help="Folder to govern (repeatable; none clears)")
    g_hooks = g_sub.add_parser("hooks", help="Print the block that wires the gate into an agent program "
                                             "(Claude Code unless --harness says otherwise)")
    g_hooks.add_argument("--harness", choices=(*HARNESSES, "all"),
                         help="Agent program: prints where the block goes, what happens when the hook fails, "
                              "and the block itself")
    g_hooks.add_argument("--enforce", action="store_true", help="Block when the hook itself fails (use once enforcing)")
    g_hooks.add_argument("--bin", help="Path of nyx-board-gate (default: beside this command)")

    # boot
    boot_p = sub.add_parser("boot", help="Print session boot brief (12 rules, Head, locks, pipeline)")
    boot_p.add_argument("--project", required=True)
    boot_p.add_argument("--agent-id", help="Session ID (auto-renews Head lease if active Head)")

    # claim-head / heartbeat / release-head
    ch_p = sub.add_parser("claim-head", help="Claim or renew Head lease for a project")
    ch_p.add_argument("--project", required=True)
    ch_p.add_argument("--agent-id", required=True)
    ch_p.add_argument("--model", required=True)
    ch_p.add_argument("--ttl", help="Lease TTL (default from project, 20m)")
    ch_p.add_argument(
        "--force-owner",
        action="store_true",
        help="Preempt existing Head lease (strictly interactive Owner TTY only)",
    )

    hb_p = sub.add_parser("heartbeat", help="Explicitly renew active Head lease heartbeat")
    hb_p.add_argument("--project", required=True)
    hb_p.add_argument("--agent-id", required=True)

    rh_p = sub.add_parser("release-head", help="Cleanly release/handoff the active Head lease")
    rh_p.add_argument("--project", required=True)
    rh_p.add_argument("--agent-id", required=True)
    rh_p.add_argument("--reason", default="Clean handoff")
    rh_p.add_argument("--owner", action="store_true", help="Release as interactive Owner TTY")

    # rules
    r_p = sub.add_parser("rules", help="View or manage the 12 curated house rules and project rules")
    r_sub = r_p.add_subparsers(dest="rules_cmd", required=True)
    r_list = r_sub.add_parser("list", help="List active rules")
    r_list.add_argument("--project", help="Include rules for this project")
    r_list.add_argument("--all", action="store_true", help="Include inactive rules")

    r_add = r_sub.add_parser("add", help="Add a project-specific rule (Head or Owner TTY)")
    r_add.add_argument("--project", required=True)
    r_add.add_argument("--number", type=int, required=True)
    r_add.add_argument("--category", default="policy")
    r_add.add_argument("--title", required=True)
    r_add.add_argument("--body", required=True)
    r_add.add_argument("--enforcement", choices=("hard", "policy"), default="policy")
    r_add.add_argument("--agent-id")
    r_add.add_argument("--owner", action="store_true")

    r_upd = r_sub.add_parser("update", help="Update a rule (global core rules require Owner TTY)")
    r_upd.add_argument("--scope", default="global")
    r_upd.add_argument("--number", type=int, required=True)
    r_upd.add_argument("--title")
    r_upd.add_argument("--body")
    r_upd.add_argument("--active", choices=("true", "false"))
    r_upd.add_argument("--agent-id")
    r_upd.add_argument("--owner", action="store_true")

    # models
    m_p = sub.add_parser("models", help="Inspect or configure model->tier ladder in board.db")
    m_sub = m_p.add_subparsers(dest="models_cmd", required=True)
    m_sub.add_parser("list", help="List all model->tier mappings")
    m_set = m_sub.add_parser("set", help="Add or update a model->tier mapping")
    m_set.add_argument("pattern", help="Token, glob, or exact:<name>")
    m_set.add_argument("tier", choices=("fast", "mid", "flagship"))
    m_set.add_argument("--priority", type=int, default=200)
    m_set.add_argument("--notes", default="")
    m_set.add_argument("--project", help="Project ID if authenticating as Head")
    m_set.add_argument("--agent-id", help="Head agent_id")
    m_set.add_argument("--owner", action="store_true", help="Authenticate via interactive Owner TTY")
    m_rm = m_sub.add_parser("remove", help="Remove a model->tier mapping (Owner TTY only)")
    m_rm.add_argument("pattern")
    m_res = m_sub.add_parser("resolve", help="Resolve a model name to its tier")
    m_res.add_argument("model")

    # locks
    l_p = sub.add_parser("locks", help="Manage and check hard path/project locks")
    l_sub = l_p.add_subparsers(dest="locks_cmd", required=True)
    l_list = l_sub.add_parser("list", help="List locks")
    l_list.add_argument("--project")
    l_list.add_argument("--all", action="store_true")

    l_sub.add_parser("defaults", help="Show the starter locks new projects get (built-in generic set "
                                      "plus ~/.config/nyxus-board/locked-paths.list)")
    l_add = l_sub.add_parser("add", help="Add a path/zone lock")
    l_add.add_argument("--project", help="Project ID (omit for global lock, Owner TTY only)")
    l_add.add_argument("--zone", required=True, help="Zone tag e.g. DESIGN, PERSONAL, SECRETS, SYSTEM")
    l_add.add_argument("--pattern", required=True, help="Glob or path prefix pattern")
    l_add.add_argument("--requires-flagship", action="store_true")
    l_add.add_argument("--specialist", help="Optional specialist tag e.g. fable")
    l_add.add_argument("--description", default="")
    l_add.add_argument("--agent-id", help="Active Head agent_id (for project lock)")
    l_add.add_argument("--owner", action="store_true", help="Authenticate via interactive Owner TTY")

    l_chk = l_sub.add_parser("check", help="Dry-run check paths/deletions against locks")
    l_chk.add_argument("--project", required=True)
    l_chk.add_argument("--path", action="append", default=[], help="Modified/added path (repeatable)")
    l_chk.add_argument("--delete", action="append", default=[], help="Deleted path (repeatable)")
    l_chk.add_argument("--task")
    l_chk.add_argument("--ticket")
    l_chk.add_argument("--model")
    l_chk.add_argument("--unlock-token", action="append", default=[])
    l_chk.add_argument("--agent-id")

    # owner (strictly interactive Owner TTY commands)
    o_p = sub.add_parser("owner", help="Interactive Owner TTY approvals, unlocks, and overrides")
    o_sub = o_p.add_subparsers(dest="owner_cmd", required=True)

    o_unlk = o_sub.add_parser("unlock", help="Mint a scoped Owner unlock/waiver/delete approval token")
    o_unlk.add_argument("--project", required=True)
    o_unlk.add_argument(
        "--action",
        required=True,
        choices=(
            "unlock_path",
            "approve_delete",
            "waive_stage1_3party",
            "reassign_specialist",
            "approve_system",
        ),
    )
    o_unlk.add_argument("--target", action="append", default=[], help="Path, glob, or ZONE:<NAME> (repeatable)")
    o_unlk.add_argument("--task", help="Optional task ID to bind this token to")
    o_unlk.add_argument("--reason", required=True)
    o_unlk.add_argument("--ttl", default="30m")
    o_unlk.add_argument("--single-use", action="store_true")

    o_rev = o_sub.add_parser("revoke-token", help="Revoke an unlock token")
    o_rev.add_argument("token")
    o_rev.add_argument("--reason", default="Revoked by Owner")

    o_list_tok = o_sub.add_parser("tokens", help="List unlock tokens")
    o_list_tok.add_argument("--project")
    o_list_tok.add_argument("--all", action="store_true")

    o_dis = o_sub.add_parser("disable-lock", help="Disable an active lock (Owner TTY only)")
    o_dis.add_argument("lock_id")
    o_dis.add_argument("--reason", required=True)

    o_unhold = o_sub.add_parser("unhold", help="Release an Owner-escalated or specialist HELD task")
    o_unhold.add_argument("task_id")
    o_unhold.add_argument("--note", required=True)
    o_unhold.add_argument("--specialist", help="Assign a new specialist tag")
    o_unhold.add_argument("--clear-specialist", action="store_true")
    o_unhold.add_argument("--reset-lockouts", action="store_true")

    o_goff = o_sub.add_parser("gate-off", help="Suspend the write gate for a set time (Owner TTY only)")
    o_goff.add_argument("--for", dest="duration", default="30m", help="How long (default 30m, at most 8h)")
    o_goff.add_argument("--reason", required=True)
    o_sub.add_parser("gate-on", help="End a gate-off early (Owner TTY only)")

    o_root = o_sub.add_parser("decide-root", help="Approve/reject/record staged root script (Rule 7)")
    o_root.add_argument("script_id")
    o_root.add_argument("decision", choices=("APPROVED", "APPLIED", "UNDONE", "REJECTED"))
    o_root.add_argument("--note", default="")

    # task
    t_p = sub.add_parser("task", help="Manage tasks on the board")
    t_sub = t_p.add_subparsers(dest="task_cmd", required=True)

    t_cr = t_sub.add_parser("create", help="Queue a new task (requires Rule 9 reality evidence)")
    t_cr.add_argument("--project", required=True)
    t_cr.add_argument("--title", required=True)
    t_cr.add_argument("--description", default="")
    t_cr.add_argument("--evidence", required=True, help="Rule 9: real files/git/state checked before queuing")
    t_cr.add_argument("--tier", choices=("fast", "mid", "flagship"), default="mid")
    t_cr.add_argument("--specialist", help="Optional specialist lock tag e.g. fable")
    t_cr.add_argument("--path", action="append", default=[], help="Expected target path (repeatable)")
    t_cr.add_argument("--priority", type=int, choices=(1, 2, 3), default=2)
    t_cr.add_argument("--agent-id", help="Active Head agent_id")
    t_cr.add_argument("--owner", action="store_true")
    t_cr.add_argument(
        "--depends-on",
        action="append",
        default=[],
        metavar="TASK_ID",
        help="Task that must be LANDED first (repeatable); with unmet dependencies the task starts STAGED",
    )
    t_cr.add_argument("--lane", help="Builder lane, e.g. fable, opus, codex (default: specialist tag, else opus)")

    t_dep = t_sub.add_parser(
        "depends", help="Replace a STAGED/QUEUED/HELD task's dependencies (Head or Owner TTY)"
    )
    t_dep.add_argument("task_id")
    t_dep.add_argument("--depends-on", action="append", default=[], metavar="TASK_ID",
                       help="Task that must be LANDED first (repeatable)")
    t_dep.add_argument("--clear", action="store_true", help="Remove every dependency")
    t_dep.add_argument("--agent-id", help="Active Head agent_id")
    t_dep.add_argument("--owner", action="store_true")

    t_ls = t_sub.add_parser("list", help="List tasks")
    t_ls.add_argument("--project")
    t_ls.add_argument("--state")
    t_ls.add_argument("--specialist")
    t_ls.add_argument("--agent-id")

    t_sh = t_sub.add_parser("show", help="Show full task details, tickets, and verifications")
    t_sh.add_argument("task_id")

    t_hd = t_sub.add_parser("hold", help="Hold a task")
    t_hd.add_argument("task_id")
    t_hd.add_argument("--reason", required=True)
    t_hd.add_argument("--agent-id")
    t_hd.add_argument("--owner", action="store_true")

    t_uh = t_sub.add_parser("unhold", help="Unhold a non-owner-escalated task")
    t_uh.add_argument("task_id")
    t_uh.add_argument("--note", required=True)
    t_uh.add_argument("--agent-id")
    t_uh.add_argument("--owner", action="store_true")
    t_uh.add_argument("--unlock-token", action="append", default=[])

    t_sup = t_sub.add_parser("supersede", help="Close already-done or superseded task with evidence")
    t_sup.add_argument("task_id")
    t_sup.add_argument("--evidence", required=True)
    t_sup.add_argument("--agent-id")
    t_sup.add_argument("--owner", action="store_true")

    # ticket
    tk_p = sub.add_parser("ticket", help="Issue, claim, heartbeat, and submit scoped worker tickets")
    tk_sub = tk_p.add_subparsers(dest="ticket_cmd", required=True)

    tk_iss = tk_sub.add_parser("issue", help="Head-only: issue a scoped builder or verifier ticket")
    tk_iss.add_argument("--task", required=True)
    tk_iss.add_argument("--role", choices=("builder", "verifier"), required=True)
    tk_iss.add_argument("--worktree", required=True)
    tk_iss.add_argument("--head-id", required=True)
    tk_iss.add_argument("--write-glob", action="append", default=[], help="Allowed write glob (builder)")
    tk_iss.add_argument("--read-glob", action="append", default=[], help="Allowed read glob")
    tk_iss.add_argument("--allowed-model")
    tk_iss.add_argument("--tier", choices=("fast", "mid", "flagship"))
    tk_iss.add_argument("--assign-agent")
    tk_iss.add_argument("--assign-model")
    tk_iss.add_argument("--specialist")
    tk_iss.add_argument("--branch")
    tk_iss.add_argument("--ttl", default="60m")
    tk_iss.add_argument("--waiver-token")
    tk_iss.add_argument("--unlock-token", action="append", default=[])
    tk_iss.add_argument(
        "--prestage",
        action="store_true",
        help="Verifier only: issue ahead of time (task STAGED/QUEUED/BUILDING); takeable once the build is submitted",
    )

    tk_take = tk_sub.add_parser("take", help="Worker/Verifier: claim an ISSUED ticket")
    tk_take.add_argument("ticket_id")
    tk_take.add_argument("--agent-id", required=True)
    tk_take.add_argument("--model", required=True)
    tk_take.add_argument("--specialist")
    tk_take.add_argument("--waiver-token")

    tk_hb = tk_sub.add_parser("heartbeat", help="Renew worker ticket heartbeat")
    tk_hb.add_argument("ticket_id")
    tk_hb.add_argument("--agent-id", required=True)

    tk_sb = tk_sub.add_parser("submit-build", help="Builder: submit commit for Stage 1 verification")
    tk_sb.add_argument("ticket_id")
    tk_sb.add_argument("--agent-id", required=True)
    tk_sb.add_argument("--commit", required=True)
    tk_sb.add_argument("--summary", required=True)
    tk_sb.add_argument("--path", action="append", default=[], help="Touched path (repeatable)")
    tk_sb.add_argument("--delete", action="append", default=[], help="Deleted path (repeatable)")
    tk_sb.add_argument("--unlock-token", action="append", default=[])

    tk_rev = tk_sub.add_parser("revoke", help="Revoke an open ticket (Head or Owner)")
    tk_rev.add_argument("ticket_id")
    tk_rev.add_argument("--reason", required=True)
    tk_rev.add_argument("--agent-id")
    tk_rev.add_argument("--owner", action="store_true")

    tk_ls = tk_sub.add_parser("list", help="List tickets")
    tk_ls.add_argument("--project")
    tk_ls.add_argument("--task")
    tk_ls.add_argument("--status")

    # queue (Queue Deck: lanes, dependencies, pause, pre-staged tickets, zero-stall wait)
    q_p = sub.add_parser("queue", help="Queue Deck: lanes, staged tasks, pause/resume, priority, and the zero-stall wait")
    q_sub = q_p.add_subparsers(dest="queue_cmd", required=True)

    q_show = q_sub.add_parser("show", help="Lanes (pause state, counts) and every STAGED/QUEUED/BUILDING task")
    q_show.add_argument("--project", required=True)
    q_show.add_argument("--all", action="store_true", help="Also list tasks in verification and HELD tasks")
    q_show.add_argument("--agent-id", help="Session ID (auto-renews Head lease if active Head)")

    q_pause = q_sub.add_parser("pause", help="Owner TTY only: pause a lane (it hands out nothing until resumed)")
    q_pause.add_argument("--project", required=True)
    q_pause.add_argument("--lane", required=True)
    q_pause.add_argument("--owner", action="store_true", help="Authenticate via interactive Owner TTY (always required)")
    q_pause.add_argument("--reason", default="", help="Why the lane is paused (shown to waiting agents)")

    q_resume = q_sub.add_parser("resume", help="Owner TTY only: resume a paused lane")
    q_resume.add_argument("--project", required=True)
    q_resume.add_argument("--lane", required=True)
    q_resume.add_argument("--owner", action="store_true", help="Authenticate via interactive Owner TTY (always required)")

    q_prio = q_sub.add_parser("priority", help="Bump a task's priority (Owner TTY, or the active Head)")
    q_prio.add_argument("task_id")
    q_prio.add_argument("priority", type=int, choices=(1, 2, 3), help="1 urgent, 2 normal, 3 low")
    q_prio.add_argument("--owner", action="store_true", help="Authenticate via interactive Owner TTY")
    q_prio.add_argument("--agent-id", help="Active Head agent_id (instead of --owner)")

    q_lane = q_sub.add_parser("lane", help="Move a STAGED/QUEUED/HELD task to another lane (Head or Owner TTY)")
    q_lane.add_argument("task_id")
    q_lane.add_argument("lane", help="New lane, or 'auto' to derive it again from the specialist tag")
    q_lane.add_argument("--owner", action="store_true")
    q_lane.add_argument("--agent-id", help="Active Head agent_id")

    for q_name, q_help in (
        ("next", "One look at what a lane has to do now (never waits)"),
        ("wait", "Wait until a lane has something to do; returns the instant it does (used by nyx-board-wait)"),
    ):
        q_w = q_sub.add_parser(q_name, help=q_help)
        q_w.add_argument("--project", required=True)
        q_w.add_argument("--lane", required=True, help="Builder lane (opus, fable, ...), or verifier, head, any")
        q_w.add_argument("--claim", action="store_true", help="Take the ready ticket atomically for --agent-id/--model")
        q_w.add_argument("--agent-id", help="Claiming agent (with --claim)")
        q_w.add_argument("--model", help="Claiming agent's model (with --claim)")
        q_w.add_argument("--specialist", help="Specialist tag the claiming worker declares (with --claim)")
        q_w.add_argument("--waiver-token", help="Owner waive_stage1_3party token (verifier lane, with --claim)")
        q_w.add_argument("--since", type=int, help="Event cursor from an earlier answer: only report newer wake-ups")
        if q_name == "wait":
            q_w.add_argument("--timeout", type=float, default=420.0, help="Give up after this many seconds (default 420)")

    # verdict
    v_p = sub.add_parser("verdict", help="Submit Stage 1 (independent verifier) or Stage 2 (Head) verdict")
    v_sub = v_p.add_subparsers(dest="verdict_cmd", required=True)
    v_subm = v_sub.add_parser("submit", help="Submit verification verdict with Rule 10 checks")
    v_subm.add_argument("--task", required=True)
    v_subm.add_argument("--stage", type=int, choices=(1, 2), required=True)
    v_subm.add_argument("--agent-id", required=True)
    v_subm.add_argument("--model", required=True)
    v_subm.add_argument("--verdict", choices=("PASS", "FAIL"), required=True)
    v_subm.add_argument("--commit", required=True)
    v_subm.add_argument("--summary", required=True)
    v_subm.add_argument("--ticket")
    v_subm.add_argument("--waiver-token")
    v_subm.add_argument(
        "--check",
        action="append",
        default=[],
        help="Structured check 'command::exit_code::output' (repeatable)",
    )
    v_subm.add_argument("--checks-json", help="JSON array of {command, exit_code, output}")

    # land
    land_p = sub.add_parser("land", help="Head-only: atomically mark a Stage-1+Stage-2 verified task LANDED")
    land_p.add_argument("--task", required=True)
    land_p.add_argument("--agent-id", required=True)
    land_p.add_argument("--commit", required=True)
    land_p.add_argument("--live-sha")
    land_p.add_argument("--local-sha")
    land_p.add_argument("--github-sha")
    land_p.add_argument("--check", action="append", default=[])
    land_p.add_argument("--checks-json")
    land_p.add_argument("--unlock-token", action="append", default=[])

    # post & feed
    post_p = sub.add_parser("post", help="Post a message to the unified project board feed")
    post_p.add_argument("--project", required=True)
    post_p.add_argument("--role", choices=("owner", "head", "builder", "verifier"), required=True)
    post_p.add_argument("--agent-id", required=True)
    post_p.add_argument("--model")
    post_p.add_argument("--task")
    post_p.add_argument("--channel", choices=("board", "alert", "handoff", "owner", "proposal"), default="board")
    post_p.add_argument("body")

    feed_p = sub.add_parser("feed", help="Read recent board feed messages")
    feed_p.add_argument("--project", required=True)
    feed_p.add_argument("--task")
    feed_p.add_argument("--limit", type=int, default=30)
    feed_p.add_argument("--agent-id")

    # Agent Recommendations / Proposals Inbox
    prp_p = sub.add_parser(
        "propose",
        help="Submit an out-of-scope agent recommendation/idea (PRP-xxxx) for Head review & Owner decision",
    )
    prp_p.add_argument("--project", required=True)
    prp_p.add_argument("--agent-id", required=True, help="Submitting agent ID")
    prp_p.add_argument("--model", required=True, help="Submitting agent model")
    prp_p.add_argument("--title", required=True)
    prp_p.add_argument("--rationale", required=True)
    prp_p.add_argument("--area", default="")
    prp_p.add_argument("--impact", choices=("low", "med", "high"), default="med")
    prp_p.add_argument("--task", dest="related_task_id", help="Optional related task ID")

    prps_p = sub.add_parser("proposals", help="List agent proposals/recommendations")
    prps_p.add_argument("--project", required=True)
    prps_p.add_argument(
        "--status",
        choices=("OPEN", "NEW", "HEAD_REVIEWED", "OWNER_APPROVED", "DEFERRED", "DISMISSED"),
    )
    prps_p.add_argument("--agent-id")

    rev_prp_p = sub.add_parser(
        "review-proposal",
        help="Head-only: vet a proposal and attach recommendation + note for Owner review",
    )
    rev_prp_p.add_argument("proposal_id")
    rev_prp_p.add_argument("--agent-id", required=True, help="Active Head agent ID")
    rev_prp_p.add_argument("--note", required=True, help="Head vetting note")
    rev_prp_p.add_argument(
        "--recommendation",
        choices=("bring_to_owner", "defer", "dismiss"),
        default="bring_to_owner",
    )

    dec_prp_p = sub.add_parser(
        "decide-proposal",
        help="Owner-only (real interactive TTY): approve (auto-queues task), defer, or dismiss a proposal",
    )
    dec_prp_p.add_argument("proposal_id")
    dec_prp_p.add_argument("--decision", choices=("approve", "defer", "dismiss"), required=True)
    dec_prp_p.add_argument("--note", default="", help="Optional Owner note")
    dec_prp_p.add_argument("--priority", choices=("P1", "P2", "P3", "1", "2", "3"), default="P2")
    dec_prp_p.add_argument("--tier", choices=("fast", "mid", "flagship"), default="mid")
    dec_prp_p.add_argument("--specialist", help="Optional specialist tag for promoted task")

    # alerts & events & root-script
    al_p = sub.add_parser("alerts", help="List or resolve drift/escalation alerts")
    al_sub = al_p.add_subparsers(dest="alerts_cmd", required=True)
    al_ls = al_sub.add_parser("list")
    al_ls.add_argument("--project")
    al_ls.add_argument("--status", default="OPEN")
    al_res = al_sub.add_parser("resolve")
    al_res.add_argument("alert_id")
    al_res.add_argument("--agent-id")
    al_res.add_argument("--owner", action="store_true")

    ev_p = sub.add_parser("events", help="Inspect immutable audit event log")
    ev_p.add_argument("--project")
    ev_p.add_argument("--limit", type=int, default=30)

    rs_p = sub.add_parser("root-script", help="Stage or list SHA-256-pinned reversible root scripts (Rule 7)")
    rs_sub = rs_p.add_subparsers(dest="rs_cmd", required=True)
    rs_st = rs_sub.add_parser("stage")
    rs_st.add_argument("--project", required=True)
    rs_st.add_argument("--path", required=True)
    rs_st.add_argument("--summary", required=True)
    rs_st.add_argument("--agent-id", required=True)
    rs_st.add_argument("--task")
    rs_ls = rs_sub.add_parser("list")
    rs_ls.add_argument("--project")

    # Phase 2a: render-snapshots, reconcile, install-hooks, hook, merge-guard, systemd-units
    sn_p = sub.add_parser(
        "render-snapshots",
        help="Auto-render read-only MASTER-TODO.md and SESSION-BRIEF.md from board.db",
    )
    sn_p.add_argument("--project", required=True)
    sn_p.add_argument("--out-dir", help="Override output directory (defaults to project state_dir)")

    rec_p = sub.add_parser(
        "reconcile",
        help="Run self-reconciler (3-way sync, unmerged branches, stashes, worktrees, scratch, health)",
    )
    rec_grp = rec_p.add_mutually_exclusive_group(required=True)
    rec_grp.add_argument("--project", help="Reconcile a single project")
    rec_grp.add_argument("--all", action="store_true", help="Reconcile all registered projects")
    rec_p.add_argument("--fetch", action="store_true", help="Fetch remote refs before comparing SHAs")
    rec_p.add_argument("--skip-health", action="store_true", help="Skip running project health commands")
    rec_p.add_argument("--no-snapshots", action="store_true", help="Skip rendering read-only markdown snapshots")
    rec_p.add_argument("--out-dir", help="Override snapshot output directory (single project)")
    rec_p.add_argument("--watch", help="Run continuously on interval (e.g. 3m or 180s)")

    ih_p = sub.add_parser(
        "install-hooks",
        help="Install managed pre-commit/pre-receive/post-merge hooks into a git repository",
    )
    ih_p.add_argument("repo_path", help="Path to git repository (normal or bare)")
    ih_p.add_argument("--project", help="Project ID to bind (required unless --status)")
    ih_p.add_argument(
        "--hook",
        action="append",
        choices=("pre-commit", "pre-receive", "post-merge"),
        help="Specific hook(s) to install (defaults: pre-commit+post-merge for normal, pre-receive for bare)",
    )
    ih_p.add_argument("--bin", dest="nyx_board_bin", help="Path to nyx-board executable")
    ih_p.add_argument("--status", action="store_true", help="Inspect hook status without modifying repo")

    hk_p = sub.add_parser("hook", help="Internal entrypoints invoked by installed git hooks")
    hk_sub = hk_p.add_subparsers(dest="hook_cmd", required=True)
    for hk_name in ("pre-commit", "pre-receive", "post-merge"):
        hp = hk_sub.add_parser(hk_name)
        hp.add_argument("--repo", help="Override repository path (default: current working dir)")

    mg_p = sub.add_parser(
        "merge-guard",
        help="aw-merge guard: enforce Head lease, ancestry, Stage 1+2 verification, locks, gates, and atomic land",
    )
    mg_p.add_argument("--project", required=True)
    mg_p.add_argument("--source", required=True, help="Source branch or commit SHA to merge")
    mg_p.add_argument("--agent-id", required=True, help="Active Head session agent_id")
    mg_p.add_argument("--task", help="Optional explicit task ID")
    mg_p.add_argument("--push", action="store_true", help="Push ship_branch to remote after the verified land")
    mg_p.add_argument("--no-sync-live", action="store_true", help="Skip syncing separate live branch/checkout")
    mg_p.add_argument("--dry-run", action="store_true", help="Run all checks and gates without mutating branches")
    mg_p.add_argument("--unlock-token", action="append", default=[])
    mg_mode = mg_p.add_mutually_exclusive_group()
    mg_mode.add_argument(
        "--ff-only",
        dest="merge_mode",
        action="store_const",
        const="ff-only",
        help="Fast-forward ship_branch to the verified commit (the default)",
    )
    mg_mode.add_argument(
        "--no-ff",
        dest="merge_mode",
        action="store_const",
        const="no-ff",
        help='Record a "Land T-XXXX: <title>" merge commit on ship_branch (tree = the verified tree) instead '
        "of fast-forwarding; every check is the same",
    )
    mg_p.set_defaults(merge_mode="ff-only")
    mg_p.add_argument(
        "-m",
        "--message",
        dest="merge_message",
        help='Merge commit message for --no-ff (default: "Land <task>: <task title>")',
    )

    sd_p = sub.add_parser(
        "systemd-units",
        help="Generate reviewable systemd --user unit files (never auto-installs or calls systemctl)",
    )
    sd_p.add_argument("--out-dir", required=True, help="Output directory for generated unit files")
    sd_p.add_argument("--interval", type=int, default=3, help="Reconciler interval in minutes (default 3)")
    sd_p.add_argument(
        "--scheduler",
        choices=("timer", "daemon"),
        default="timer",
        help="Use systemd timer (default, daemon --reconcile-interval 0) or daemon internal loop only",
    )

    # Phase 3: Textual live TUI dashboard (lazy import so core CLI stays 100% pure stdlib)
    ui_p = sub.add_parser("ui", help="Launch live /swarm-style Textual TUI dashboard")
    ui_p.add_argument("--project", help="Initial project ID to open")
    ui_p.add_argument("--refresh", type=float, default=2.0, help="Live refresh interval in seconds (default 2.0)")

    return p


def _starter_lock_params() -> list[dict[str, Any]]:
    return [lock.as_params() for lock in default_project_locks()]


def _call_with_owner_opt(
    client: ControlPlaneClient,
    method: str,
    params: dict[str, Any],
    *,
    as_owner: bool,
    action_label: str,
) -> Any:
    if as_owner:
        _require_local_tty(action_label)
        challenge = client.call(
            "request_owner_challenge",
            {"action": action_label},
            claim_owner_tty=True,
            client_kind_override="cli_owner_tty",
        )
        code = challenge["code"]
        sys.stderr.write(
            f"Owner TTY confirmation required for '{action_label}'. Enter code [{code}]: "
        )
        sys.stderr.flush()
        try:
            typed = sys.stdin.readline()
        except OSError as exc:
            raise OwnerTTYRequiredError(f"Unable to read Owner TTY confirmation: {exc}") from exc
        if not typed or typed.strip().upper() != code:
            raise OwnerTTYRequiredError(
                f"Owner TTY confirmation failed or cancelled for '{action_label}'."
            )
        return client.call(
            method,
            params,
            claim_owner_tty=True,
            client_kind_override="cli_owner_tty",
            owner_challenge_id=challenge["challenge_id"],
            owner_challenge_code=typed.strip().upper(),
        )
    return client.call(method, params)


def _queue_wait(client: ControlPlaneClient, params: dict[str, Any], *, timeout: float) -> Any:
    """Long-poll the daemon until the lane has something to do or `timeout` runs out.

    The daemon holds each call open (at most MAX_QUEUE_WAIT_SECONDS) and answers the
    instant a build is submitted, Stage 1 passes, or a landing unlocks a ticket; this
    loop only strings those calls together. No sleep on this side.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        slice_seconds = max(0.0, min(MAX_QUEUE_WAIT_SECONDS, deadline - time.monotonic()))
        waiter = ControlPlaneClient(
            client.config, client_kind=client.client_kind, timeout_seconds=slice_seconds + 15.0
        )
        res = waiter.call("queue_wait", {**params, "timeout_seconds": slice_seconds})
        if res["status"] in QUEUE_READY_STATUSES or time.monotonic() >= deadline:
            return res


def _dispatch(args: argparse.Namespace, client: ControlPlaneClient) -> Any:
    cmd = args.command

    if cmd == "daemon":
        if args.daemon_cmd == "start":
            return client.start_daemon()
        if args.daemon_cmd == "stop":
            return client.stop_daemon()
        if args.daemon_cmd == "status":
            if client.is_daemon_running():
                info = client.call("ping")
                return {"running": True, **info}
            return {"running": False, "socket_path": str(client.config.socket_path)}
        if args.daemon_cmd == "serve":
            serve_forever(
                client.config,
                janitor_interval_seconds=args.janitor_interval,
                reconcile_interval_seconds=args.reconcile_interval,
            )
            return {"stopped": True}

    if cmd == "project":
        if args.project_cmd == "add":
            folder = Path(args.path).expanduser().resolve()
            if not folder.is_dir():
                raise ValidationError(f"{folder} is not a folder.")
            slug = args.new_id or re.sub(r"[^a-z0-9_-]+", "-", folder.name.lower()).strip("-_") or "project"
            created = client.call(
                "create_project",
                {"project_id": slug, "name": args.name or folder.name, "repo_path": str(folder),
                 "target_machine": default_machine_name(),
                 "state_dir": args.state_dir, "tier": args.tier,
                 "default_locks": None if args.no_default_locks else _starter_lock_params()},
            )
            created["hooks"] = None
            if args.tier != "free" and not args.no_hooks and (folder / ".git").exists():
                default_bin = Path(__file__).resolve().parent.parent.parent / "bin" / "nyx-board"
                created["hooks"] = install_hooks(
                    repo_path=str(folder), project_id=created["id"], config=client.config,
                    nyx_board_bin=default_bin if default_bin.is_file() else Path(sys.argv[0]).resolve(),
                )
            return created
        if args.project_cmd == "create":
            return client.call(
                "create_project",
                {
                    "project_id": args.project_id,
                    "name": args.name,
                    "repo_path": args.repo,
                    "live_repo_path": args.live_repo,
                    "live_subdir": args.live_subdir,
                    "target_machine": args.machine or default_machine_name(),
                    "live_branch": args.live_branch,
                    "ship_branch": args.ship_branch,
                    "remote_name": args.remote,
                    "remote_branch": args.remote_branch,
                    "public_compare_mode": args.public_compare_mode,
                    "public_exclude_globs": args.public_exclude_glob,
                    "require_ticket_for_commits": bool(args.require_ticket_for_commits),
                    "live_restart_cmd": args.restart_cmd,
                    "gate_commands": args.gate_cmd,
                    "health_commands": args.health_cmd,
                    "state_dir": args.state_dir,
                    "tier": args.tier,
                    "default_head_ttl_seconds": parse_duration_seconds(args.ttl),
                    "default_locks": _starter_lock_params() if args.default_locks else None,
                },
            )
        if args.project_cmd == "list":
            return client.call("list_projects")
        if args.project_cmd == "show":
            return client.call("get_project", {"project_id": args.project_id})
        if args.project_cmd == "update":
            params: dict[str, Any] = {"project_id": args.project_id, "agent_id": args.agent_id}
            mapping = {
                "name": args.name,
                "repo_path": args.repo,
                "live_repo_path": args.live_repo,
                "live_subdir": args.live_subdir,
                "target_machine": args.machine,
                "live_branch": args.live_branch,
                "ship_branch": args.ship_branch,
                "remote_name": args.remote,
                "remote_branch": args.remote_branch,
                "public_compare_mode": args.public_compare_mode,
                "public_exclude_globs": args.public_exclude_glob,
                "require_ticket_for_commits": args.require_ticket_for_commits,
                "live_restart_cmd": args.restart_cmd,
                "gate_commands": args.gate_cmd,
                "health_commands": args.health_cmd,
                "state_dir": args.state_dir,
            }
            for k, v in mapping.items():
                if v is not None:
                    params[k] = v
            if args.ttl is not None:
                params["default_head_ttl_seconds"] = parse_duration_seconds(args.ttl)
            return _call_with_owner_opt(
                client, "update_project", params, as_owner=args.owner, action_label="project update"
            )

    if cmd == "session":
        if args.session_cmd == "start":
            raw = "" if sys.stdin.isatty() else sys.stdin.read()
            try:
                hook = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                hook = {}
            hook = slim_hook(hook if isinstance(hook, dict) else {})
            hook["cwd"] = args.cwd or hook.get("cwd") or str(Path.cwd())
            return client.call("session_start", {"hook": hook})
        if args.session_cmd == "list":
            return client.call("list_sessions", {"project_id": args.project, "active_only": not bool(args.all)})
        if args.session_cmd == "end":
            return client.call("session_end", {"session_id": args.session})

    if cmd == "gate":
        if args.gate_cmd == "check":
            code, msg = run_check("" if sys.stdin.isatty() else sys.stdin.read(), client.config)
            if msg:
                sys.stderr.write(msg.rstrip() + "\n")
            raise SystemExit(code)
        if args.gate_cmd == "status":
            return client.call("gate_status", {"project_id": args.project})
        if args.gate_cmd == "log":
            return client.call("list_gate_events", {"project_id": args.project, "limit": args.limit})
        if args.gate_cmd in ("mode", "tier", "roots"):
            params: dict[str, Any] = {"project_id": args.project_id}
            if args.gate_cmd == "mode":
                params["mode"] = args.mode
            elif args.gate_cmd == "tier":
                params["tier"] = args.tier
            else:
                params["extra_roots"] = list(args.root)
            return _call_with_owner_opt(client, "set_gate_policy", params, as_owner=True,
                                        action_label=f"gate {args.gate_cmd} {args.project_id}")
        if args.gate_cmd == "hooks":
            default_gate_bin = Path(__file__).resolve().parent.parent.parent / "bin" / "nyx-board-gate"
            gate_bin = Path(args.bin).expanduser().resolve() if args.bin else default_gate_bin
            if args.harness == "all":
                return [hook_config(h, str(gate_bin), enforce=bool(args.enforce)) for h in HARNESSES]
            if args.harness:
                return hook_config(args.harness, str(gate_bin), enforce=bool(args.enforce))
            return hooks_settings(str(gate_bin), enforce=bool(args.enforce))

    if cmd == "boot":
        return client.call("boot", {"project_id": args.project, "agent_id": args.agent_id})

    if cmd == "claim-head":
        params = {
            "project_id": args.project,
            "agent_id": args.agent_id,
            "model": args.model,
            "force_owner": bool(args.force_owner),
        }
        if args.ttl is not None:
            params["ttl_seconds"] = parse_duration_seconds(args.ttl)
        return _call_with_owner_opt(
            client,
            "claim_head",
            params,
            as_owner=bool(args.force_owner),
            action_label="claim-head --force-owner",
        )

    if cmd == "heartbeat":
        return client.call("heartbeat_head", {"project_id": args.project, "agent_id": args.agent_id})

    if cmd == "release-head":
        return _call_with_owner_opt(
            client,
            "release_head",
            {"project_id": args.project, "agent_id": args.agent_id, "reason": args.reason},
            as_owner=bool(args.owner),
            action_label="release-head --owner",
        )

    if cmd == "rules":
        if args.rules_cmd == "list":
            return client.call(
                "list_rules", {"project_id": args.project, "include_inactive": bool(args.all)}
            )
        if args.rules_cmd == "add":
            return _call_with_owner_opt(
                client,
                "add_project_rule",
                {
                    "project_id": args.project,
                    "rule_number": args.number,
                    "category": args.category,
                    "title": args.title,
                    "body": args.body,
                    "enforcement": args.enforcement,
                    "agent_id": args.agent_id,
                },
                as_owner=bool(args.owner),
                action_label="rules add --owner",
            )
        if args.rules_cmd == "update":
            as_owner = bool(args.owner or args.scope == "global")
            active_val = None if args.active is None else (args.active == "true")
            return _call_with_owner_opt(
                client,
                "update_rule",
                {
                    "scope": args.scope,
                    "rule_number": args.number,
                    "title": args.title,
                    "body": args.body,
                    "active": active_val,
                    "agent_id": args.agent_id,
                },
                as_owner=as_owner,
                action_label=f"rules update ({args.scope} #{args.number})",
            )

    if cmd == "models":
        if args.models_cmd == "list":
            return client.call("list_model_tiers")
        if args.models_cmd == "set":
            return _call_with_owner_opt(
                client,
                "set_model_tier",
                {
                    "pattern": args.pattern,
                    "tier": args.tier,
                    "priority": args.priority,
                    "notes": args.notes,
                    "project_id": args.project,
                    "agent_id": args.agent_id,
                },
                as_owner=bool(args.owner),
                action_label="models set --owner",
            )
        if args.models_cmd == "remove":
            return _call_with_owner_opt(
                client,
                "remove_model_tier",
                {"pattern": args.pattern},
                as_owner=True,
                action_label="models remove",
            )
        if args.models_cmd == "resolve":
            return client.call("resolve_model", {"model": args.model})

    if cmd == "locks":
        if args.locks_cmd == "list":
            return client.call(
                "list_locks", {"project_id": args.project, "include_inactive": bool(args.all)}
            )
        if args.locks_cmd == "defaults":
            return {
                "config_file": str(locked_paths_file()),
                "config_file_exists": locked_paths_file().is_file(),
                "locks": _starter_lock_params(),
            }
        if args.locks_cmd == "add":
            as_owner = bool(args.owner or args.project is None)
            return _call_with_owner_opt(
                client,
                "add_lock",
                {
                    "project_id": args.project,
                    "zone": args.zone,
                    "pattern": args.pattern,
                    "requires_flagship": bool(args.requires_flagship),
                    "specialist_tag": args.specialist,
                    "description": args.description,
                    "agent_id": args.agent_id,
                },
                as_owner=as_owner,
                action_label="locks add",
            )
        if args.locks_cmd == "check":
            return client.call(
                "check_locks",
                {
                    "project_id": args.project,
                    "paths": args.path,
                    "deleted_paths": args.delete,
                    "task_id": args.task,
                    "ticket_id": args.ticket,
                    "caller_model": args.model,
                    "unlock_tokens": args.unlock_token or None,
                    "agent_id": args.agent_id,
                },
            )

    if cmd == "owner":
        if args.owner_cmd == "gate-off":
            return _call_with_owner_opt(
                client, "set_gate_off",
                {"seconds": parse_duration_seconds(args.duration), "reason": args.reason},
                as_owner=True, action_label=f"owner gate-off ({args.duration})",
            )
        if args.owner_cmd == "gate-on":
            return _call_with_owner_opt(client, "clear_gate_off", {}, as_owner=True, action_label="owner gate-on")
        if args.owner_cmd == "unlock":
            return _call_with_owner_opt(
                client,
                "mint_unlock_token",
                {
                    "project_id": args.project,
                    "action_type": args.action,
                    "target_patterns": args.target,
                    "task_id": args.task,
                    "reason": args.reason,
                    "ttl_seconds": parse_duration_seconds(args.ttl),
                    "single_use": bool(args.single_use),
                },
                as_owner=True,
                action_label=f"owner unlock ({args.action})",
            )
        if args.owner_cmd == "revoke-token":
            return _call_with_owner_opt(
                client,
                "revoke_unlock_token",
                {"token": args.token, "reason": args.reason},
                as_owner=True,
                action_label="owner revoke-token",
            )
        if args.owner_cmd == "tokens":
            return client.call(
                "list_unlock_tokens",
                {"project_id": args.project, "active_only": not bool(args.all)},
            )
        if args.owner_cmd == "disable-lock":
            return _call_with_owner_opt(
                client,
                "disable_lock",
                {"lock_id": args.lock_id, "reason": args.reason},
                as_owner=True,
                action_label="owner disable-lock",
            )
        if args.owner_cmd == "unhold":
            return _call_with_owner_opt(
                client,
                "unhold_task",
                {
                    "task_id": args.task_id,
                    "note": args.note,
                    "new_specialist_tag": args.specialist,
                    "clear_specialist_tag": bool(args.clear_specialist),
                    "reset_lockouts": bool(args.reset_lockouts),
                },
                as_owner=True,
                action_label="owner unhold",
            )
        if args.owner_cmd == "decide-root":
            return _call_with_owner_opt(
                client,
                "decide_root_script",
                {"script_id": args.script_id, "decision": args.decision, "note": args.note},
                as_owner=True,
                action_label="owner decide-root",
            )

    if cmd == "task":
        if args.task_cmd == "create":
            return _call_with_owner_opt(
                client,
                "create_task",
                {
                    "project_id": args.project,
                    "title": args.title,
                    "description": args.description,
                    "reality_evidence": args.evidence,
                    "required_tier": args.tier,
                    "specialist_tag": args.specialist,
                    "target_paths": args.path,
                    "priority": args.priority,
                    "agent_id": args.agent_id,
                    "depends_on": list(args.depends_on),
                    "lane": args.lane,
                },
                as_owner=bool(args.owner),
                action_label="task create --owner",
            )
        if args.task_cmd == "depends":
            if args.clear and args.depends_on:
                raise ValidationError("Use either --clear or --depends-on, not both.")
            if not args.clear and not args.depends_on:
                raise ValidationError("Give --depends-on TASK_ID (repeatable), or --clear to remove every dependency.")
            return _call_with_owner_opt(
                client,
                "set_task_dependencies",
                {"task_id": args.task_id, "depends_on": list(args.depends_on), "agent_id": args.agent_id},
                as_owner=bool(args.owner),
                action_label=f"task depends {args.task_id} --owner",
            )
        if args.task_cmd == "list":
            return client.call(
                "list_tasks",
                {
                    "project_id": args.project,
                    "state": args.state,
                    "specialist_tag": args.specialist,
                    "agent_id": args.agent_id,
                },
            )
        if args.task_cmd == "show":
            return client.call("get_task", {"task_id": args.task_id})
        if args.task_cmd == "hold":
            return _call_with_owner_opt(
                client,
                "hold_task",
                {"task_id": args.task_id, "reason": args.reason, "agent_id": args.agent_id},
                as_owner=bool(args.owner),
                action_label="task hold --owner",
            )
        if args.task_cmd == "unhold":
            return _call_with_owner_opt(
                client,
                "unhold_task",
                {
                    "task_id": args.task_id,
                    "note": args.note,
                    "agent_id": args.agent_id,
                    "unlock_tokens": args.unlock_token or None,
                },
                as_owner=bool(args.owner),
                action_label="task unhold --owner",
            )
        if args.task_cmd == "supersede":
            return _call_with_owner_opt(
                client,
                "close_superseded",
                {"task_id": args.task_id, "close_evidence": args.evidence, "agent_id": args.agent_id},
                as_owner=bool(args.owner),
                action_label="task supersede --owner",
            )

    if cmd == "ticket":
        if args.ticket_cmd == "issue":
            return client.call(
                "issue_ticket",
                {
                    "task_id": args.task,
                    "role": args.role,
                    "worktree_path": args.worktree,
                    "head_agent_id": args.head_id,
                    "allowed_write_globs": args.write_glob,
                    "allowed_read_globs": args.read_glob or ["**"],
                    "allowed_model": args.allowed_model,
                    "required_tier": args.tier,
                    "assigned_agent_id": args.assign_agent,
                    "assigned_model": args.assign_model,
                    "specialist_tag": args.specialist,
                    "branch_name": args.branch,
                    "ttl_seconds": parse_duration_seconds(args.ttl),
                    "waiver_token": args.waiver_token,
                    "unlock_tokens": args.unlock_token or None,
                    "prestage": bool(args.prestage),
                },
            )
        if args.ticket_cmd == "take":
            return client.call(
                "take_ticket",
                {
                    "ticket_id": args.ticket_id,
                    "agent_id": args.agent_id,
                    "model": args.model,
                    "specialist_tag": args.specialist,
                    "waiver_token": args.waiver_token,
                },
            )
        if args.ticket_cmd == "heartbeat":
            return client.call(
                "heartbeat_ticket", {"ticket_id": args.ticket_id, "agent_id": args.agent_id}
            )
        if args.ticket_cmd == "submit-build":
            return client.call(
                "submit_build",
                {
                    "ticket_id": args.ticket_id,
                    "agent_id": args.agent_id,
                    "commit_sha": args.commit,
                    "touched_paths": args.path,
                    "deleted_paths": args.delete,
                    "diff_summary": args.summary,
                    "unlock_tokens": args.unlock_token or None,
                },
            )
        if args.ticket_cmd == "revoke":
            return _call_with_owner_opt(
                client,
                "revoke_ticket",
                {"ticket_id": args.ticket_id, "reason": args.reason, "agent_id": args.agent_id},
                as_owner=bool(args.owner),
                action_label="ticket revoke --owner",
            )
        if args.ticket_cmd == "list":
            return client.call(
                "list_tickets",
                {"project_id": args.project, "task_id": args.task, "status": args.status},
            )

    if cmd == "queue":
        if args.queue_cmd == "show":
            return client.call(
                "queue_show",
                {"project_id": args.project, "include_all": bool(args.all), "agent_id": args.agent_id},
            )
        if args.queue_cmd in ("pause", "resume"):
            # Owner-only either way: the same interactive Owner TTY confirmation as `owner unhold`.
            params = {"project_id": args.project, "lane": args.lane, "paused": args.queue_cmd == "pause"}
            if args.queue_cmd == "pause":
                params["reason"] = args.reason
            return _call_with_owner_opt(
                client,
                "set_lane_pause",
                params,
                as_owner=True,
                action_label=f"queue {args.queue_cmd} {args.project}/{args.lane}",
            )
        if args.queue_cmd == "priority":
            return _call_with_owner_opt(
                client,
                "set_task_priority",
                {"task_id": args.task_id, "priority": args.priority, "agent_id": args.agent_id},
                as_owner=bool(args.owner) or not args.agent_id,
                action_label=f"queue priority {args.task_id} {args.priority}",
            )
        if args.queue_cmd == "lane":
            return _call_with_owner_opt(
                client,
                "set_task_lane",
                {
                    "task_id": args.task_id,
                    "lane": None if args.lane.strip().lower() == "auto" else args.lane,
                    "agent_id": args.agent_id,
                },
                as_owner=bool(args.owner),
                action_label=f"queue lane {args.task_id} {args.lane}",
            )
        if args.queue_cmd in ("next", "wait"):
            params = {
                "project_id": args.project,
                "lane": args.lane,
                "claim": bool(args.claim),
                "agent_id": args.agent_id,
                "model": args.model,
                "specialist_tag": args.specialist,
                "waiver_token": args.waiver_token,
                "since_event_id": args.since,
            }
            if args.queue_cmd == "next":
                return client.call("queue_next", params)
            return _queue_wait(client, params, timeout=float(args.timeout))

    if cmd == "verdict":
        checks = _parse_check_specs(args.check, args.checks_json)
        return client.call(
            "submit_verdict",
            {
                "task_id": args.task,
                "stage": args.stage,
                "agent_id": args.agent_id,
                "model": args.model,
                "verdict": args.verdict,
                "diff_commit_sha": args.commit,
                "summary": args.summary,
                "checks": checks,
                "ticket_id": args.ticket,
                "waiver_token": args.waiver_token,
            },
        )

    if cmd == "land":
        gate_checks = (
            _parse_check_specs(args.check, args.checks_json)
            if (args.check or args.checks_json)
            else None
        )
        return client.call(
            "land_task",
            {
                "task_id": args.task,
                "head_agent_id": args.agent_id,
                "landed_commit_sha": args.commit,
                "sync_live_sha": args.live_sha,
                "sync_local_sha": args.local_sha,
                "sync_github_sha": args.github_sha,
                "gate_checks": gate_checks,
                "unlock_tokens": args.unlock_token or None,
            },
        )

    if cmd == "post":
        return _call_with_owner_opt(
            client,
            "post_message",
            {
                "project_id": args.project,
                "author_role": args.role,
                "author_id": args.agent_id,
                "model": args.model,
                "task_id": args.task,
                "channel": args.channel,
                "body": args.body,
            },
            as_owner=(args.role == "owner"),
            action_label="post --role owner",
        )

    if cmd == "feed":
        return client.call(
            "list_messages",
            {
                "project_id": args.project,
                "task_id": args.task,
                "limit": args.limit,
                "agent_id": args.agent_id,
            },
        )

    if cmd == "propose":
        return client.call(
            "propose",
            {
                "project_id": args.project,
                "author_agent": args.agent_id,
                "author_model": args.model,
                "title": args.title,
                "rationale": args.rationale,
                "area": args.area,
                "impact": args.impact,
                "related_task_id": args.related_task_id,
            },
        )

    if cmd == "proposals":
        return client.call(
            "list_proposals",
            {
                "project_id": args.project,
                "status": args.status,
                "agent_id": args.agent_id,
            },
        )

    if cmd == "review-proposal":
        return client.call(
            "review_proposal",
            {
                "proposal_id": args.proposal_id,
                "head_agent_id": args.agent_id,
                "head_note": args.note,
                "recommendation": args.recommendation,
            },
        )

    if cmd == "decide-proposal":
        return _call_with_owner_opt(
            client,
            "decide_proposal",
            {
                "proposal_id": args.proposal_id,
                "decision": args.decision,
                "owner_note": args.note,
                "priority": args.priority,
                "model_tier": args.tier,
                "specialist": args.specialist,
            },
            as_owner=True,
            action_label=f"decide-proposal {args.proposal_id} ({args.decision})",
        )

    if cmd == "alerts":
        if args.alerts_cmd == "list":
            return client.call("list_alerts", {"project_id": args.project, "status": args.status})
        if args.alerts_cmd == "resolve":
            return _call_with_owner_opt(
                client,
                "resolve_alert",
                {"alert_id": args.alert_id, "agent_id": args.agent_id},
                as_owner=bool(args.owner),
                action_label="alerts resolve --owner",
            )

    if cmd == "events":
        return client.call("list_events", {"project_id": args.project, "limit": args.limit})

    if cmd == "root-script":
        if args.rs_cmd == "stage":
            return client.call(
                "stage_root_script",
                {
                    "project_id": args.project,
                    "script_path": args.path,
                    "summary": args.summary,
                    "agent_id": args.agent_id,
                    "task_id": args.task,
                },
            )
        if args.rs_cmd == "list":
            return client.call("list_root_scripts", {"project_id": args.project})

    if cmd == "render-snapshots":
        return client.call(
            "render_snapshots",
            {"project_id": args.project, "out_dir": args.out_dir},
        )

    if cmd == "reconcile":
        def _run_once() -> Any:
            if args.all:
                return client.call(
                    "reconcile_all",
                    {
                        "fetch_remote": bool(args.fetch),
                        "run_health": not bool(args.skip_health),
                        "render_snapshots": not bool(args.no_snapshots),
                    },
                )
            return client.call(
                "reconcile_project",
                {
                    "project_id": args.project,
                    "fetch_remote": bool(args.fetch),
                    "run_health": not bool(args.skip_health),
                    "render_snapshots": not bool(args.no_snapshots),
                    "snapshot_out_dir": args.out_dir,
                },
            )

        if args.watch:
            interval = parse_duration_seconds(args.watch)
            try:
                while True:
                    report = _run_once()
                    if args.json:
                        _print_json(report)
                    else:
                        _render_human(args, report)
                    sys.stdout.flush()
                    time.sleep(interval)
            except KeyboardInterrupt:
                return {"stopped": True}
        return _run_once()

    if cmd == "install-hooks":
        if args.status:
            return inspect_hooks(args.repo_path)
        if not args.project:
            raise ValidationError("--project is required when installing hooks.")
        # Confirm project exists in board.db before binding
        client.call("get_project", {"project_id": args.project})
        default_bin = Path(__file__).resolve().parent.parent.parent / "bin" / "nyx-board"
        chosen_bin = Path(args.nyx_board_bin).expanduser().resolve() if args.nyx_board_bin else (
            default_bin if default_bin.is_file() else Path(sys.argv[0]).resolve()
        )
        return install_hooks(
            repo_path=args.repo_path,
            project_id=args.project,
            config=client.config,
            nyx_board_bin=chosen_bin,
            hooks=args.hook,
        )

    if cmd == "hook":
        if args.hook_cmd == "pre-commit":
            return run_pre_commit_hook(repo_path=args.repo, config_override=client.config)
        if args.hook_cmd == "pre-receive":
            return run_pre_receive_hook(repo_path=args.repo, config_override=client.config)
        if args.hook_cmd == "post-merge":
            return run_post_merge_hook(repo_path=args.repo, config_override=client.config)

    if cmd == "merge-guard":
        return run_aw_merge(
            project_id=args.project,
            source_ref=args.source,
            head_agent_id=args.agent_id,
            client=client,
            task_id=args.task,
            push=bool(args.push),
            sync_live=not bool(args.no_sync_live),
            dry_run=bool(args.dry_run),
            unlock_tokens=args.unlock_token or None,
            merge_mode=args.merge_mode,
            merge_message=args.merge_message,
        )

    if cmd == "systemd-units":
        default_bin_dir = Path(__file__).resolve().parent.parent.parent / "bin"
        return generate_systemd_user_units(
            client.config,
            out_dir=args.out_dir,
            bin_dir=default_bin_dir,
            interval_minutes=args.interval,
            scheduler=args.scheduler,
        )

    if cmd == "ui":
        try:
            from .tui import launch_tui
        except ImportError as exc:
            raise ValidationError(
                "Textual is required for `nyx-board ui`. Run via `./bin/nyx-board-ui` "
                "(which uses ~/Projects/nyxus-board/.venv) or install textual."
            ) from exc
        launch_tui(
            config=client.config,
            project_id=args.project,
            refresh_seconds=args.refresh,
        )
        return {"closed": True}

    raise ValidationError(f"Unhandled command: {cmd}")


def _render_human(args: argparse.Namespace, res: Any) -> None:
    cmd = args.command

    if cmd == "boot":
        proj = res["project"]
        print(f"=== NYXUS CONTROL BOARD :: {proj['name']} ({proj['id']}) ===")
        print(
            f"Repo: {proj['repo_path']} | Machine: {proj['target_machine'] or 'any'} "
            f"| Time: {format_local_12h(res['server_time_utc'])}"
        )
        _print_lease(res["active_head"])
        sync = proj.get("last_sync") or {}
        if sync:
            badge = "IN SYNC" if sync.get("in_sync") else "DRIFT"
            print(
                f"3-Way Sync: [{badge}] LIVE={(sync.get('live_sha') or 'missing')[:12]} | "
                f"SHIP={(sync.get('ship_sha') or 'missing')[:12]} | "
                f"GITHUB={(sync.get('remote_sha') or 'missing')[:12]} "
                f"(checked {format_local_12h(proj.get('last_reconciled_at'))})"
            )
        counts = res["pipeline_counts"]
        print(
            "Pipeline: "
            + " | ".join(f"{k}={counts.get(k, 0)}" for k in PIPELINE_STATES if k != "SUPERSEDED")
        )
        print(f"Locks ({len(res['locks'])}): " + (
            ", ".join(f"[{l['zone']}] {l['pattern']}" for l in res["locks"]) if res["locks"] else "none"
        ))
        print(f"Open Alerts ({len(res['open_alerts'])}):")
        for a in res["open_alerts"]:
            print(f"  - {a['id']} [{a['severity'].upper()}] {a['summary']} ({format_local_12h(a['created_at'])})")
        open_props = res.get("open_proposals") or []
        if open_props:
            print(f"Open Proposals ({len(open_props)}):")
            for pr in open_props:
                print(
                    f"  - {pr['id']} [{pr['status']}/{pr['impact']}] {pr['title']} "
                    f"(by {pr['author_agent']}/{pr['author_model']})"
                )
        print(f"House Rules ({len(res['rules'])} active):")
        for r in res["rules"]:
            tag = "CORE" if r["immutable_core"] else r["scope"]
            print(f"  {r['rule_number']:2d}. [{tag}/{r['enforcement']}] {r['title']}")
        return

    if cmd in {"claim-head", "heartbeat", "release-head"}:
        _print_lease(res)
        return

    if cmd == "session" and args.session_cmd == "start":
        print(res["brief"])
        return
    if cmd == "session" and args.session_cmd == "list":
        if not res:
            print("No sessions signed in.")
            return
        for se in res:
            role = ", ".join(se["roles"]) or "no role"
            holds = " ".join(se["tickets"] + [f"head:{p}" for p in se["head_of"]]) or "-"
            ended = " [ended]" if se.get("ended_at") else ""
            print(f"{se['id']:7s} | {se.get('project_id') or 'unregistered':16s} | {role:16s} | {holds:14s} | "
                  f"ok={se['allowed_count']} denied={se['denied_count']} would={se['would_deny_count']} | "
                  f"seen {format_local_12h(se['last_seen_at'])}{ended} | {se['cwd']}")
        return
    if cmd == "gate" and args.gate_cmd == "status":
        if res.get("gate_off_until"):
            print(f"GATE OFF by the Owner until {format_local_12h(res['gate_off_until'])} "
                  f"({res.get('gate_off_reason') or 'no reason given'})")
        for p in res["projects"]:
            print(f"{p['id']:18s} | tier={p['tier']:8s} | gate={p['mode']:7s} | sessions={p['active_sessions']} | "
                  f"last 24h: denied={p['denied_24h']} would-deny={p['would_deny_24h']}")
            for r in p["roots"]:
                print(f"    {r['kind']:5s} {r['path']}")
        print("Never changed by agents: " + ", ".join(p["path"] for p in res["protected"]))
        return
    if cmd == "gate" and args.gate_cmd == "log":
        if not res:
            print("No refusals recorded.")
            return
        for ev in res:
            pl = ev["payload"]
            kind = "DENIED " if ev["event_type"] == "GATE_DENY" else "would  "
            print(f"{format_local_12h(ev['created_at'])} | {kind} | {ev['actor_id']:8s} | {pl.get('rule', ''):13s} | "
                  f"{pl.get('tool') or ''}: {pl.get('detail') or ''} | {ev['entity_id']}")
        return
    if cmd == "gate" and args.gate_cmd in ("mode", "tier", "roots"):
        print(f"{res['project_id']}: tier={res['tier']} gate={res['mode']} extra roots={res['extra_roots'] or 'none'}")
        return
    if cmd == "owner" and args.owner_cmd == "gate-off":
        print(f"Write gate OFF until {format_local_12h(res['gate_off_until'])}: {res['reason']}")
        return
    if cmd == "owner" and args.owner_cmd == "gate-on":
        print("Write gate back on.")
        return

    if cmd == "project" and args.project_cmd == "list":
        if not res:
            print("No projects registered.")
            return
        for p in res:
            head = p.get("active_head")
            head_str = f"head={head['agent_id']} ({head['model']})" if head else "head=NONE"
            print(f"{p['id']:18s} | {p['name']} | {head_str} | {p['repo_path']}")
        return

    if cmd == "rules" and args.rules_cmd == "list":
        for r in res:
            print(
                f"#{r['rule_number']:2d} [{r['scope']}/{r['category']}/{r['enforcement']}] {r['title']}\n"
                f"    {r['body']}"
            )
        return

    if cmd == "models" and args.models_cmd == "list":
        for m in res:
            print(f"{m['tier']:8s} | prio={m['priority']:3d} | {m['pattern']:16s} | {m['notes']}")
        return

    if cmd == "locks" and args.locks_cmd == "list":
        if not res:
            print("No locks configured.")
            return
        for l in res:
            scope = l["project_id"] or "GLOBAL"
            extras = []
            if l["requires_flagship"]:
                extras.append("flagship")
            if l["specialist_tag"]:
                extras.append(f"spec:{l['specialist_tag']}")
            ext = f" ({', '.join(extras)})" if extras else ""
            print(f"{l['id']} | {scope:14s} | [LOCK: {l['zone']}] {l['pattern']}{ext}")
        return

    if cmd == "locks" and args.locks_cmd == "defaults":
        where = res["config_file"] + ("" if res["config_file_exists"] else "  (not created; optional)")
        print(f"Starter locks for new projects (your list: {where})")
        for l in res["locks"]:
            ext = " (flagship)" if l["requires_flagship"] else ""
            note = f"  - {l['description']}" if l["description"] else ""
            print(f"  [LOCK: {l['zone']}] {l['pattern']}{ext}{note}")
        return

    if cmd == "locks" and args.locks_cmd == "check":
        status = "ALLOWED" if res["allowed"] else "BLOCKED"
        print(f"Lock Check: {status}")
        for v in res["violations"]:
            print(f"  - [{v['type']}] {v['message']}")
        return

    if cmd == "task" and args.task_cmd == "list":
        if not res:
            print("No tasks found.")
            return
        for t in res:
            _print_task_line(t)
        return

    if cmd == "queue" and args.queue_cmd == "show":
        print(f"=== QUEUE DECK :: {res['project_id']} ===")
        if not res["lanes"]:
            print("No open lanes (nothing staged, queued or building).")
        for ln in res["lanes"]:
            state = "PAUSED" if ln["paused"] else "open"
            why = f" ({ln['pause_reason']})" if ln["paused"] and ln.get("pause_reason") else ""
            since = f" since {format_local_12h(ln['paused_at'])}" if ln["paused"] and ln.get("paused_at") else ""
            print(
                f"lane {ln['lane']:12s} | {state}{why}{since} | staged={ln['staged']} "
                f"ready={ln['ready']} building={ln['building']}"
            )
        for t in res["tasks"]:
            wait = f" | waiting on {','.join(t['waiting_on'])}" if t["waiting_on"] else ""
            blocked = f" | BLOCKED by superseded {','.join(t['blocked_by'])}" if t.get("blocked_by") else ""
            tk = t["ticket"] or t.get("active_ticket")
            tk_s = f" | ticket {tk}" if tk else " | no ticket"
            ready = " (ready to take)" if t.get("ticket_ready") else ""
            wt = f" | {t['worktree']}" if t.get("worktree") else ""
            print(
                f"  {t['id']} | {t['state']:8s} | P{t['priority']} | lane={t['lane']}{wait}{blocked}"
                f"{tk_s}{ready}{wt} | {t.get('title', '')}"
            )
        return

    if cmd == "queue" and args.queue_cmd in ("pause", "resume"):
        if res["paused"]:
            why = f": {res['pause_reason']}" if res.get("pause_reason") else ""
            print(f"Lane [{res['lane']}] of {res['project_id']} PAUSED{why} (since {format_local_12h(res['paused_at'])})")
        else:
            print(f"Lane [{res['lane']}] of {res['project_id']} is open (resumed).")
        return

    if cmd == "queue" and args.queue_cmd in ("priority", "lane"):
        _print_task_line(res)
        return

    if cmd == "task" and args.task_cmd == "depends":
        _print_task_line(res)
        if res.get("waiting_on"):
            print(f"  Waiting on: {', '.join(res['waiting_on'])}")
        return

    if cmd == "task" and args.task_cmd == "show":
        _print_task_line(res)
        if res.get("depends_on"):
            waiting = f" (waiting on {', '.join(res['waiting_on'])})" if res.get("waiting_on") else " (all landed)"
            print(f"  Depends:  {', '.join(res['depends_on'])}{waiting}")
        if res.get("blocked_by"):
            print(f"  Blocked:  superseded dependency {', '.join(res['blocked_by'])} (Head must decide)")
        print(f"  Evidence: {res['reality_evidence']}")
        if res["hold_reason"]:
            print(f"  Hold:     {res['hold_reason']}")
        print(f"  Updated:  {format_local_12h(res['updated_at'])}")
        print(f"  Tickets ({len(res['tickets'])}):")
        for tk in res["tickets"]:
            print(
                f"    - {tk['id']} [{tk['role']}/{tk['status']}] agent={tk['assigned_agent_id'] or 'unclaimed'} "
                f"model={tk['assigned_model'] or '-'} commit={(tk['commit_sha'] or '-')[:12]}"
            )
        print(f"  Verifications ({len(res['verifications'])}):")
        for v in res["verifications"]:
            print(
                f"    - {v['id']} Stage {v['stage']} {v['verdict']} by {v['verifier_agent_id']} "
                f"({v['verifier_model']}) @ {v['diff_commit_sha'][:12]} | {format_local_12h(v['created_at'])}"
            )
        return

    if cmd == "proposals":
        if not res:
            print("No proposals found.")
            return
        for pr in res:
            area_s = f" [{pr['area']}]" if pr.get("area") else ""
            rel_s = f" ref={pr['related_task_id']}" if pr.get("related_task_id") else ""
            promo_s = f" -> {pr['promoted_task_id']}" if pr.get("promoted_task_id") else ""
            print(
                f"{pr['id']} | {pr['status']:14s} | {pr['impact']:4s} | {pr['title']}{area_s}{rel_s}{promo_s} "
                f"(by {pr['author_agent']}/{pr['author_model']}, {format_local_12h(pr['created_at'])})"
            )
            if pr.get("head_note"):
                print(f"    Head ({pr.get('head_recommendation') or 'reviewed'}): {pr['head_note']}")
            if pr.get("owner_note"):
                print(f"    Owner: {pr['owner_note']}")
        return

    if cmd in {"propose", "review-proposal", "decide-proposal"}:
        promo_s = f" -> QUEUED task {res['promoted_task_id']}" if res.get("promoted_task_id") else ""
        print(f"{res['id']} [{res['status']}] ({res['impact']}) {res['title']}{promo_s}")
        if res.get("head_note"):
            print(f"  Head ({res.get('head_recommendation') or 'reviewed'}): {res['head_note']}")
        if res.get("owner_note"):
            print(f"  Owner: {res['owner_note']}")
        return

    if cmd == "feed":
        if not res:
            print("No messages yet.")
            return
        for m in res:
            task_tag = f" ({m['task_id']})" if m.get("task_id") else ""
            model_tag = f"/{m['model']}" if m.get("model") else ""
            print(
                f"[{format_local_12h(m['created_at'])}] [{m['channel']}] "
                f"{m['author_role']}:{m['author_id']}{model_tag}{task_tag}: {m['body']}"
            )
        return

    if cmd == "events":
        for ev in res:
            print(
                f"#{ev['id']} [{format_local_12h(ev['created_at'])}] {ev['event_type']} "
                f"by {ev['actor_type']}:{ev['actor_id']} on {ev['entity_type']}:{ev['entity_id']}"
            )
        return

    if cmd == "owner" and args.owner_cmd == "unlock":
        print(f"Owner unlock token minted: {res['token']}")
        print(f"  Action:  {res['action_type']} | Project: {res['project_id']} | Task: {res['task_id'] or 'any'}")
        print(f"  Targets: {res['target_patterns']}")
        print(f"  Expires: {format_local_12h(res['expires_at'])} ({format_remaining(res['expires_at'])})")
        return

    if cmd == "daemon" and args.daemon_cmd == "status":
        if res.get("running"):
            print(
                f"nyx-board-daemon RUNNING | pid={res['pid']} | socket={res['socket_path']} "
                f"| db={res['db_path']} | started={format_local_12h(res['started_at'])}"
            )
        else:
            print(f"nyx-board-daemon STOPPED (socket={res['socket_path']})")
        return

    if cmd == "render-snapshots":
        print(f"Rendered read-only snapshots for {res['project_id']} at {res['rendered_at_12h']}:")
        print(f"  MASTER-TODO:   {res['master_todo_path']} (mode {res['master_todo_mode']})")
        print(f"  SESSION-BRIEF: {res['session_brief_path']} (mode {res['session_brief_mode']})")
        return

    if cmd == "reconcile":
        reports = res if isinstance(res, list) else [res]
        for rep in reports:
            if not isinstance(rep, dict) or "sync" not in rep:
                continue
            s = rep["sync"]
            badge = "IN SYNC" if s.get("in_sync") else "DRIFT"
            print(
                f"[{rep['project_id']}] Reconciled {rep['reconciled_at_12h']} | 3-Way: {badge} "
                f"(LIVE={(s.get('live_sha') or 'none')[:12]} SHIP={(s.get('ship_sha') or 'none')[:12]} "
                f"GITHUB={(s.get('remote_sha') or 'none')[:12]})"
            )
            print(
                f"  Unmerged branches={len(rep['unmerged_branches'])} | Stashes={len(rep['stashes'])} | "
                f"Dirty worktrees={len(rep['dirty_worktrees'])} | Stale worktrees={len(rep['stale_worktrees'])} | "
                f"Orphaned scratch={len(rep['orphaned_scratch'])}"
            )
            print(
                f"  Alerts: opened={len(rep['opened_alerts'])}, updated={len(rep['updated_alerts'])}, "
                f"auto-resolved={len(rep['auto_resolved_alerts'])}"
            )
        return

    if cmd == "merge-guard":
        if res.get("dry_run"):
            print(
                f"aw-merge DRY-RUN PASSED | project={res['project_id']} | task={res['task_id']} "
                f"| {res['source_ref']} ({res['source_sha'][:12]}) -> {res['target_branch']} "
                f"| mode={res.get('merge_mode', 'ff-only')} "
                f"| Stage1={res['stage1_verification_id']} Stage2={res['stage2_verification_id']}"
            )
            if res.get("merge_message"):
                print(f"  merge message: {res['merge_message']}")
        else:
            merge = f" | merge={res['merge_commit_sha'][:12]}" if res.get("merge_commit_sha") else ""
            print(
                f"aw-merge LANDED | project={res['project_id']} | task={res['task']['id']} "
                f"| commit={res['landed_commit_sha'][:12]}{merge} | live={(res['sync_live_sha'] or '-')[:12]} "
                f"| local={(res['sync_local_sha'] or '-')[:12]} | github={(res['sync_github_sha'] or '-')[:12]}"
            )
        return

    if cmd == "install-hooks":
        if "hooks" in res:
            print(f"Hook Status for {res['repo_path']} (bare={res['is_bare']}):")
            for name, st in res["hooks"].items():
                print(f"  - {name:12s}: installed={st['installed']} managed={st['managed']} exec={st['executable']}")
        else:
            print(f"Installed hooks into {res['repo_path']} (binding={res['binding_path']}):")
            for h in res["installed"]:
                print(f"  - {h['hook']}: {h['path']}")
            for a in res["archived_existing_hooks"]:
                print(f"  [archived prior hook] {a['original']} -> {a['backup']}")
        return

    _print_json(res)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg = resolve_config(
        home_dir=args.home,
        db_path=args.db,
        socket_path=args.socket,
        auto_start_daemon=False if args.no_autostart else None,
    )
    client = ControlPlaneClient(cfg, client_kind="cli")

    try:
        res = _dispatch(args, client)
    except BoardError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": exc.to_dict()}, indent=2))
        else:
            sys.stderr.write(f"ERROR [{exc.code}]: {exc.message}\n")
        return 1

    if args.json:
        _print_json(res)
    else:
        _render_human(args, res)
    return 0


def main_aw_merge(argv: list[str] | None = None) -> int:
    """Entrypoint for `nyx-aw-merge`, hoisting global flags cleanly ahead of `merge-guard`."""
    raw = list(sys.argv[1:] if argv is None else argv)
    global_flags_with_val = {"--home", "--db", "--socket"}
    global_bool_flags = {"--no-autostart", "--json"}
    hoisted: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok in global_bool_flags:
            hoisted.append(tok)
            i += 1
        elif tok in global_flags_with_val and i + 1 < len(raw):
            hoisted.extend([tok, raw[i + 1]])
            i += 2
        elif any(tok.startswith(f + "=") for f in global_flags_with_val):
            hoisted.append(tok)
            i += 1
        else:
            rest.append(tok)
            i += 1
    return main([*hoisted, "merge-guard", *rest])


if __name__ == "__main__":
    raise SystemExit(main())
