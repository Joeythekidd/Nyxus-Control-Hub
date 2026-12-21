"""Auto-rendered, read-only MASTER-TODO.md and SESSION-BRIEF.md snapshot generator."""

from __future__ import annotations

import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any

from .engine import ControlPlaneEngine
from .timeutil import format_local_12h, format_remaining

_READONLY_MODE = 0o444
_PROJECT_LOCKS_GUARD = threading.Lock()
_PROJECT_LOCKS: dict[str, threading.Lock] = {}


def _project_render_lock(project_id: str) -> threading.Lock:
    with _PROJECT_LOCKS_GUARD:
        lock = _PROJECT_LOCKS.get(project_id)
        if lock is None:
            lock = threading.Lock()
            _PROJECT_LOCKS[project_id] = lock
        return lock

_BANNER = (
    "<!-- AUTO-GENERATED READ-ONLY SNAPSHOT FROM board.db — DO NOT HAND-EDIT -->\n"
    "<!-- Any manual edits will be overwritten. Update state via `nyx-board` or MCP. -->\n\n"
)


def _atomic_write_readonly(path: Path, content: str) -> Path:
    """Write content atomically via unique NamedTemporaryFile and mark target 0444 read-only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.tmp.",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, _READONLY_MODE)
        # On POSIX, os.replace replaces a 0444 file inside a writable directory cleanly.
        os.replace(tmp_path, path)
        os.chmod(path, _READONLY_MODE)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                os.chmod(tmp_path, 0o600)
                tmp_path.unlink()
            except OSError:
                pass
    return path


def _sync_summary_line(project: dict[str, Any]) -> str:
    sync = project.get("last_sync") or {}
    if not sync:
        return "Not reconciled yet (run `nyx-board reconcile --project " + project["id"] + "`)"
    live = (sync.get("live_sha") or "missing")[:12]
    ship = (sync.get("ship_sha") or "missing")[:12]
    remote = (sync.get("remote_sha") or "missing")[:12]
    badge = "IN SYNC" if sync.get("in_sync") else "DRIFT DETECTED"
    checked = format_local_12h(project.get("last_reconciled_at"))
    return f"**{badge}** — LIVE `{live}` | SHIP `{ship}` | GITHUB `{remote}` *(checked {checked})*"


def render_master_todo_markdown(
    *,
    boot_data: dict[str, Any],
    tasks: list[dict[str, Any]],
    db_path: Path,
) -> str:
    proj = boot_data["project"]
    head = boot_data.get("active_head")
    now_12h = format_local_12h(boot_data["server_time_utc"])

    lines: list[str] = [
        _BANNER.rstrip("\n"),
        f"# MASTER TODO — {proj['name']} (`{proj['id']}`)",
        "",
        f"> **Read-Only Snapshot** rendered from `{db_path}` at **{now_12h}**.",
        f"> **Repo:** `{proj['repo_path']}` | **Target Machine:** `{proj.get('target_machine') or 'any'}`",
        "",
        "## Control Plane Status",
        "",
    ]
    if head:
        lines.append(
            f"- **Active Head:** `{head['agent_id']}` (`{head['model']}`, tier `{head['model_tier']}`) "
            f"— expires **{format_local_12h(head['expires_at'])}** ({format_remaining(head['expires_at'])})"
        )
    else:
        lines.append("- **Active Head:** _None signed in (board open for Head claim)_")

    lines.append(f"- **3-Way Sync:** {_sync_summary_line(proj)}")

    locks = boot_data.get("locks") or []
    if locks:
        lock_tags = ", ".join(f"`[LOCK: {l['zone']}] {l['pattern']}`" for l in locks)
        lines.append(f"- **Active Locks ({len(locks)}):** {lock_tags}")
    else:
        lines.append("- **Active Locks:** none")

    counts = boot_data["pipeline_counts"]
    lines.append(
        "- **Pipeline:** "
        + " | ".join(
            f"{stage}: **{counts.get(stage, 0)}**"
            for stage in ("STAGED", "QUEUED", "BUILDING", "STAGE_1_VERIFY", "STAGE_2_HEAD", "LANDED", "HELD", "SUPERSEDED")
        )
    )
    lines.append("")

    # Open alerts section
    alerts = boot_data.get("open_alerts") or []
    lines.append(f"## Open Drift & Escalation Alerts ({len(alerts)})")
    lines.append("")
    if not alerts:
        lines.append("_No open alerts._")
    else:
        lines.append("| Alert ID | Severity | Type | Summary | Opened |")
        lines.append("| --- | --- | --- | --- | --- |")
        for a in alerts:
            summary = str(a["summary"]).replace("|", "\\|")
            lines.append(
                f"| `{a['id']}` | **{a['severity'].upper()}** | `{a['alert_type']}` | "
                f"{summary} | {format_local_12h(a['created_at'])} |"
            )
    lines.append("")

    # Open agent proposals section
    open_proposals = boot_data.get("open_proposals") or []
    lines.append(f"## Open Agent Proposals ({len(open_proposals)})")
    lines.append("")
    if not open_proposals:
        lines.append("_No open proposals._")
    else:
        for pr in open_proposals:
            area_s = f" · area:`{pr['area']}`" if pr.get("area") else ""
            rel_s = f" · ref:`{pr['related_task_id']}`" if pr.get("related_task_id") else ""
            lines.append(
                f"- **`{pr['id']}`** [{pr['status']} · impact:`{pr['impact']}`{area_s}{rel_s}] "
                f"— {pr['title']} *(by `{pr['author_agent']}` / `{pr['author_model']}`, {format_local_12h(pr['created_at'])})*"
            )
            lines.append(f"  - _Rationale:_ {pr['rationale']}")
            if pr.get("head_note"):
                lines.append(
                    f"  - _Head Review ({pr.get('head_recommendation') or 'reviewed'}):_ {pr['head_note']}"
                )
    lines.append("")

    # Tasks grouped by pipeline column
    sections = [
        ("HELD", "Held / Needs Intervention"),
        ("STAGE_2_HEAD", "Stage 2 — Head Review & Ready to Land"),
        ("STAGE_1_VERIFY", "Stage 1 — Independent Verification"),
        ("BUILDING", "Building (In Progress)"),
        ("QUEUED", "Queued"),
        ("STAGED", "Staged (Waiting on Dependencies)"),
        ("LANDED", "Landed (Done)"),
        ("SUPERSEDED", "Superseded / Closed"),
    ]
    by_state: dict[str, list[dict[str, Any]]] = {s: [] for s, _ in sections}
    for t in tasks:
        by_state.setdefault(t["state"], []).append(t)

    for state_key, heading in sections:
        group = by_state.get(state_key, [])
        lines.append(f"## {heading} ({len(group)})")
        lines.append("")
        if not group:
            lines.append("_None._")
            lines.append("")
            continue
        for t in group:
            badges: list[str] = [f"P{t['priority']}", f"tier:`{t['effective_min_tier']}`"]
            if t.get("specialist_tag"):
                badges.append(f"specialist:`{t['specialist_tag']}`")
            if t.get("lane") and (t.get("depends_on") or t["lane"] != (t.get("specialist_tag") or "opus")):
                badges.append(f"lane:`{t['lane']}`")
            if t.get("strike_count"):
                badges.append(f"strikes:{t['strike_count']}")
            if t.get("requires_owner_escalation"):
                badges.append("**OWNER-ESCALATION**")
            if t.get("landed_commit_sha"):
                badges.append(f"sha:`{t['landed_commit_sha'][:12]}`")
            badge_str = " · ".join(badges)
            lines.append(f"- **`{t['id']}`** — {t['title']} ({badge_str})")
            if t.get("hold_reason"):
                lines.append(f"  - _Hold:_ {t['hold_reason']}")
            if t.get("depends_on"):
                lines.append(f"  - _Depends on:_ {', '.join(f'`{d}`' for d in t['depends_on'])}")
            if t.get("reality_evidence"):
                lines.append(f"  - _Evidence:_ {t['reality_evidence']}")
            if state_key == "LANDED" and t.get("landed_at"):
                lines.append(f"  - _Landed:_ {format_local_12h(t['landed_at'])}")
            if state_key == "SUPERSEDED" and t.get("close_evidence"):
                lines.append(f"  - _Closed:_ {t['close_evidence']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_session_brief_markdown(
    *,
    boot_data: dict[str, Any],
    open_tickets: list[dict[str, Any]],
    active_tokens: list[dict[str, Any]],
    db_path: Path,
) -> str:
    proj = boot_data["project"]
    head = boot_data.get("active_head")
    now_12h = format_local_12h(boot_data["server_time_utc"])

    lines: list[str] = [
        _BANNER.rstrip("\n"),
        f"# SESSION BRIEF — {proj['name']} (`{proj['id']}`)",
        "",
        f"> **Read-Only Boot Brief** generated from `{db_path}` at **{now_12h}**.",
        "",
        "## 1. Live Control Snapshot",
        "",
        f"- **Project:** `{proj['id']}` ({proj['name']})",
        f"- **Repo:** `{proj['repo_path']}`",
        f"- **Target Machine:** `{proj.get('target_machine') or 'any'}`",
        f"- **Branches:** live=`{proj['live_branch']}` | ship=`{proj['ship_branch']}` | remote=`{proj['remote_name']}/{proj['remote_branch']}`",
        f"- **Live Restart Command:** `{proj.get('live_restart_cmd') or 'none'}`",
        f"- **Required Gates:** {', '.join(f'`{g}`' for g in proj.get('gate_commands') or []) or '_none configured_'}",
        f"- **3-Way Sync:** {_sync_summary_line(proj)}",
    ]
    if head:
        lines.append(
            f"- **Active Head:** `{head['agent_id']}` (`{head['model']}`, tier `{head['model_tier']}`) "
            f"— expires **{format_local_12h(head['expires_at'])}** ({format_remaining(head['expires_at'])})"
        )
    else:
        lines.append("- **Active Head:** _NONE — claim Head via `nyx-board claim-head` or `board_claim_head`_")
    lines.append("")

    # Active Locks & Unlock Tokens
    locks = boot_data.get("locks") or []
    lines.append(f"## 2. Hard Path Locks ({len(locks)}) & Active Owner Unlock Tokens ({len(active_tokens)})")
    lines.append("")
    if not locks:
        lines.append("_No active path locks._")
    else:
        for l in locks:
            scope = l["project_id"] or "GLOBAL"
            extra = []
            if l.get("requires_flagship"):
                extra.append("flagship-only")
            if l.get("specialist_tag"):
                extra.append(f"specialist:{l['specialist_tag']}")
            ext = f" ({', '.join(extra)})" if extra else ""
            lines.append(f"- `[LOCK: {l['zone']}]` `{l['pattern']}` [{scope}]{ext} — {l.get('description') or ''}")
    if active_tokens:
        lines.append("")
        lines.append("**Active Scoped Owner Unlock Tokens:**")
        for tok in active_tokens:
            # Never expose raw token secret in human markdown; show prefix + scope only!
            redacted = f"{tok['token'][:10]}…"
            lines.append(
                f"- `{redacted}` (`{tok['action_type']}`, task=`{tok['task_id'] or 'any'}`, "
                f"targets=`{tok['target_patterns']}`, expires {format_local_12h(tok['expires_at'])})"
            )
    lines.append("")

    # Open Alerts
    alerts = boot_data.get("open_alerts") or []
    lines.append(f"## 3. Open Drift & Escalation Alerts ({len(alerts)})")
    lines.append("")
    if not alerts:
        lines.append("_All clear — zero open drift or escalation alerts._")
    else:
        for a in alerts:
            lines.append(
                f"- **`{a['id']}`** [{a['severity'].upper()} / `{a['alert_type']}`] "
                f"{a['summary']} *(opened {format_local_12h(a['created_at'])})*"
            )
    lines.append("")

    # Active Tickets
    lines.append(f"## 4. Open Worker & Verifier Tickets ({len(open_tickets)})")
    lines.append("")
    if not open_tickets:
        lines.append("_No active or issued tickets._")
    else:
        for tk in open_tickets:
            lines.append(
                f"- **`{tk['id']}`** `{tk['task_id']}` [{tk['role']}/{tk['status']}] "
                f"agent=`{tk['assigned_agent_id'] or 'unclaimed'}` "
                f"model=`{tk['assigned_model'] or tk['required_tier']}` "
                f"worktree=`{tk['worktree_path']}`"
            )
    lines.append("")

    # Open Agent Proposals
    open_proposals = boot_data.get("open_proposals") or []
    lines.append(f"## 5. Open Agent Proposals ({len(open_proposals)})")
    lines.append("")
    if not open_proposals:
        lines.append("_No open proposals in inbox._")
    else:
        for pr in open_proposals:
            area_s = f"/{pr['area']}" if pr.get("area") else ""
            head_s = (
                f" — Head ({pr.get('head_recommendation') or 'reviewed'}): {pr['head_note']}"
                if pr.get("head_note")
                else ""
            )
            lines.append(
                f"- **`{pr['id']}`** [{pr['status']} · {pr['impact']}{area_s}] "
                f"{pr['title']} *(by `{pr['author_agent']}`/`{pr['author_model']}`)*{head_s}"
            )
    lines.append("")

    # Recent Board Feed
    msgs = boot_data.get("recent_messages") or []
    lines.append(f"## 6. Recent Board Feed ({len(msgs)})")
    lines.append("")
    if not msgs:
        lines.append("_No board messages yet._")
    else:
        for m in msgs:
            model_part = f"/{m['model']}" if m.get("model") else ""
            task_part = f" ({m['task_id']})" if m.get("task_id") else ""
            lines.append(
                f"- [{format_local_12h(m['created_at'])}] **{m['author_role']}:{m['author_id']}{model_part}**"
                f"{task_part}: {m['body']}"
            )
    lines.append("")

    # Curated Rules
    rules = boot_data.get("rules") or []
    lines.append(f"## 7. Active House Rules ({len(rules)})")
    lines.append("")
    for r in rules:
        scope_tag = "CORE" if r.get("immutable_core") else r["scope"]
        lines.append(f"{r['rule_number']}. **[{scope_tag}/{r['enforcement']}] {r['title']}** — {r['body']}")
    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_project_snapshots(
    engine: ControlPlaneEngine,
    *,
    project_id: str,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Render read-only MASTER-TODO.md and SESSION-BRIEF.md from board.db (serialized per project)."""
    with _project_render_lock(project_id):
        boot_data = engine.boot(project_id=project_id)
        tasks = engine.list_tasks(project_id=project_id)
        open_tickets = [
            tk
            for tk in engine.list_tickets(project_id=project_id)
            if tk["status"] in {"ISSUED", "ACTIVE", "SUBMITTED"}
        ]
        active_tokens = engine.list_unlock_tokens(project_id=project_id, active_only=True)

        target_dir = (
            Path(out_dir).expanduser().resolve()
            if out_dir
            else Path(boot_data["project"]["state_dir"]).expanduser().resolve()
        )
        master_todo_path = target_dir / "MASTER-TODO.md"
        session_brief_path = target_dir / "SESSION-BRIEF.md"

        master_md = render_master_todo_markdown(
            boot_data=boot_data,
            tasks=tasks,
            db_path=engine.db_path,
        )
        brief_md = render_session_brief_markdown(
            boot_data=boot_data,
            open_tickets=open_tickets,
            active_tokens=active_tokens,
            db_path=engine.db_path,
        )

        _atomic_write_readonly(master_todo_path, master_md)
        _atomic_write_readonly(session_brief_path, brief_md)

        return {
            "project_id": project_id,
            "output_dir": str(target_dir),
            "master_todo_path": str(master_todo_path),
            "session_brief_path": str(session_brief_path),
            "master_todo_mode": oct(stat.S_IMODE(os.stat(master_todo_path).st_mode)),
            "session_brief_mode": oct(stat.S_IMODE(os.stat(session_brief_path).st_mode)),
            "rendered_at_utc": boot_data["server_time_utc"],
            "rendered_at_12h": format_local_12h(boot_data["server_time_utc"]),
        }
