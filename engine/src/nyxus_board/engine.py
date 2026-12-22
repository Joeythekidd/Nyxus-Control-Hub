"""Core ControlPlaneEngine: SQLite truth, Head leases, tickets, 3-party gate, 2-strike escalation."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import (
    DEFAULT_HEAD_TTL_SECONDS,
    DEFAULT_STALE_TICKET_SECONDS,
    DEFAULT_TICKET_TTL_SECONDS,
    DEFAULT_UNLOCK_TTL_SECONDS,
)
from .errors import (
    BoardError,
    ConflictError,
    DeletionBlockedError,
    DependencyError,
    GateViolationError,
    HeadLeaseError,
    LanePausedError,
    LockViolationError,
    NotFoundError,
    OwnerTTYRequiredError,
    PermissionDeniedError,
    SpecialistViolationError,
    StateTransitionError,
    StderrSuppressionError,
    StrikeLockoutError,
    TaskStagedError,
    ValidationError,
)
from .locks import detect_stderr_suppression, evaluate_locks_and_deletions
from .models import (
    ROLE_LANES,
    WILDCARD_LANE,
    derive_lane,
    max_tier,
    next_tier_up,
    normalize_lane,
    normalize_specialist_tag,
    resolve_model_tier,
    tier_rank,
    validate_tier,
)
from .schema import append_event, init_db, next_id, open_connection
from .timeutil import add_seconds_iso, parse_iso, utc_now
from .writegate import TIERS as _GATE_TIERS
from .writegate_engine import WriteGateMixin

_PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ZONE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")
_VALID_UNLOCK_ACTIONS = frozenset(
    {
        "unlock_path",
        "approve_delete",
        "waive_stage1_3party",
        "reassign_specialist",
        "approve_system",
    }
)


def health_argv(command: str) -> list[str]:
    """A health command as the program and arguments it is run with.

    The daemon runs these by itself, outside every agent's sandbox, so there is no shell in between and
    nothing that looks like shell syntax is accepted, quoted or not. Longer checks belong in a script.
    """
    if not isinstance(command, str):
        raise ValidationError("A health command must be text: a program and its arguments.")
    found = sorted(set(re.findall(r"[;&|<>()$`\n\r\0]", command)))
    if found:
        raise ValidationError(
            f"Health command {command!r} uses shell syntax ({' '.join(repr(c) for c in found)}). It is run "
            "without a shell: give one program and its arguments, or put the rest in a script.")
    try:
        words = shlex.split(command)
    except ValueError as exc:
        raise ValidationError(f"Health command {command!r} cannot be read: {exc}.") from exc
    if not words:
        raise ValidationError("A health command cannot be empty.")
    if re.match(r"[A-Za-z_]\w*=", words[0]):
        raise ValidationError(f"Health command {command!r} starts with a variable. Put `env` in front of it.")
    return [str(Path(w).expanduser()) if w.startswith("~/") else w for w in words]


def _command_list(field: str, value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise ValidationError(f"{field} must be a list of commands.")
    if field == "health_commands":
        for command in value:
            health_argv(command)
    return list(value)


# Every task state, in pipeline order (STAGED = created, waiting on dependencies).
PIPELINE_STATES: tuple[str, ...] = (
    "STAGED",
    "QUEUED",
    "BUILDING",
    "STAGE_1_VERIFY",
    "STAGE_2_HEAD",
    "LANDED",
    "HELD",
    "SUPERSEDED",
)
_TERMINAL_STATES = frozenset({"LANDED", "SUPERSEDED"})
# States in which a task's dependencies, lane and priority may still be rearranged.
_REARRANGEABLE_STATES = frozenset({"STAGED", "QUEUED", "HELD"})
# States from which a verifier ticket may be issued ahead of time (--prestage).
_VERIFIER_PRESTAGE_STATES = frozenset({"STAGED", "QUEUED", "BUILDING", "STAGE_1_VERIFY"})
# nyx-board-wait statuses that mean "there is something to do now".
QUEUE_READY_STATUSES = frozenset({"TICKET_READY", "VERIFY_READY", "HEAD_REVIEW_READY", "ALL_DONE"})
# One long-poll never blocks a daemon thread longer than this; callers loop.
MAX_QUEUE_WAIT_SECONDS = 25.0
_QUEUE_WAIT_TICK_SECONDS = 0.15


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


class ControlPlaneEngine(WriteGateMixin):
    """Thread-safe, transactionally enforced control plane backed by SQLite."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self._clock = clock
        self._lock = threading.RLock()
        # Queue Deck: waiters sleep on this and are woken by every commit.
        self._commit_cond = threading.Condition()
        self._commit_seq = 0
        self._closed = False
        self._queue_waiters: dict[int, dict[str, Any]] = {}
        self._queue_waiter_ids = 0
        self._conn = open_connection(self.db_path)
        try:
            init_db(self._conn)
        except Exception:
            self._conn.close()  # a failed schema upgrade must not leave the database held open
            raise
        self._write_gate_map()

    def close(self) -> None:
        with self._commit_cond:
            self._closed = True
            self._commit_cond.notify_all()
        with self._lock:
            self._conn.close()

    def _notify_commit(self) -> None:
        with self._commit_cond:
            self._commit_seq += 1
            self._commit_cond.notify_all()

    def _now(self) -> datetime:
        return self._clock()

    def _now_iso(self) -> str:
        return self._now().isoformat(timespec="seconds")

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        # Outermost commit done and the lock released: wake anyone waiting on the queue.
        self._notify_commit()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_project_row(self, project_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Project {project_id!r} not found.")
        return row

    def _format_project(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "repo_path": row["repo_path"],
            "live_repo_path": row["live_repo_path"],
            "live_subdir": row["live_subdir"],
            "target_machine": row["target_machine"],
            "live_branch": row["live_branch"],
            "ship_branch": row["ship_branch"],
            "remote_name": row["remote_name"],
            "remote_branch": row["remote_branch"],
            "public_compare_mode": row["public_compare_mode"] or "sha",
            "public_exclude_globs": json.loads(row["public_exclude_globs_json"] or "[]"),
            "require_ticket_for_commits": bool(row["require_ticket_for_commits"]),
            "live_restart_cmd": row["live_restart_cmd"],
            "gate_commands": json.loads(row["gate_commands_json"]),
            "health_commands": json.loads(row["health_commands_json"]),
            "state_dir": row["state_dir"],
            "tier": row["tier"],
            "write_gate": row["write_gate"],
            "extra_roots": json.loads(row["extra_roots_json"] or "[]"),
            "default_head_ttl_seconds": row["default_head_ttl_seconds"],
            "last_reconciled_at": row["last_reconciled_at"],
            "last_sync": json.loads(row["last_sync_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _format_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "title": row["title"],
            "description": row["description"],
            "state": row["state"],
            "priority": row["priority"],
            "required_tier": row["required_tier"],
            "min_tier_override": row["min_tier_override"],
            "effective_min_tier": max_tier(row["required_tier"], row["min_tier_override"]),
            "specialist_tag": row["specialist_tag"],
            "cycle_number": row["cycle_number"],
            "strike_count": row["strike_count"],
            "locked_out_agents": json.loads(row["locked_out_agents_json"]),
            "locked_out_tiers": json.loads(row["locked_out_tiers_json"]),
            "requires_owner_escalation": bool(row["requires_owner_escalation"]),
            "hold_reason": row["hold_reason"],
            "reality_evidence": row["reality_evidence"],
            "close_evidence": row["close_evidence"],
            "target_paths": json.loads(row["target_paths_json"]),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "landed_commit_sha": row["landed_commit_sha"],
            "landed_at": row["landed_at"],
            "sync_live_sha": row["sync_live_sha"],
            "sync_local_sha": row["sync_local_sha"],
            "sync_github_sha": row["sync_github_sha"],
            "depends_on": json.loads(row["depends_on_json"] or "[]"),
            "lane": self._task_lane(row),
        }

    @staticmethod
    def _task_lane(row: sqlite3.Row) -> str:
        """A task's lane: the one it names, else derived from its specialist tag (default `opus`)."""
        return row["lane"] or derive_lane(row["specialist_tag"], row["required_tier"])

    def _format_ticket(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "task_id": row["task_id"],
            "role": row["role"],
            "cycle_number": row["cycle_number"],
            "issued_by_head_session": row["issued_by_head_session"],
            "allowed_model": row["allowed_model"],
            "required_tier": row["required_tier"],
            "assigned_agent_id": row["assigned_agent_id"],
            "assigned_model": row["assigned_model"],
            "assigned_tier": row["assigned_tier"],
            "specialist_tag": row["specialist_tag"],
            "worktree_path": row["worktree_path"],
            "branch_name": row["branch_name"],
            "allowed_read_globs": json.loads(row["allowed_read_globs_json"]),
            "allowed_write_globs": json.loads(row["allowed_write_globs_json"]),
            "status": row["status"],
            "commit_sha": row["commit_sha"],
            "diff_summary": row["diff_summary"],
            "touched_paths": json.loads(row["touched_paths_json"]),
            "deleted_paths": json.loads(row["deleted_paths_json"]),
            "used_unlock_tokens": json.loads(row["used_unlock_tokens_json"]),
            "waiver_token": row["waiver_token"],
            "last_heartbeat_at": row["last_heartbeat_at"],
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _format_verification(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "task_id": row["task_id"],
            "ticket_id": row["ticket_id"],
            "stage": row["stage"],
            "cycle_number": row["cycle_number"],
            "verifier_agent_id": row["verifier_agent_id"],
            "verifier_model": row["verifier_model"],
            "verifier_tier": row["verifier_tier"],
            "verdict": row["verdict"],
            "summary": row["summary"],
            "checks": json.loads(row["checks_json"]),
            "diff_commit_sha": row["diff_commit_sha"],
            "waiver_token": row["waiver_token"],
            "created_at": row["created_at"],
        }

    def _format_unlock_token(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "token": row["token"],
            "project_id": row["project_id"],
            "task_id": row["task_id"],
            "action_type": row["action_type"],
            "target_patterns": json.loads(row["target_patterns_json"]),
            "reason": row["reason"],
            "issued_by": row["issued_by"],
            "single_use": bool(row["single_use"]),
            "used_count": row["used_count"],
            "consumed_by_ticket_id": row["consumed_by_ticket_id"],
            "expires_at": row["expires_at"],
            "revoked_at": row["revoked_at"],
            "created_at": row["created_at"],
        }

    def _require_owner_tty(self, owner_tty: bool, action: str) -> None:
        if not owner_tty:
            raise OwnerTTYRequiredError(
                f"Action {action!r} is strictly restricted to interactive Owner TTY use "
                "(never permitted via MCP or non-interactive agent shells)."
            )

    def _expire_stale_leases_in_tx(self, project_id: str | None = None) -> list[dict[str, Any]]:
        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        if project_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM leases WHERE status = 'ACTIVE' AND project_id = ?",
                (project_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM leases WHERE status = 'ACTIVE'"
            ).fetchall()

        expired: list[dict[str, Any]] = []
        for row in rows:
            if parse_iso(row["expires_at"]) <= now:
                self._conn.execute(
                    """
                    UPDATE leases
                    SET status = 'EXPIRED', released_at = ?, release_reason = 'Missed heartbeat TTL'
                    WHERE id = ?
                    """,
                    (now_iso, row["id"]),
                )
                append_event(
                    self._conn,
                    project_id=row["project_id"],
                    actor_type="system",
                    actor_id="system",
                    event_type="HEAD_LEASE_EXPIRED",
                    entity_type="lease",
                    entity_id=row["id"],
                    payload={
                        "agent_id": row["agent_id"],
                        "model": row["model"],
                        "expired_at": row["expires_at"],
                    },
                    created_at=now_iso,
                )
                self._post_system_message_in_tx(
                    project_id=row["project_id"],
                    channel="handoff",
                    body=(
                        f"Head lease {row['id']} for {row['agent_id']} ({row['model']}) "
                        "expired after missed heartbeat. Board is open for next Head sign-in."
                    ),
                    created_at=now_iso,
                )
                expired.append(dict(row))
        return expired

    def _post_system_message_in_tx(
        self,
        *,
        project_id: str,
        body: str,
        channel: str = "board",
        task_id: str | None = None,
        created_at: str | None = None,
    ) -> int:
        ts = created_at or self._now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO messages (project_id, task_id, author_role, author_id, model, channel, body, created_at)
            VALUES (?, ?, 'system', 'system', NULL, ?, ?, ?)
            """,
            (project_id, task_id, channel, body, ts),
        )
        return int(cur.lastrowid)

    def _create_alert_in_tx(
        self,
        *,
        project_id: str,
        alert_type: str,
        severity: str,
        summary: str,
        details: dict[str, Any],
        fingerprint: str | None = None,
        created_at: str | None = None,
    ) -> str:
        ts = created_at or self._now_iso()
        alert_id = next_id(self._conn, "ALR")
        self._conn.execute(
            """
            INSERT INTO drift_alerts (
                id, project_id, alert_type, fingerprint, severity, summary, details_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (
                alert_id,
                project_id,
                alert_type,
                fingerprint,
                severity,
                summary,
                json.dumps(details, sort_keys=True),
                ts,
            ),
        )
        append_event(
            self._conn,
            project_id=project_id,
            actor_type="system",
            actor_id="system",
            event_type="DRIFT_ALERT_OPENED",
            entity_type="drift_alert",
            entity_id=alert_id,
            payload={"alert_type": alert_type, "severity": severity, "summary": summary, **details},
            created_at=ts,
        )
        return alert_id

    def _auto_renew_head_in_tx(self, project_id: str, agent_id: str | None) -> dict[str, Any] | None:
        """Auto-renew active Head lease heartbeat whenever the active Head calls any board command/MCP tool."""
        self._expire_stale_leases_in_tx(project_id)
        if not agent_id:
            return None
        row = self._conn.execute(
            "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
            (project_id,),
        ).fetchone()
        if row is None or row["agent_id"] != agent_id:
            return None
        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        new_exp = add_seconds_iso(now, int(row["ttl_seconds"]))
        self._conn.execute(
            "UPDATE leases SET last_heartbeat_at = ?, expires_at = ? WHERE id = ?",
            (now_iso, new_exp, row["id"]),
        )
        updated = self._conn.execute("SELECT * FROM leases WHERE id = ?", (row["id"],)).fetchone()
        return dict(updated) if updated else None

    def _require_active_head_in_tx(self, project_id: str, agent_id: str | None) -> dict[str, Any]:
        self._expire_stale_leases_in_tx(project_id)
        if not agent_id or not agent_id.strip():
            raise HeadLeaseError(
                f"Active Head session agent_id is required for project {project_id!r}."
            )
        row = self._conn.execute(
            "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
            (project_id,),
        ).fetchone()
        if row is None:
            raise HeadLeaseError(
                f"No active Head lease for project {project_id!r}. Sign in with claim-head first."
            )
        if row["agent_id"] != agent_id:
            raise HeadLeaseError(
                f"Project {project_id!r} Head lease is currently held by {row['agent_id']!r} "
                f"({row['model']}), not {agent_id!r}.",
                details={
                    "active_head_agent_id": row["agent_id"],
                    "active_head_model": row["model"],
                    "expires_at": row["expires_at"],
                },
            )
        renewed = self._auto_renew_head_in_tx(project_id, agent_id)
        assert renewed is not None
        return renewed

    def _active_locks_for_project_in_tx(self, project_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM locks
            WHERE active = 1 AND (project_id IS NULL OR project_id = ?)
            ORDER BY CASE WHEN project_id IS NULL THEN 0 ELSE 1 END, zone, id
            """,
            (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _resolve_valid_unlock_tokens_in_tx(
        self,
        *,
        project_id: str,
        task_id: str | None = None,
        ticket_id: str | None = None,
        explicit_tokens: list[str] | None = None,
        action_type: str | None = None,
    ) -> list[dict[str, Any]]:
        now = self._now()
        selected: list[dict[str, Any]] = []

        def _is_consumed_elsewhere(row: sqlite3.Row) -> bool:
            if not row["single_use"] or row["used_count"] < 1:
                return False
            if ticket_id is not None and row["consumed_by_ticket_id"] == ticket_id:
                return False
            return True

        if explicit_tokens:
            for tok in explicit_tokens:
                row = self._conn.execute(
                    "SELECT * FROM unlock_tokens WHERE token = ?", (tok,)
                ).fetchone()
                if row is None:
                    raise PermissionDeniedError(f"Unknown unlock token {tok!r}.")
                if row["project_id"] != project_id:
                    raise PermissionDeniedError(
                        f"Unlock token {tok!r} is scoped to project {row['project_id']!r}, not {project_id!r}."
                    )
                if row["revoked_at"] is not None:
                    raise PermissionDeniedError(f"Unlock token {tok!r} has been revoked.")
                if parse_iso(row["expires_at"]) <= now:
                    raise PermissionDeniedError(f"Unlock token {tok!r} has expired.")
                if _is_consumed_elsewhere(row):
                    raise PermissionDeniedError(f"Single-use unlock token {tok!r} was already consumed.")
                if row["task_id"] is not None and task_id is not None and row["task_id"] != task_id:
                    raise PermissionDeniedError(
                        f"Unlock token {tok!r} is scoped to task {row['task_id']!r}, not {task_id!r}."
                    )
                if action_type is not None and row["action_type"] != action_type:
                    raise PermissionDeniedError(
                        f"Unlock token {tok!r} has action_type {row['action_type']!r}, expected {action_type!r}."
                    )
                selected.append(self._format_unlock_token(row))

        # Also include active tokens explicitly bound to this exact task_id (if task_id provided)
        if task_id is not None:
            rows = self._conn.execute(
                """
                SELECT * FROM unlock_tokens
                WHERE project_id = ? AND task_id = ? AND revoked_at IS NULL
                """,
                (project_id, task_id),
            ).fetchall()
            seen = {t["token"] for t in selected}
            for row in rows:
                if row["token"] in seen:
                    continue
                if parse_iso(row["expires_at"]) <= now:
                    continue
                if _is_consumed_elsewhere(row):
                    continue
                if action_type is not None and row["action_type"] != action_type:
                    continue
                selected.append(self._format_unlock_token(row))
        return selected

    def _consume_unlock_tokens_in_tx(self, token_ids: list[str], *, ticket_id: str | None = None) -> None:
        for tok in token_ids:
            self._conn.execute(
                """
                UPDATE unlock_tokens
                SET used_count = used_count + 1,
                    consumed_by_ticket_id = COALESCE(consumed_by_ticket_id, ?)
                WHERE token = ?
                """,
                (ticket_id, tok),
            )

    def _validate_checks_rule10(self, checks: list[dict[str, Any]] | None, *, verdict: str) -> list[dict[str, Any]]:
        if not isinstance(checks, list) or len(checks) == 0:
            raise ValidationError(
                "Rule 10 requires at least one real check entry ({command, exit_code, output}) "
                "with measured execution output."
            )
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(checks):
            if not isinstance(item, dict):
                raise ValidationError(f"Check entry #{idx + 1} must be an object.")
            cmd = str(item.get("command", "")).strip()
            if not cmd:
                raise ValidationError(f"Check entry #{idx + 1} is missing a non-empty 'command'.")
            if "exit_code" not in item or not isinstance(item["exit_code"], int) or isinstance(item["exit_code"], bool):
                raise ValidationError(f"Check entry #{idx + 1} must include integer 'exit_code'.")
            exit_code = int(item["exit_code"])
            output = str(item.get("output", ""))

            if verdict == "PASS":
                suppressed = detect_stderr_suppression(cmd)
                if suppressed is not None:
                    raise StderrSuppressionError(
                        f"Rule 10 violation: check command #{idx + 1} suppresses stderr via {suppressed!r} "
                        f"({cmd!r}). Never report a check as passing while discarding stderr."
                    )
                if exit_code != 0:
                    raise ValidationError(
                        f"Rule 10 violation: cannot submit PASS verdict with failing check #{idx + 1} "
                        f"(command={cmd!r}, exit_code={exit_code})."
                    )
            normalized.append(
                {
                    "command": cmd,
                    "exit_code": exit_code,
                    "output": output,
                }
            )
        return normalized

    # ------------------------------------------------------------------
    # Queue Deck helpers: dependencies, staging, lanes, pre-staged tickets
    # ------------------------------------------------------------------

    def _clean_dependency_ids(self, depends_on: list[str] | None) -> list[str]:
        if depends_on is None:
            return []
        if isinstance(depends_on, str) or not isinstance(depends_on, (list, tuple)):
            raise DependencyError("depends_on must be a list of task IDs.")
        cleaned: list[str] = []
        for raw in depends_on:
            dep = str(raw).strip()
            if not dep:
                raise DependencyError("depends_on contains an empty task ID.")
            if dep not in cleaned:
                cleaned.append(dep)
        return cleaned

    def _validate_dependencies_in_tx(
        self,
        *,
        project_id: str,
        task_id: str | None,
        depends_on: list[str] | None,
    ) -> list[str]:
        """Check a depends_on list: same project, existing, not itself, no cycle, none SUPERSEDED."""
        deps = self._clean_dependency_ids(depends_on)
        if not deps:
            return []
        rows = self._conn.execute(
            "SELECT id, state, depends_on_json FROM tasks WHERE project_id = ?", (project_id,)
        ).fetchall()
        by_id = {r["id"]: r for r in rows}
        for dep in deps:
            if task_id is not None and dep == task_id:
                raise DependencyError(
                    f"Task {task_id!r} cannot depend on itself.",
                    code="DEPENDENCY_CYCLE",
                    details={"cycle": [task_id, task_id]},
                )
            if dep not in by_id:
                other = self._conn.execute("SELECT project_id FROM tasks WHERE id = ?", (dep,)).fetchone()
                if other is not None:
                    raise DependencyError(
                        f"Dependency {dep!r} belongs to project {other['project_id']!r}, not {project_id!r}. "
                        "A task can only depend on tasks in its own project.",
                        details={"dependency": dep},
                    )
                raise DependencyError(
                    f"Unknown dependency {dep!r}: no such task in project {project_id!r}.",
                    details={"dependency": dep},
                )
            if by_id[dep]["state"] == "SUPERSEDED":
                raise DependencyError(
                    f"Dependency {dep!r} is SUPERSEDED and can never land. Depend on the task that replaced it.",
                    details={"dependency": dep},
                )
        if task_id is not None:
            # A cycle exists if this task can be reached again by following depends_on from a dependency.
            for start in deps:
                stack: list[tuple[str, list[str]]] = [(start, [task_id, start])]
                seen: set[str] = set()
                while stack:
                    node, path = stack.pop()
                    if node in seen:
                        continue
                    seen.add(node)
                    node_row = by_id.get(node)
                    if node_row is None:
                        continue
                    for nxt in json.loads(node_row["depends_on_json"] or "[]"):
                        if nxt == task_id:
                            raise DependencyError(
                                f"Dependency cycle: {' -> '.join([*path, task_id])}.",
                                code="DEPENDENCY_CYCLE",
                                details={"cycle": [*path, task_id]},
                            )
                        stack.append((nxt, [*path, nxt]))
        return deps

    def _dependency_status_in_tx(self, depends_on: list[str]) -> tuple[list[str], list[str]]:
        """(waiting_on, blocked_by): dependencies not LANDED yet, and those that never will be (SUPERSEDED)."""
        if not depends_on:
            return [], []
        marks = ",".join("?" for _ in depends_on)
        states = {
            r["id"]: r["state"]
            for r in self._conn.execute(f"SELECT id, state FROM tasks WHERE id IN ({marks})", depends_on).fetchall()
        }
        waiting = [d for d in depends_on if states.get(d) != "LANDED"]
        blocked = [d for d in depends_on if states.get(d) in ("SUPERSEDED", None)]
        return waiting, blocked

    def _lane_pause_row_in_tx(self, project_id: str, lane: str) -> sqlite3.Row | None:
        row = self._conn.execute(
            "SELECT * FROM lane_pauses WHERE project_id = ? AND lane = ? AND paused = 1",
            (project_id, lane),
        ).fetchone()
        return row

    def _require_lane_open_in_tx(self, project_id: str, lane: str, *, what: str) -> None:
        """A paused lane hands out nothing: refuse while the Owner's pause is in force."""
        row = self._lane_pause_row_in_tx(project_id, lane)
        if row is not None:
            reason = f" Reason: {row['reason']}" if row["reason"] else ""
            raise LanePausedError(
                f"Lane {lane!r} of project {project_id!r} is paused by the Owner; {what} is refused "
                f"until `nyx-board queue resume --project {project_id} --lane {lane} --owner`.{reason}",
                details={
                    "project_id": project_id,
                    "lane": lane,
                    "pause_reason": row["reason"],
                    "paused_at": row["paused_at"],
                },
            )

    @staticmethod
    def _ticket_ttl_seconds(tk_row: sqlite3.Row) -> int:
        try:
            ttl = int((parse_iso(tk_row["expires_at"]) - parse_iso(tk_row["created_at"])).total_seconds())
        except (TypeError, ValueError):
            ttl = DEFAULT_TICKET_TTL_SECONDS
        return ttl if ttl > 0 else DEFAULT_TICKET_TTL_SECONDS

    @staticmethod
    def _ticket_is_dormant(tk_row: Any, task_state: str | None) -> bool:
        """An ISSUED ticket handed out ahead of time whose moment has not come yet.

        Builder: the task is still STAGED. Verifier: the build is not submitted yet.
        A dormant ticket cannot be taken and its time-to-live clock does not run;
        the clock starts when it becomes takeable.
        """
        if tk_row["status"] != "ISSUED" or task_state is None:
            return False
        if tk_row["role"] == "builder":
            return task_state == "STAGED"
        return task_state in ("STAGED", "QUEUED", "BUILDING")

    def _restart_ticket_clock_in_tx(self, tk_row: sqlite3.Row, *, now: datetime) -> str:
        """A pre-staged ticket just became takeable: give it its full time-to-live from now."""
        now_iso = now.isoformat(timespec="seconds")
        exp_iso = add_seconds_iso(now, self._ticket_ttl_seconds(tk_row))
        self._conn.execute(
            "UPDATE tickets SET expires_at = ?, last_heartbeat_at = ?, updated_at = ? WHERE id = ?",
            (exp_iso, now_iso, now_iso, tk_row["id"]),
        )
        return exp_iso

    def _open_ticket_in_tx(self, task_id: str, role: str, *, status: str = "ISSUED") -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM tickets WHERE task_id = ? AND role = ? AND status = ? ORDER BY created_at DESC LIMIT 1",
            (task_id, role, status),
        ).fetchone()

    def _unstage_ready_tasks_in_tx(
        self,
        *,
        project_id: str,
        unlocked_by: str | None,
        actor_type: str,
        actor_id: str,
        now: datetime,
        only_task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Flip every STAGED task whose dependencies have all LANDED to QUEUED.

        Runs inside the transaction that changed things (the landing itself, or a
        dependency edit), so a task is never left STAGED with nothing to wait for.
        """
        now_iso = now.isoformat(timespec="seconds")
        if only_task_id is not None:
            staged = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND state = 'STAGED'", (only_task_id,)
            ).fetchall()
        else:
            staged = self._conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND state = 'STAGED' ORDER BY priority ASC, created_at ASC, id ASC",
                (project_id,),
            ).fetchall()
        unlocked: list[dict[str, Any]] = []
        for row in staged:
            deps = json.loads(row["depends_on_json"] or "[]")
            waiting, _blocked = self._dependency_status_in_tx(deps)
            if waiting:
                continue
            self._conn.execute(
                "UPDATE tasks SET state = 'QUEUED', updated_at = ? WHERE id = ? AND state = 'STAGED'",
                (now_iso, row["id"]),
            )
            ticket_id: str | None = None
            tk_row = self._open_ticket_in_tx(row["id"], "builder")
            if tk_row is not None:
                ticket_id = tk_row["id"]
                self._restart_ticket_clock_in_tx(tk_row, now=now)
            lane = self._task_lane(row)
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_UNSTAGED",
                entity_type="task",
                entity_id=row["id"],
                payload={
                    "reason": "DEPENDENCIES_MET",
                    "unlocked_by": unlocked_by,
                    "depends_on": deps,
                    "lane": lane,
                    "prestaged_ticket_id": ticket_id,
                },
                created_at=now_iso,
            )
            via = f"landing of {unlocked_by}" if unlocked_by else "a dependency change"
            ready = f"; pre-staged ticket {ticket_id} is ready to take" if ticket_id else "; no ticket pre-staged yet"
            self._post_system_message_in_tx(
                project_id=project_id,
                task_id=row["id"],
                body=f"{row['id']} unlocked by {via}: STAGED -> QUEUED in lane [{lane}]{ready}.",
                created_at=now_iso,
            )
            unlocked.append({"id": row["id"], "lane": lane, "ticket": ticket_id, "unlocked_by": unlocked_by})
        return unlocked

    def _flag_superseded_dependency_in_tx(self, *, task_row: sqlite3.Row, now_iso: str) -> list[str]:
        """A task was closed SUPERSEDED: tasks waiting on it stay STAGED, and Head is told."""
        project_id = task_row["project_id"]
        dependants = [
            r
            for r in self._conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND state NOT IN ('LANDED', 'SUPERSEDED') ORDER BY id",
                (project_id,),
            ).fetchall()
            if task_row["id"] in json.loads(r["depends_on_json"] or "[]")
        ]
        if not dependants:
            return []
        ids = [r["id"] for r in dependants]
        for dep_row in dependants:
            append_event(
                self._conn,
                project_id=project_id,
                actor_type="system",
                actor_id="system",
                event_type="DEPENDENCY_SUPERSEDED",
                entity_type="task",
                entity_id=dep_row["id"],
                payload={
                    "superseded_task_id": task_row["id"],
                    "state": dep_row["state"],
                    "depends_on": json.loads(dep_row["depends_on_json"] or "[]"),
                    "note": "Stays blocked until Head edits its dependencies or closes it.",
                },
                created_at=now_iso,
            )
        self._create_alert_in_tx(
            project_id=project_id,
            alert_type="DEPENDENCY_SUPERSEDED",
            severity="warn",
            summary=(
                f"{task_row['id']} was closed SUPERSEDED but {', '.join(ids)} still depend(s) on it: "
                "kept blocked, not unlocked. Head: re-point or drop the dependency "
                "(`nyx-board task depends`) or supersede the dependant."
            ),
            details={"superseded_task_id": task_row["id"], "blocked_task_ids": ids},
            created_at=now_iso,
        )
        self._post_system_message_in_tx(
            project_id=project_id,
            task_id=task_row["id"],
            channel="alert",
            body=(
                f"{task_row['id']} closed SUPERSEDED while {', '.join(ids)} depend(s) on it. "
                "They stay blocked (a superseded dependency never unlocks anything) until Head decides."
            ),
            created_at=now_iso,
        )
        return ids

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    def create_project(
        self,
        *,
        project_id: str,
        name: str,
        repo_path: str,
        live_repo_path: str | None = None,
        live_subdir: str | None = None,
        target_machine: str | None = None,
        live_branch: str = "main",
        ship_branch: str = "main",
        remote_name: str = "origin",
        remote_branch: str = "main",
        public_compare_mode: str = "sha",
        public_exclude_globs: list[str] | None = None,
        require_ticket_for_commits: bool = False,
        live_restart_cmd: str | None = None,
        gate_commands: list[str] | None = None,
        health_commands: list[str] | None = None,
        state_dir: str | None = None,
        default_head_ttl_seconds: int = DEFAULT_HEAD_TTL_SECONDS,
        actor_id: str = "owner",
        tier: str = "governed",
        default_locks: list[dict[str, Any]] | None = None,
        owner_tty: bool | None = None,
    ) -> dict[str, Any]:
        """Register a project. The daemon passes `owner_tty` for every caller; None is a call from inside this process.

        `gate_commands` run in the shell of whoever commits or merges. `health_commands` run in the
        daemon, so a caller that is not the Owner cannot bring any.
        """
        if tier not in _GATE_TIERS:
            raise ValidationError(f"tier must be one of {', '.join(_GATE_TIERS)}.")
        gates = _command_list("gate_commands", gate_commands or [])
        probes = _command_list("health_commands", health_commands or [])
        if probes and owner_tty is False:
            raise OwnerTTYRequiredError(
                "Health commands are run by the board's daemon, so only the Owner sets them. Create the project "
                "without them, then run: nyx-board project update <id> --owner --health-cmd '...'")
        starter_locks = self._validate_starter_locks(default_locks)
        slug = project_id.strip().lower()
        if not _PROJECT_ID_RE.fullmatch(slug):
            raise ValidationError(
                f"Invalid project_id {project_id!r}. Use lowercase letters, digits, '-' or '_'."
            )
        if not name.strip():
            raise ValidationError("Project name cannot be empty.")
        if not repo_path.strip():
            raise ValidationError("Project repo_path cannot be empty.")
        if default_head_ttl_seconds <= 0:
            raise ValidationError("default_head_ttl_seconds must be positive.")
        pub_mode = public_compare_mode.strip().lower()
        if pub_mode not in {"sha", "tree"}:
            raise ValidationError("public_compare_mode must be 'sha' or 'tree'.")
        cleaned_subdir = live_subdir.strip().strip("/") if live_subdir and live_subdir.strip() else None

        resolved_repo = str(Path(repo_path).expanduser().resolve())
        resolved_live_repo = str(Path(live_repo_path).expanduser().resolve()) if live_repo_path else None
        resolved_state = (
            str(Path(state_dir).expanduser().resolve())
            if state_dir
            else str((self.db_path.parent / "projects" / slug).resolve())
        )
        now_iso = self._now_iso()

        with self._tx():
            existing = self._conn.execute("SELECT 1 FROM projects WHERE id = ?", (slug,)).fetchone()
            if existing is not None:
                raise ConflictError(f"Project {slug!r} already exists.")
            self._conn.execute(
                """
                INSERT INTO projects (
                    id, name, repo_path, live_repo_path, live_subdir, target_machine,
                    live_branch, ship_branch, remote_name, remote_branch,
                    public_compare_mode, public_exclude_globs_json, require_ticket_for_commits,
                    live_restart_cmd, gate_commands_json, health_commands_json,
                    state_dir, default_head_ttl_seconds, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    name.strip(),
                    resolved_repo,
                    resolved_live_repo,
                    cleaned_subdir,
                    target_machine.strip() if target_machine else None,
                    live_branch.strip(),
                    ship_branch.strip(),
                    remote_name.strip(),
                    remote_branch.strip(),
                    pub_mode,
                    json.dumps(list(public_exclude_globs or [])),
                    int(bool(require_ticket_for_commits)),
                    live_restart_cmd.strip() if live_restart_cmd else None,
                    json.dumps(gates),
                    json.dumps(probes),
                    resolved_state,
                    int(default_head_ttl_seconds),
                    now_iso,
                    now_iso,
                ),
            )
            append_event(
                self._conn,
                project_id=slug,
                actor_type="owner" if actor_id == "owner" else "head",
                actor_id=actor_id,
                event_type="PROJECT_CREATED",
                entity_type="project",
                entity_id=slug,
                payload={"name": name.strip(), "repo_path": resolved_repo, "target_machine": target_machine},
                created_at=now_iso,
            )
            if tier != "governed":
                self._conn.execute("UPDATE projects SET tier = ? WHERE id = ?", (tier, slug))
            # Starter locks are written in the same transaction as the project, so a
            # project never exists (even briefly) without the locks it was created with.
            # Locks only restrict; they can never widen what an agent may touch.
            for lock in starter_locks:
                lock_id = next_id(self._conn, "LCK")
                self._conn.execute(
                    """
                    INSERT INTO locks (
                        id, project_id, zone, pattern, requires_flagship,
                        specialist_tag, description, active, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, ?, 1, ?, ?)
                    """,
                    (lock_id, slug, lock["zone"], lock["pattern"], int(lock["requires_flagship"]),
                     lock["description"], actor_id, now_iso),
                )
                append_event(
                    self._conn,
                    project_id=slug,
                    actor_type="owner" if actor_id == "owner" else "head",
                    actor_id=actor_id,
                    event_type="LOCK_ADDED",
                    entity_type="lock",
                    entity_id=lock_id,
                    payload={"zone": lock["zone"], "pattern": lock["pattern"], "starter": True},
                    created_at=now_iso,
                )
            created = self._format_project(self._get_project_row(slug))
            created["starter_locks"] = [{"zone": lk["zone"], "pattern": lk["pattern"]} for lk in starter_locks]
        self._write_gate_map()
        return created

    @staticmethod
    def _validate_starter_locks(raw: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """Normalise the optional starter locks passed to create_project."""
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValidationError("default_locks must be a list of {zone, pattern} objects.")
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                raise ValidationError("Each default lock must be an object with 'zone' and 'pattern'.")
            zone = str(item.get("zone") or "").strip().upper()
            pattern = str(item.get("pattern") or "").strip()
            if not _ZONE_RE.fullmatch(zone):
                raise ValidationError(
                    f"Invalid lock zone {zone!r}. Use uppercase letters, digits, '-' or '_' (e.g. DESIGN, SECRETS, SYSTEM)."
                )
            if not pattern:
                raise ValidationError("Lock pattern cannot be empty.")
            if pattern in seen:
                continue
            seen.add(pattern)
            cleaned.append({
                "zone": zone,
                "pattern": pattern,
                "description": str(item.get("description") or "").strip(),
                "requires_flagship": bool(item.get("requires_flagship")) or zone == "SYSTEM",
            })
        return cleaned

    def update_project(
        self,
        *,
        project_id: str,
        agent_id: str | None = None,
        owner_tty: bool = False,
        **updates: Any,
    ) -> dict[str, Any]:
        allowed_fields = {
            "name",
            "repo_path",
            "live_repo_path",
            "live_subdir",
            "target_machine",
            "live_branch",
            "ship_branch",
            "remote_name",
            "remote_branch",
            "public_compare_mode",
            "public_exclude_globs",
            "require_ticket_for_commits",
            "live_restart_cmd",
            "gate_commands",
            "health_commands",
            "state_dir",
            "default_head_ttl_seconds",
        }
        unknown = set(updates) - allowed_fields
        if unknown:
            raise ValidationError(f"Unsupported project update fields: {sorted(unknown)}")
        # Holding the Head lease is a name anyone on the socket can claim. It does not choose what runs.
        commands = [k for k in ("gate_commands", "health_commands") if updates.get(k) is not None]
        if commands:
            self._require_owner_tty(owner_tty, f"set {' and '.join(commands)}")

        with self._tx():
            self._get_project_row(project_id)
            if not owner_tty:
                self._require_active_head_in_tx(project_id, agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)

            cols: list[str] = []
            vals: list[Any] = []
            for key, val in updates.items():
                if val is None and key not in {"target_machine", "live_restart_cmd", "live_repo_path", "live_subdir"}:
                    continue
                if key in ("gate_commands", "health_commands"):
                    cols.append(f"{key}_json = ?")
                    vals.append(json.dumps(_command_list(key, val)))
                elif key == "public_exclude_globs":
                    cols.append("public_exclude_globs_json = ?")
                    vals.append(json.dumps(list(val)))
                elif key == "public_compare_mode":
                    m = str(val).strip().lower()
                    if m not in {"sha", "tree"}:
                        raise ValidationError("public_compare_mode must be 'sha' or 'tree'.")
                    cols.append("public_compare_mode = ?")
                    vals.append(m)
                elif key == "require_ticket_for_commits":
                    cols.append("require_ticket_for_commits = ?")
                    vals.append(int(bool(val)))
                elif key == "live_subdir":
                    cols.append("live_subdir = ?")
                    vals.append(val.strip().strip("/") if val and str(val).strip() else None)
                elif key == "repo_path":
                    cols.append("repo_path = ?")
                    vals.append(str(Path(val).expanduser().resolve()))
                elif key == "live_repo_path":
                    cols.append("live_repo_path = ?")
                    vals.append(str(Path(val).expanduser().resolve()) if val else None)
                elif key == "state_dir":
                    cols.append("state_dir = ?")
                    vals.append(str(Path(val).expanduser().resolve()))
                elif key == "default_head_ttl_seconds":
                    if int(val) <= 0:
                        raise ValidationError("default_head_ttl_seconds must be positive.")
                    cols.append("default_head_ttl_seconds = ?")
                    vals.append(int(val))
                else:
                    cols.append(f"{key} = ?")
                    vals.append(val)

            if cols:
                now_iso = self._now_iso()
                cols.append("updated_at = ?")
                vals.append(now_iso)
                vals.append(project_id)
                self._conn.execute(f"UPDATE projects SET {', '.join(cols)} WHERE id = ?", vals)
                append_event(
                    self._conn,
                    project_id=project_id,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_type="PROJECT_UPDATED",
                    entity_type="project",
                    entity_id=project_id,
                    payload=updates,
                    created_at=now_iso,
                )
            updated_project = self._format_project(self._get_project_row(project_id))
        self._write_gate_map()
        return updated_project

    def list_projects(self) -> list[dict[str, Any]]:
        with self._tx():
            self._expire_stale_leases_in_tx()
            rows = self._conn.execute("SELECT * FROM projects ORDER BY id ASC").fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                proj = self._format_project(row)
                lease = self._conn.execute(
                    "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                    (row["id"],),
                ).fetchone()
                proj["active_head"] = _row_to_dict(lease)
                out.append(proj)
            return out

    def get_project(self, project_id: str) -> dict[str, Any]:
        with self._tx():
            self._expire_stale_leases_in_tx(project_id)
            proj = self._format_project(self._get_project_row(project_id))
            lease = self._conn.execute(
                "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                (project_id,),
            ).fetchone()
            proj["active_head"] = _row_to_dict(lease)
            return proj

    # ------------------------------------------------------------------
    # Rules & Model Tiers
    # ------------------------------------------------------------------

    def list_rules(self, *, project_id: str | None = None, include_inactive: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            scopes = ["global"]
            if project_id:
                scopes.append(f"project:{project_id}")
            placeholders = ",".join("?" for _ in scopes)
            active_clause = "" if include_inactive else "AND active = 1"
            rows = self._conn.execute(
                f"""
                SELECT * FROM rules
                WHERE scope IN ({placeholders}) {active_clause}
                ORDER BY CASE WHEN scope = 'global' THEN 0 ELSE 1 END, rule_number ASC
                """,
                scopes,
            ).fetchall()
            return [dict(r) for r in rows]

    def add_project_rule(
        self,
        *,
        project_id: str,
        rule_number: int,
        category: str,
        title: str,
        body: str,
        enforcement: str = "policy",
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        if enforcement not in {"hard", "policy"}:
            raise ValidationError("enforcement must be 'hard' or 'policy'.")
        if rule_number <= 0:
            raise ValidationError("rule_number must be positive.")
        if not title.strip() or not body.strip():
            raise ValidationError("Rule title and body cannot be empty.")

        with self._tx():
            self._get_project_row(project_id)
            if not owner_tty:
                self._require_active_head_in_tx(project_id, agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            scope = f"project:{project_id}"
            now_iso = self._now_iso()
            try:
                self._conn.execute(
                    """
                    INSERT INTO rules (
                        rule_number, scope, category, title, body,
                        enforcement, active, immutable_core, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
                    """,
                    (
                        int(rule_number),
                        scope,
                        category.strip().lower(),
                        title.strip(),
                        body.strip(),
                        enforcement,
                        actor_id,
                        now_iso,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Rule #{rule_number} already exists in scope {scope!r}."
                ) from exc
            row = self._conn.execute(
                "SELECT * FROM rules WHERE scope = ? AND rule_number = ?",
                (scope, int(rule_number)),
            ).fetchone()
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="RULE_ADDED",
                entity_type="rule",
                entity_id=str(row["id"]),
                payload={"scope": scope, "rule_number": rule_number, "title": title.strip()},
                created_at=now_iso,
            )
            return dict(row)

    def update_rule(
        self,
        *,
        rule_number: int,
        scope: str = "global",
        title: str | None = None,
        body: str | None = None,
        active: bool | None = None,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute(
                "SELECT * FROM rules WHERE scope = ? AND rule_number = ?",
                (scope, int(rule_number)),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Rule #{rule_number} in scope {scope!r} not found.")

            if row["immutable_core"] or scope == "global":
                self._require_owner_tty(owner_tty, f"modify global core rule #{rule_number}")
                actor_type, actor_id, project_id = "owner", "owner", None
            else:
                project_id = scope.split(":", 1)[1]
                if not owner_tty:
                    self._require_active_head_in_tx(project_id, agent_id)
                actor_type = "owner" if owner_tty else "head"
                actor_id = "owner" if owner_tty else str(agent_id)

            now_iso = self._now_iso()
            new_title = title.strip() if title is not None else row["title"]
            new_body = body.strip() if body is not None else row["body"]
            new_active = int(active) if active is not None else int(row["active"])
            self._conn.execute(
                """
                UPDATE rules
                SET title = ?, body = ?, active = ?, updated_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_body, new_active, actor_id, now_iso, row["id"]),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="RULE_UPDATED",
                entity_type="rule",
                entity_id=str(row["id"]),
                payload={"scope": scope, "rule_number": rule_number, "active": bool(new_active)},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM rules WHERE id = ?", (row["id"],)).fetchone()
            return dict(updated)

    def list_model_tiers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM model_tiers ORDER BY priority DESC, pattern ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def set_model_tier(
        self,
        *,
        pattern: str,
        tier: str,
        priority: int = 200,
        notes: str = "",
        project_id: str | None = None,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        cleaned_pat = pattern.strip().lower()
        if not cleaned_pat:
            raise ValidationError("Model pattern cannot be empty.")
        cleaned_tier = validate_tier(tier)

        with self._tx():
            if not owner_tty:
                if not project_id:
                    raise OwnerTTYRequiredError(
                        "Updating global model_tiers without a project Head context requires Owner TTY."
                    )
                self._require_active_head_in_tx(project_id, agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                """
                INSERT INTO model_tiers (pattern, tier, priority, notes, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(pattern) DO UPDATE SET
                    tier = excluded.tier,
                    priority = excluded.priority,
                    notes = excluded.notes,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (cleaned_pat, cleaned_tier, int(priority), notes.strip(), actor_id, now_iso),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="MODEL_TIER_SET",
                entity_type="model_tier",
                entity_id=cleaned_pat,
                payload={"pattern": cleaned_pat, "tier": cleaned_tier, "priority": int(priority)},
                created_at=now_iso,
            )
            row = self._conn.execute(
                "SELECT * FROM model_tiers WHERE pattern = ?", (cleaned_pat,)
            ).fetchone()
            return dict(row)

    def remove_model_tier(self, *, pattern: str, owner_tty: bool = False) -> dict[str, Any]:
        self._require_owner_tty(owner_tty, "remove model tier mapping")
        cleaned = pattern.strip().lower()
        with self._tx():
            row = self._conn.execute(
                "SELECT * FROM model_tiers WHERE pattern = ?", (cleaned,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Model pattern {cleaned!r} not found.")
            self._conn.execute("DELETE FROM model_tiers WHERE pattern = ?", (cleaned,))
            append_event(
                self._conn,
                project_id=None,
                actor_type="owner",
                actor_id="owner",
                event_type="MODEL_TIER_REMOVED",
                entity_type="model_tier",
                entity_id=cleaned,
                payload={"pattern": cleaned},
                created_at=self._now_iso(),
            )
            return dict(row)

    def resolve_model(self, model: str) -> dict[str, Any]:
        with self._lock:
            return resolve_model_tier(self._conn, model)

    # ------------------------------------------------------------------
    # Locks & Owner Unlock Tokens
    # ------------------------------------------------------------------

    def add_lock(
        self,
        *,
        zone: str,
        pattern: str,
        project_id: str | None = None,
        requires_flagship: bool = False,
        specialist_tag: str | None = None,
        description: str = "",
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        cleaned_zone = zone.strip().upper()
        if not _ZONE_RE.fullmatch(cleaned_zone):
            raise ValidationError(
                f"Invalid lock zone {zone!r}. Use uppercase letters, digits, '-' or '_' (e.g. DESIGN, SECRETS, SYSTEM)."
            )
        cleaned_pat = pattern.strip()
        if not cleaned_pat:
            raise ValidationError("Lock pattern cannot be empty.")
        norm_spec = normalize_specialist_tag(specialist_tag)
        if cleaned_zone == "SYSTEM":
            requires_flagship = True

        with self._tx():
            if project_id is None:
                self._require_owner_tty(owner_tty, "add global path lock")
                actor_type, actor_id = "owner", "owner"
            else:
                self._get_project_row(project_id)
                if not owner_tty:
                    self._require_active_head_in_tx(project_id, agent_id)
                actor_type = "owner" if owner_tty else "head"
                actor_id = "owner" if owner_tty else str(agent_id)

            now_iso = self._now_iso()
            lock_id = next_id(self._conn, "LCK")
            self._conn.execute(
                """
                INSERT INTO locks (
                    id, project_id, zone, pattern, requires_flagship,
                    specialist_tag, description, active, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    lock_id,
                    project_id,
                    cleaned_zone,
                    cleaned_pat,
                    int(bool(requires_flagship)),
                    norm_spec,
                    description.strip(),
                    actor_id,
                    now_iso,
                ),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="LOCK_ADDED",
                entity_type="lock",
                entity_id=lock_id,
                payload={
                    "zone": cleaned_zone,
                    "pattern": cleaned_pat,
                    "requires_flagship": bool(requires_flagship),
                    "specialist_tag": norm_spec,
                },
                created_at=now_iso,
            )
            row = self._conn.execute("SELECT * FROM locks WHERE id = ?", (lock_id,)).fetchone()
            return dict(row)

    def disable_lock(self, *, lock_id: str, reason: str, owner_tty: bool = False) -> dict[str, Any]:
        self._require_owner_tty(owner_tty, f"disable lock {lock_id}")
        if not reason.strip():
            raise ValidationError("Reason is required to disable a lock.")
        with self._tx():
            row = self._conn.execute("SELECT * FROM locks WHERE id = ?", (lock_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Lock {lock_id!r} not found.")
            self._conn.execute("UPDATE locks SET active = 0 WHERE id = ?", (lock_id,))
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type="owner",
                actor_id="owner",
                event_type="LOCK_DISABLED",
                entity_type="lock",
                entity_id=lock_id,
                payload={"reason": reason.strip(), "zone": row["zone"], "pattern": row["pattern"]},
                created_at=self._now_iso(),
            )
            updated = self._conn.execute("SELECT * FROM locks WHERE id = ?", (lock_id,)).fetchone()
            return dict(updated)

    def list_locks(self, *, project_id: str | None = None, include_inactive: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            active_clause = "" if include_inactive else "AND active = 1"
            if project_id:
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM locks
                    WHERE (project_id IS NULL OR project_id = ?) {active_clause}
                    ORDER BY CASE WHEN project_id IS NULL THEN 0 ELSE 1 END, zone, id
                    """,
                    (project_id,),
                ).fetchall()
            else:
                where = "" if include_inactive else "WHERE active = 1"
                rows = self._conn.execute(
                    f"SELECT * FROM locks {where} ORDER BY project_id, zone, id"
                ).fetchall()
            return [dict(r) for r in rows]

    def mint_unlock_token(
        self,
        *,
        project_id: str,
        action_type: str,
        target_patterns: list[str],
        reason: str,
        task_id: str | None = None,
        ttl_seconds: int = DEFAULT_UNLOCK_TTL_SECONDS,
        single_use: bool = False,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        self._require_owner_tty(owner_tty, f"mint unlock token ({action_type})")
        if action_type not in _VALID_UNLOCK_ACTIONS:
            raise ValidationError(
                f"Invalid action_type {action_type!r}. Must be one of {sorted(_VALID_UNLOCK_ACTIONS)}."
            )
        if not reason.strip():
            raise ValidationError("Owner unlock reason cannot be empty.")
        if ttl_seconds <= 0:
            raise ValidationError("ttl_seconds must be positive.")
        if action_type in {"unlock_path", "approve_delete", "approve_system"} and not target_patterns:
            raise ValidationError(f"action_type {action_type!r} requires at least one target pattern.")

        with self._tx():
            self._get_project_row(project_id)
            if task_id:
                t_row = self._conn.execute(
                    "SELECT project_id FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if t_row is None or t_row["project_id"] != project_id:
                    raise NotFoundError(f"Task {task_id!r} not found in project {project_id!r}.")
            now = self._now()
            now_iso = now.isoformat(timespec="seconds")
            exp_iso = add_seconds_iso(now, int(ttl_seconds))
            token = f"unlk_{secrets.token_urlsafe(18)}"
            self._conn.execute(
                """
                INSERT INTO unlock_tokens (
                    token, project_id, task_id, action_type, target_patterns_json,
                    reason, issued_by, single_use, used_count, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'owner', ?, 0, ?, ?)
                """,
                (
                    token,
                    project_id,
                    task_id,
                    action_type,
                    json.dumps(list(target_patterns)),
                    reason.strip(),
                    int(bool(single_use)),
                    exp_iso,
                    now_iso,
                ),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type="owner",
                actor_id="owner",
                event_type="UNLOCK_TOKEN_MINTED",
                entity_type="unlock_token",
                entity_id=token,
                payload={
                    "task_id": task_id,
                    "action_type": action_type,
                    "target_patterns": list(target_patterns),
                    "reason": reason.strip(),
                    "expires_at": exp_iso,
                    "single_use": bool(single_use),
                },
                created_at=now_iso,
            )
            row = self._conn.execute(
                "SELECT * FROM unlock_tokens WHERE token = ?", (token,)
            ).fetchone()
            return self._format_unlock_token(row)

    def revoke_unlock_token(self, *, token: str, reason: str = "Revoked by Owner", owner_tty: bool = False) -> dict[str, Any]:
        self._require_owner_tty(owner_tty, "revoke unlock token")
        with self._tx():
            row = self._conn.execute("SELECT * FROM unlock_tokens WHERE token = ?", (token,)).fetchone()
            if row is None:
                raise NotFoundError(f"Unlock token {token!r} not found.")
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE unlock_tokens SET revoked_at = ? WHERE token = ?", (now_iso, token)
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type="owner",
                actor_id="owner",
                event_type="UNLOCK_TOKEN_REVOKED",
                entity_type="unlock_token",
                entity_id=token,
                payload={"reason": reason},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM unlock_tokens WHERE token = ?", (token,)).fetchone()
            return self._format_unlock_token(updated)

    def list_unlock_tokens(self, *, project_id: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            now = self._now()
            if project_id:
                rows = self._conn.execute(
                    "SELECT * FROM unlock_tokens WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM unlock_tokens ORDER BY created_at DESC"
                ).fetchall()
            out = []
            for r in rows:
                if active_only:
                    if r["revoked_at"] is not None:
                        continue
                    if parse_iso(r["expires_at"]) <= now:
                        continue
                    if r["single_use"] and r["used_count"] >= 1:
                        continue
                out.append(self._format_unlock_token(r))
            return out

    def check_locks(
        self,
        *,
        project_id: str,
        paths: list[str],
        deleted_paths: list[str] | None = None,
        task_id: str | None = None,
        ticket_id: str | None = None,
        caller_model: str | None = None,
        unlock_tokens: list[str] | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        with self._tx():
            proj = self._get_project_row(project_id)
            self._auto_renew_head_in_tx(project_id, agent_id)
            caller_tier: str | None = None
            if caller_model:
                caller_tier = resolve_model_tier(self._conn, caller_model)["tier"]

            allowed_write_globs: list[str] | None = None
            if ticket_id:
                tk_row = self._conn.execute(
                    "SELECT * FROM tickets WHERE id = ? AND project_id = ?", (ticket_id, project_id)
                ).fetchone()
                if tk_row is None:
                    raise NotFoundError(f"Ticket {ticket_id!r} not found in project {project_id!r}.")
                allowed_write_globs = json.loads(tk_row["allowed_write_globs_json"])
                task_id = task_id or tk_row["task_id"]
                if caller_tier is None and tk_row["assigned_tier"]:
                    caller_tier = tk_row["assigned_tier"]

            locks = self._active_locks_for_project_in_tx(project_id)
            tokens = self._resolve_valid_unlock_tokens_in_tx(
                project_id=project_id,
                task_id=task_id,
                ticket_id=ticket_id,
                explicit_tokens=unlock_tokens,
            )
            return evaluate_locks_and_deletions(
                paths=list(paths),
                deleted_paths=list(deleted_paths or []),
                locks=locks,
                unlock_tokens=tokens,
                repo_path=proj["repo_path"],
                caller_tier=caller_tier,
                allowed_write_globs=allowed_write_globs,
            )

    # ------------------------------------------------------------------
    # Head Leases (Rule 2)
    # ------------------------------------------------------------------

    def claim_head(
        self,
        *,
        project_id: str,
        agent_id: str,
        model: str,
        ttl_seconds: int | None = None,
        force_owner: bool = False,
        owner_tty: bool = False,
        caller_pid: int | None = None,
    ) -> dict[str, Any]:
        cleaned_agent = agent_id.strip()
        if not cleaned_agent:
            raise ValidationError("agent_id cannot be empty.")
        if force_owner:
            self._require_owner_tty(owner_tty, "claim-head --force-owner")

        with self._tx():
            proj = self._get_project_row(project_id)
            resolved = resolve_model_tier(self._conn, model)
            ttl = int(ttl_seconds) if ttl_seconds is not None else int(proj["default_head_ttl_seconds"])
            if ttl <= 0:
                raise ValidationError("ttl_seconds must be positive.")

            self._expire_stale_leases_in_tx(project_id)
            now = self._now()
            now_iso = now.isoformat(timespec="seconds")
            exp_iso = add_seconds_iso(now, ttl)

            active = self._conn.execute(
                "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                (project_id,),
            ).fetchone()

            if active is not None:
                if active["agent_id"] == cleaned_agent:
                    self._conn.execute(
                        """
                        UPDATE leases
                        SET model = ?, model_tier = ?, ttl_seconds = ?,
                            last_heartbeat_at = ?, expires_at = ?
                        WHERE id = ?
                        """,
                        (resolved["model"], resolved["tier"], ttl, now_iso, exp_iso, active["id"]),
                    )
                    append_event(
                        self._conn,
                        project_id=project_id,
                        actor_type="head",
                        actor_id=cleaned_agent,
                        event_type="HEAD_LEASE_RENEWED",
                        entity_type="lease",
                        entity_id=active["id"],
                        payload={"model": resolved["model"], "tier": resolved["tier"], "expires_at": exp_iso},
                        created_at=now_iso,
                    )
                    self._bind_session_in_tx(caller_pid, table="leases", row_id=active["id"], steal=False)
                    row = self._conn.execute("SELECT * FROM leases WHERE id = ?", (active["id"],)).fetchone()
                    return dict(row)

                if not force_owner:
                    raise HeadLeaseError(
                        f"Project {project_id!r} already has an active Head lease held by "
                        f"{active['agent_id']!r} ({active['model']}) until {active['expires_at']}. "
                        "Wait for handoff/expiry, or Owner may run `nyx-board claim-head --force-owner` "
                        "from an interactive TTY.",
                        details={
                            "active_lease_id": active["id"],
                            "active_head_agent_id": active["agent_id"],
                            "active_head_model": active["model"],
                            "expires_at": active["expires_at"],
                        },
                    )

                # Preempt existing active Head (Owner TTY verified above)
                self._conn.execute(
                    """
                    UPDATE leases
                    SET status = 'PREEMPTED', released_at = ?, release_reason = 'Preempted via Owner --force-owner'
                    WHERE id = ?
                    """,
                    (now_iso, active["id"]),
                )
                append_event(
                    self._conn,
                    project_id=project_id,
                    actor_type="owner",
                    actor_id="owner",
                    event_type="HEAD_LEASE_PREEMPTED",
                    entity_type="lease",
                    entity_id=active["id"],
                    payload={
                        "previous_agent_id": active["agent_id"],
                        "new_agent_id": cleaned_agent,
                    },
                    created_at=now_iso,
                )
                self._post_system_message_in_tx(
                    project_id=project_id,
                    channel="handoff",
                    body=(
                        f"Owner --force-owner preempted Head {active['agent_id']} "
                        f"in favor of {cleaned_agent} ({resolved['model']})."
                    ),
                    created_at=now_iso,
                )

            lease_id = next_id(self._conn, "LS")
            self._conn.execute(
                """
                INSERT INTO leases (
                    id, project_id, agent_id, model, model_tier, ttl_seconds,
                    claimed_at, last_heartbeat_at, expires_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
                """,
                (
                    lease_id,
                    project_id,
                    cleaned_agent,
                    resolved["model"],
                    resolved["tier"],
                    ttl,
                    now_iso,
                    now_iso,
                    exp_iso,
                ),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type="owner" if force_owner else "head",
                actor_id="owner" if force_owner else cleaned_agent,
                event_type="HEAD_LEASE_CLAIMED",
                entity_type="lease",
                entity_id=lease_id,
                payload={
                    "agent_id": cleaned_agent,
                    "model": resolved["model"],
                    "tier": resolved["tier"],
                    "ttl_seconds": ttl,
                    "expires_at": exp_iso,
                    "force_owner": bool(force_owner),
                },
                created_at=now_iso,
            )
            self._post_system_message_in_tx(
                project_id=project_id,
                channel="handoff",
                body=f"Head signed in: {cleaned_agent} ({resolved['model']}, tier={resolved['tier']}, ttl={ttl}s).",
                created_at=now_iso,
            )
            self._bind_session_in_tx(caller_pid, table="leases", row_id=lease_id, steal=True)
            row = self._conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return dict(row)

    def heartbeat_head(self, *, project_id: str, agent_id: str, caller_pid: int | None = None) -> dict[str, Any]:
        with self._tx():
            self._get_project_row(project_id)
            lease = self._require_active_head_in_tx(project_id, agent_id)
            self._bind_session_in_tx(caller_pid, table="leases", row_id=lease["id"], steal=False)
            return lease

    def release_head(
        self,
        *,
        project_id: str,
        agent_id: str,
        reason: str = "Clean handoff",
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        with self._tx():
            self._get_project_row(project_id)
            self._expire_stale_leases_in_tx(project_id)
            active = self._conn.execute(
                "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                (project_id,),
            ).fetchone()
            if active is None:
                raise HeadLeaseError(f"No active Head lease to release for project {project_id!r}.")
            if active["agent_id"] != agent_id and not owner_tty:
                raise HeadLeaseError(
                    f"Only the active Head ({active['agent_id']!r}) or interactive Owner TTY may release this lease."
                )
            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE leases
                SET status = 'RELEASED', released_at = ?, release_reason = ?
                WHERE id = ?
                """,
                (now_iso, reason.strip() or "Clean handoff", active["id"]),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type="owner" if owner_tty and active["agent_id"] != agent_id else "head",
                actor_id="owner" if owner_tty and active["agent_id"] != agent_id else agent_id,
                event_type="HEAD_LEASE_RELEASED",
                entity_type="lease",
                entity_id=active["id"],
                payload={"agent_id": active["agent_id"], "reason": reason.strip()},
                created_at=now_iso,
            )
            self._post_system_message_in_tx(
                project_id=project_id,
                channel="handoff",
                body=f"Head {active['agent_id']} released lease {active['id']} ({reason.strip()}).",
                created_at=now_iso,
            )
            row = self._conn.execute("SELECT * FROM leases WHERE id = ?", (active["id"],)).fetchone()
            return dict(row)

    def get_active_head(self, project_id: str) -> dict[str, Any] | None:
        with self._tx():
            self._get_project_row(project_id)
            self._expire_stale_leases_in_tx(project_id)
            row = self._conn.execute(
                "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                (project_id,),
            ).fetchone()
            return _row_to_dict(row)

    # ------------------------------------------------------------------
    # Boot Snapshot
    # ------------------------------------------------------------------

    def boot(self, *, project_id: str, agent_id: str | None = None) -> dict[str, Any]:
        with self._tx():
            proj = self._format_project(self._get_project_row(project_id))
            self._auto_renew_head_in_tx(project_id, agent_id)
            active_head = _row_to_dict(
                self._conn.execute(
                    "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                    (project_id,),
                ).fetchone()
            )
            counts_rows = self._conn.execute(
                "SELECT state, COUNT(*) AS cnt FROM tasks WHERE project_id = ? GROUP BY state",
                (project_id,),
            ).fetchall()
            pipeline_counts = {s: 0 for s in PIPELINE_STATES}
            for r in counts_rows:
                pipeline_counts[r["state"]] = int(r["cnt"])

            alerts = [
                {**dict(r), "details": json.loads(r["details_json"])}
                for r in self._conn.execute(
                    "SELECT * FROM drift_alerts WHERE project_id = ? AND status = 'OPEN' ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            ]
            recent_messages = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM messages WHERE project_id = ? ORDER BY id DESC LIMIT 15",
                    (project_id,),
                ).fetchall()
            ]
            recent_messages.reverse()
            open_proposals = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE project_id = ? AND status IN ('NEW', 'HEAD_REVIEWED')
                    ORDER BY
                        CASE status WHEN 'HEAD_REVIEWED' THEN 0 ELSE 1 END,
                        CASE impact WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END,
                        created_at DESC
                    """,
                    (project_id,),
                ).fetchall()
            ]

            return {
                "project": proj,
                "active_head": active_head,
                "rules": self.list_rules(project_id=project_id),
                "model_tiers": self.list_model_tiers(),
                "locks": self._active_locks_for_project_in_tx(project_id),
                "pipeline_counts": pipeline_counts,
                "open_alerts": alerts,
                "open_proposals": open_proposals,
                "recent_messages": recent_messages,
                "server_time_utc": self._now_iso(),
            }

    # ------------------------------------------------------------------
    # Tasks (Rules 1, 3, 4, 6, 9)
    # ------------------------------------------------------------------

    def create_task(
        self,
        *,
        project_id: str,
        title: str,
        description: str,
        reality_evidence: str,
        required_tier: str = "mid",
        specialist_tag: str | None = None,
        target_paths: list[str] | None = None,
        priority: int = 2,
        agent_id: str | None = None,
        owner_tty: bool = False,
        depends_on: list[str] | None = None,
        lane: str | None = None,
    ) -> dict[str, Any]:
        if not title.strip():
            raise ValidationError("Task title cannot be empty.")
        if not reality_evidence.strip():
            raise ValidationError(
                "Rule 9 violation: reality_evidence is required before queuing a task "
                "(record what actual files, git history, or machine state you checked)."
            )
        if priority not in (1, 2, 3):
            raise ValidationError("Task priority must be 1 (urgent), 2 (normal), or 3 (low).")
        eff_tier = validate_tier(required_tier)
        norm_spec = normalize_specialist_tag(specialist_tag)
        norm_lane = normalize_lane(lane)
        paths = list(target_paths or [])

        with self._tx():
            proj = self._get_project_row(project_id)
            if not owner_tty:
                self._require_active_head_in_tx(project_id, agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)

            # Queue Deck: a task with unmet dependencies starts STAGED, otherwise QUEUED as always.
            deps = self._validate_dependencies_in_tx(project_id=project_id, task_id=None, depends_on=depends_on)
            waiting_on, _blocked = self._dependency_status_in_tx(deps)
            initial_state = "STAGED" if waiting_on else "QUEUED"

            # Inspect active locks against target_paths to enforce SYSTEM flagship & specialist tagging
            locks = self._active_locks_for_project_in_tx(project_id)
            if paths:
                eval_res = evaluate_locks_and_deletions(
                    paths=paths,
                    deleted_paths=[],
                    locks=locks,
                    unlock_tokens=[],
                    repo_path=proj["repo_path"],
                )
                for ml in eval_res["matched_locks"]:
                    if ml["requires_flagship"]:
                        eff_tier = "flagship"
                    if ml["specialist_tag"]:
                        if norm_spec is None:
                            norm_spec = ml["specialist_tag"]
                        elif norm_spec != ml["specialist_tag"]:
                            raise SpecialistViolationError(
                                f"Target path {ml['path']!r} belongs to specialist [{ml['specialist_tag']}], "
                                f"conflicting with requested specialist_tag {norm_spec!r}."
                            )

            now_iso = self._now_iso()
            task_id = next_id(self._conn, "T")
            self._conn.execute(
                """
                INSERT INTO tasks (
                    id, project_id, title, description, state, priority,
                    required_tier, min_tier_override, specialist_tag,
                    cycle_number, strike_count, locked_out_agents_json, locked_out_tiers_json,
                    requires_owner_escalation, reality_evidence, target_paths_json,
                    created_by, created_at, updated_at, depends_on_json, lane
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, 1, 0, '[]', '[]', 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    project_id,
                    title.strip(),
                    description.strip(),
                    initial_state,
                    int(priority),
                    eff_tier,
                    norm_spec,
                    reality_evidence.strip(),
                    json.dumps(paths),
                    actor_id,
                    now_iso,
                    now_iso,
                    json.dumps(deps),
                    norm_lane,
                ),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_CREATED",
                entity_type="task",
                entity_id=task_id,
                payload={
                    "title": title.strip(),
                    "required_tier": eff_tier,
                    "specialist_tag": norm_spec,
                    "target_paths": paths,
                    "state": initial_state,
                    "lane": norm_lane or derive_lane(norm_spec, eff_tier),
                    "depends_on": deps,
                    "waiting_on": waiting_on,
                },
                created_at=now_iso,
            )
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._format_task(row)

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            task = self._format_task(row)
            tickets = [
                self._format_ticket(r)
                for r in self._conn.execute(
                    "SELECT * FROM tickets WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
                ).fetchall()
            ]
            verifications = [
                self._format_verification(r)
                for r in self._conn.execute(
                    "SELECT * FROM verifications WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
                ).fetchall()
            ]
            task["tickets"] = tickets
            task["verifications"] = verifications
            waiting_on, blocked_by = self._dependency_status_in_tx(task["depends_on"])
            task["waiting_on"] = waiting_on
            task["blocked_by"] = blocked_by
            return task

    def list_tasks(
        self,
        *,
        project_id: str | None = None,
        state: str | None = None,
        specialist_tag: str | None = None,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._tx():
            if project_id:
                self._auto_renew_head_in_tx(project_id, agent_id)
            clauses: list[str] = []
            params: list[Any] = []
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if state:
                clauses.append("state = ?")
                params.append(state.strip().upper())
            if specialist_tag:
                clauses.append("specialist_tag = ?")
                params.append(normalize_specialist_tag(specialist_tag))
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY priority ASC, created_at ASC", params
            ).fetchall()
            return [self._format_task(r) for r in rows]

    def hold_task(
        self,
        *,
        task_id: str,
        reason: str,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise ValidationError("Hold reason cannot be empty.")
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            if row["state"] in {"LANDED", "SUPERSEDED"}:
                raise StateTransitionError(f"Cannot hold task {task_id!r} in terminal state {row['state']!r}.")
            if not owner_tty:
                self._require_active_head_in_tx(row["project_id"], agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE tasks SET state = 'HELD', hold_reason = ?, updated_at = ? WHERE id = ?",
                (reason.strip(), now_iso, task_id),
            )
            # Revoke any open tickets on this task
            self._conn.execute(
                "UPDATE tickets SET status = 'REVOKED', updated_at = ? WHERE task_id = ? AND status IN ('ISSUED', 'ACTIVE')",
                (now_iso, task_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_HELD",
                entity_type="task",
                entity_id=task_id,
                payload={"reason": reason.strip()},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._format_task(updated)

    def unhold_task(
        self,
        *,
        task_id: str,
        note: str,
        new_specialist_tag: str | None = None,
        clear_specialist_tag: bool = False,
        reset_lockouts: bool = False,
        agent_id: str | None = None,
        owner_tty: bool = False,
        unlock_tokens: list[str] | None = None,
    ) -> dict[str, Any]:
        if not note.strip():
            raise ValidationError("Unhold note cannot be empty.")
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            if row["state"] != "HELD":
                raise StateTransitionError(f"Task {task_id!r} is in state {row['state']!r}, not HELD.")

            changing_specialist = clear_specialist_tag or (
                new_specialist_tag is not None
                and normalize_specialist_tag(new_specialist_tag) != row["specialist_tag"]
            )
            specialist_escalated = bool(row["requires_owner_escalation"]) and row["specialist_tag"] is not None

            if specialist_escalated or changing_specialist or reset_lockouts:
                if not owner_tty:
                    # Allow Head ONLY if backed by explicit owner reassign_specialist token for specialist changes
                    if changing_specialist and not reset_lockouts:
                        self._require_active_head_in_tx(row["project_id"], agent_id)
                        tokens = self._resolve_valid_unlock_tokens_in_tx(
                            project_id=row["project_id"],
                            task_id=task_id,
                            explicit_tokens=unlock_tokens,
                            action_type="reassign_specialist",
                        )
                        if not tokens:
                            raise SpecialistViolationError(
                                "Changing a task's specialist tag or releasing a specialist 2-strike hold "
                                "requires interactive Owner TTY or an Owner `reassign_specialist` unlock token."
                            )
                        self._consume_unlock_tokens_in_tx([tokens[0]["token"]])
                    else:
                        raise OwnerTTYRequiredError(
                            f"Releasing hold on task {task_id!r} (specialist escalation or lockout reset) "
                            "requires interactive Owner TTY approval."
                        )
            else:
                if not owner_tty:
                    self._require_active_head_in_tx(row["project_id"], agent_id)

            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()

            updated_spec = None if clear_specialist_tag else (
                normalize_specialist_tag(new_specialist_tag)
                if new_specialist_tag is not None
                else row["specialist_tag"]
            )
            locked_agents = "[]" if reset_lockouts else row["locked_out_agents_json"]
            locked_tiers = "[]" if reset_lockouts else row["locked_out_tiers_json"]
            strike_count = 0 if reset_lockouts else row["strike_count"]
            # A task held while its dependencies were still open goes back to STAGED, not QUEUED.
            waiting_on, _blocked = self._dependency_status_in_tx(json.loads(row["depends_on_json"] or "[]"))
            next_state = "STAGED" if waiting_on else "QUEUED"

            self._conn.execute(
                """
                UPDATE tasks
                SET state = ?,
                    hold_reason = NULL,
                    requires_owner_escalation = 0,
                    specialist_tag = ?,
                    locked_out_agents_json = ?,
                    locked_out_tiers_json = ?,
                    strike_count = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (next_state, updated_spec, locked_agents, locked_tiers, strike_count, now_iso, task_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_UNHELD",
                entity_type="task",
                entity_id=task_id,
                payload={
                    "note": note.strip(),
                    "specialist_tag": updated_spec,
                    "reset_lockouts": bool(reset_lockouts),
                    "next_state": next_state,
                    "waiting_on": waiting_on,
                },
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._format_task(updated)

    def close_superseded(
        self,
        *,
        task_id: str,
        close_evidence: str,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        if not close_evidence.strip():
            raise ValidationError(
                "Rule 9 violation: close_evidence is required when closing a task as SUPERSEDED."
            )
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            if row["state"] == "LANDED":
                raise StateTransitionError(f"Task {task_id!r} is already LANDED.")
            if not owner_tty:
                self._require_active_head_in_tx(row["project_id"], agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE tasks
                SET state = 'SUPERSEDED', close_evidence = ?, updated_at = ?
                WHERE id = ?
                """,
                (close_evidence.strip(), now_iso, task_id),
            )
            self._conn.execute(
                "UPDATE tickets SET status = 'REVOKED', updated_at = ? WHERE task_id = ? AND status IN ('ISSUED', 'ACTIVE')",
                (now_iso, task_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_SUPERSEDED",
                entity_type="task",
                entity_id=task_id,
                payload={"close_evidence": close_evidence.strip()},
                created_at=now_iso,
            )
            # Queue Deck: a SUPERSEDED dependency never unlocks its dependants. Keep them
            # blocked and tell Head, who decides what they should wait for instead.
            blocked_dependants = self._flag_superseded_dependency_in_tx(task_row=row, now_iso=now_iso)
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            out = self._format_task(updated)
            out["blocked_dependants"] = blocked_dependants
            return out

    # ------------------------------------------------------------------
    # Tickets (Scoped Worker Grants — Pillar 2 & Rules 2, 3, 4)
    # ------------------------------------------------------------------

    def _validate_worker_assignment_in_tx(
        self,
        *,
        task_row: sqlite3.Row,
        role: str,
        required_tier: str,
        allowed_model: str | None,
        ticket_specialist_tag: str | None,
        issued_by_head_session: str,
        agent_id: str,
        model: str,
        worker_specialist_tag: str | None,
        waiver_token: str | None,
    ) -> dict[str, Any]:
        cleaned_agent = agent_id.strip()
        if not cleaned_agent:
            raise ValidationError("agent_id cannot be empty.")

        resolved = resolve_model_tier(self._conn, model)
        worker_tier = resolved["tier"]

        if allowed_model and resolved["model"].lower() != allowed_model.strip().lower():
            raise PermissionDeniedError(
                f"Ticket restricts model to {allowed_model!r}, got {resolved['model']!r}."
            )

        norm_worker_spec = normalize_specialist_tag(worker_specialist_tag)

        if role == "builder":
            locked_agents = set(json.loads(task_row["locked_out_agents_json"]))
            locked_tiers = set(json.loads(task_row["locked_out_tiers_json"]))
            if cleaned_agent in locked_agents:
                raise StrikeLockoutError(
                    f"Agent {cleaned_agent!r} is locked out of task {task_row['id']!r} after Strike #2 failure."
                )
            if worker_tier in locked_tiers:
                raise StrikeLockoutError(
                    f"Model tier {worker_tier!r} ({resolved['model']}) is locked out of task {task_row['id']!r} "
                    f"after Strike #2 failure. Escalate to a stronger tier (effective min tier: "
                    f"{max_tier(task_row['required_tier'], task_row['min_tier_override'])})."
                )
            effective_min = max_tier(
                max_tier(task_row["required_tier"], task_row["min_tier_override"]),
                required_tier,
            )
            if tier_rank(worker_tier) < tier_rank(effective_min):
                raise PermissionDeniedError(
                    f"Model {resolved['model']!r} (tier={worker_tier}) is below required tier "
                    f"{effective_min!r} for task {task_row['id']!r}."
                )
            if ticket_specialist_tag is not None:
                if norm_worker_spec != ticket_specialist_tag:
                    raise SpecialistViolationError(
                        f"Task {task_row['id']!r} requires specialist [{ticket_specialist_tag}]; "
                        f"worker declared specialist_tag={norm_worker_spec!r}."
                    )
            elif norm_worker_spec is not None:
                raise SpecialistViolationError(
                    f"Task {task_row['id']!r} is not tagged for specialist [{norm_worker_spec}]; "
                    "never auto-escalate into a specialist tag without Owner approval."
                )

        elif role == "verifier":
            if tier_rank(worker_tier) < tier_rank(required_tier):
                raise PermissionDeniedError(
                    f"Verifier model {resolved['model']!r} (tier={worker_tier}) is below ticket "
                    f"required tier {required_tier!r}."
                )
            builder_row = self._conn.execute(
                """
                SELECT * FROM tickets
                WHERE task_id = ? AND role = 'builder' AND cycle_number = ? AND status = 'SUBMITTED'
                ORDER BY created_at DESC LIMIT 1
                """,
                (task_row["id"], task_row["cycle_number"]),
            ).fetchone()
            if builder_row is None:
                raise StateTransitionError(
                    f"Task {task_row['id']!r} has no SUBMITTED build in cycle {task_row['cycle_number']}."
                )

            # Rule 3: Stage 1 Verifier MUST differ from Builder ALWAYS
            if cleaned_agent == builder_row["assigned_agent_id"]:
                raise GateViolationError(
                    f"3-Party Gate violation (Rule 3): Stage 1 Verifier {cleaned_agent!r} "
                    "cannot be the same agent as the Builder."
                )

            active_head = self._conn.execute(
                "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                (task_row["project_id"],),
            ).fetchone()
            head_ids = {issued_by_head_session}
            if active_head is not None:
                head_ids.add(active_head["agent_id"])

            if cleaned_agent in head_ids:
                # Allowed ONLY with an explicit Owner TTY waive_stage1_3party token!
                if not waiver_token:
                    raise GateViolationError(
                        f"3-Party Gate violation (Rule 3): Stage 1 Verifier {cleaned_agent!r} "
                        "must differ from BOTH Builder and Head. Only an interactive Owner "
                        "`waive_stage1_3party` unlock token can waive this for trivial doc edits."
                    )
                tokens = self._resolve_valid_unlock_tokens_in_tx(
                    project_id=task_row["project_id"],
                    task_id=task_row["id"],
                    explicit_tokens=[waiver_token],
                    action_type="waive_stage1_3party",
                )
                if not tokens:
                    raise GateViolationError("Invalid or expired waive_stage1_3party token.")

        return resolved

    def issue_ticket(
        self,
        *,
        task_id: str,
        role: str,
        worktree_path: str,
        head_agent_id: str,
        allowed_write_globs: list[str] | None = None,
        allowed_read_globs: list[str] | None = None,
        allowed_model: str | None = None,
        required_tier: str | None = None,
        assigned_agent_id: str | None = None,
        assigned_model: str | None = None,
        specialist_tag: str | None = None,
        branch_name: str | None = None,
        ttl_seconds: int = DEFAULT_TICKET_TTL_SECONDS,
        waiver_token: str | None = None,
        unlock_tokens: list[str] | None = None,
        prestage: bool = False,
    ) -> dict[str, Any]:
        cleaned_role = role.strip().lower()
        if cleaned_role not in {"builder", "verifier"}:
            raise ValidationError("Ticket role must be 'builder' or 'verifier'.")
        if not worktree_path.strip():
            raise ValidationError("worktree_path is required for scoped worker tickets.")
        if ttl_seconds <= 0:
            raise ValidationError("ttl_seconds must be positive.")

        write_globs = list(allowed_write_globs or [])
        read_globs = list(allowed_read_globs or ["**"])
        if cleaned_role == "builder" and not write_globs:
            raise ValidationError(
                "Builder tickets must define explicit non-empty allowed_write_globs path boundaries."
            )
        if cleaned_role == "verifier" and write_globs:
            raise ValidationError(
                "Verifier tickets are read-only and must not grant allowed_write_globs."
            )

        with self._tx():
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            project_id = task_row["project_id"]
            self._require_active_head_in_tx(project_id, head_agent_id)

            assigning_now = assigned_agent_id is not None or assigned_model is not None
            if cleaned_role == "builder":
                # Queue Deck: a builder ticket may be pre-staged while the task is still STAGED.
                # It is ISSUED but cannot be taken until the task's dependencies have LANDED.
                if task_row["state"] not in ("QUEUED", "STAGED"):
                    raise StateTransitionError(
                        f"Cannot issue builder ticket while task {task_id!r} is in state {task_row['state']!r} "
                        "(must be QUEUED, or STAGED to pre-stage it)."
                    )
                if task_row["requires_owner_escalation"]:
                    raise PermissionDeniedError(
                        f"Task {task_id!r} requires Owner escalation before dispatching a new builder ticket."
                    )
                if assigning_now:
                    if task_row["state"] == "STAGED":
                        waiting_on, _blocked = self._dependency_status_in_tx(
                            json.loads(task_row["depends_on_json"] or "[]")
                        )
                        raise TaskStagedError(
                            f"Task {task_id!r} is STAGED (waiting on {', '.join(waiting_on) or 'its dependencies'}): "
                            "a ticket can be pre-staged for it, but not assigned to a worker yet.",
                            details={"task_id": task_id, "waiting_on": waiting_on},
                        )
                    self._require_lane_open_in_tx(
                        project_id, self._task_lane(task_row), what=f"assigning a builder to {task_id}"
                    )
            else:
                if prestage:
                    # Pre-staged verifier ticket: issued before the build exists, takeable from the
                    # moment the builder submits (the 3-party gate is checked then, as always).
                    if task_row["state"] not in _VERIFIER_PRESTAGE_STATES:
                        raise StateTransitionError(
                            f"Cannot pre-stage a verifier ticket while task {task_id!r} is in state "
                            f"{task_row['state']!r} (must be STAGED, QUEUED, BUILDING or STAGE_1_VERIFY)."
                        )
                elif task_row["state"] != "STAGE_1_VERIFY":
                    raise StateTransitionError(
                        f"Cannot issue verifier ticket while task {task_id!r} is in state {task_row['state']!r} (must be STAGE_1_VERIFY)."
                    )
                if assigning_now:
                    self._require_lane_open_in_tx(project_id, "verifier", what=f"assigning a verifier to {task_id}")

            # Enforce specialist isolation (Rule 4)
            req_spec = normalize_specialist_tag(specialist_tag)
            task_spec = task_row["specialist_tag"]
            if cleaned_role == "builder":
                if req_spec is None:
                    req_spec = task_spec
                elif req_spec != task_spec:
                    tokens = self._resolve_valid_unlock_tokens_in_tx(
                        project_id=project_id,
                        task_id=task_id,
                        explicit_tokens=unlock_tokens,
                        action_type="reassign_specialist",
                    )
                    if not tokens:
                        raise SpecialistViolationError(
                            f"Cannot dispatch specialist_tag={req_spec!r} on task with specialist_tag={task_spec!r} "
                            "without an Owner `reassign_specialist` unlock token."
                        )

            # Compute effective minimum tier
            if cleaned_role == "builder":
                eff_tier = max_tier(
                    max_tier(task_row["required_tier"], task_row["min_tier_override"]),
                    required_tier,
                )
            else:
                eff_tier = validate_tier(required_tier) if required_tier else "mid"

            if allowed_model:
                am_res = resolve_model_tier(self._conn, allowed_model)
                if cleaned_role == "builder" and tier_rank(am_res["tier"]) < tier_rank(eff_tier):
                    raise PermissionDeniedError(
                        f"allowed_model {allowed_model!r} (tier={am_res['tier']}) is below required tier {eff_tier!r}."
                    )

            if waiver_token:
                self._resolve_valid_unlock_tokens_in_tx(
                    project_id=project_id,
                    task_id=task_id,
                    explicit_tokens=[waiver_token],
                    action_type="waive_stage1_3party",
                )

            now = self._now()
            now_iso = now.isoformat(timespec="seconds")
            exp_iso = add_seconds_iso(now, int(ttl_seconds))

            status = "ISSUED"
            final_agent: str | None = None
            final_model: str | None = None
            final_tier: str | None = None

            if assigned_agent_id is not None or assigned_model is not None:
                if not assigned_agent_id or not assigned_model:
                    raise ValidationError(
                        "Provide both assigned_agent_id and assigned_model for immediate assignment, or omit both."
                    )
                resolved = self._validate_worker_assignment_in_tx(
                    task_row=task_row,
                    role=cleaned_role,
                    required_tier=eff_tier,
                    allowed_model=allowed_model,
                    ticket_specialist_tag=req_spec,
                    issued_by_head_session=head_agent_id,
                    agent_id=assigned_agent_id,
                    model=assigned_model,
                    worker_specialist_tag=req_spec if cleaned_role == "builder" else None,
                    waiver_token=waiver_token,
                )
                status = "ACTIVE"
                final_agent = assigned_agent_id.strip()
                final_model = resolved["model"]
                final_tier = resolved["tier"]

            ticket_id = next_id(self._conn, "TK")
            try:
                self._conn.execute(
                    """
                    INSERT INTO tickets (
                        id, project_id, task_id, role, cycle_number, issued_by_head_session,
                        allowed_model, required_tier, assigned_agent_id, assigned_model, assigned_tier,
                        specialist_tag, worktree_path, branch_name,
                        allowed_read_globs_json, allowed_write_globs_json,
                        status, waiver_token, last_heartbeat_at, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        project_id,
                        task_id,
                        cleaned_role,
                        task_row["cycle_number"],
                        head_agent_id,
                        allowed_model.strip() if allowed_model else None,
                        eff_tier,
                        final_agent,
                        final_model,
                        final_tier,
                        req_spec if cleaned_role == "builder" else None,
                        worktree_path.strip(),
                        branch_name.strip() if branch_name else None,
                        json.dumps(read_globs),
                        json.dumps(write_globs),
                        status,
                        waiver_token,
                        now_iso,
                        exp_iso,
                        now_iso,
                        now_iso,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Task {task_id!r} already has an open {cleaned_role} ticket."
                ) from exc

            if status == "ACTIVE" and cleaned_role == "builder":
                self._conn.execute(
                    "UPDATE tasks SET state = 'BUILDING', updated_at = ? WHERE id = ?",
                    (now_iso, task_id),
                )

            append_event(
                self._conn,
                project_id=project_id,
                actor_type="head",
                actor_id=head_agent_id,
                event_type="TICKET_ISSUED",
                entity_type="ticket",
                entity_id=ticket_id,
                payload={
                    "task_id": task_id,
                    "role": cleaned_role,
                    "status": status,
                    "required_tier": eff_tier,
                    "assigned_agent_id": final_agent,
                    "assigned_model": final_model,
                    "worktree_path": worktree_path.strip(),
                    "allowed_write_globs": write_globs,
                    "task_state": task_row["state"],
                    "prestaged": status == "ISSUED" and self._ticket_is_dormant(
                        {"status": "ISSUED", "role": cleaned_role}, task_row["state"]
                    ),
                },
                created_at=now_iso,
            )
            row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            return self._format_ticket(row)

    def take_ticket(
        self,
        *,
        ticket_id: str,
        agent_id: str,
        model: str,
        specialist_tag: str | None = None,
        waiver_token: str | None = None,
        caller_pid: int | None = None,
    ) -> dict[str, Any]:
        with self._tx():
            tk_row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if tk_row is None:
                raise NotFoundError(f"Ticket {ticket_id!r} not found.")
            if tk_row["status"] != "ISSUED":
                raise StateTransitionError(
                    f"Ticket {ticket_id!r} cannot be taken in status {tk_row['status']!r} (must be ISSUED)."
                )
            now = self._now()
            now_iso = now.isoformat(timespec="seconds")
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (tk_row["task_id"],)).fetchone()
            assert task_row is not None

            # Queue Deck: a pre-staged ticket is ISSUED but not takeable before its moment.
            if self._ticket_is_dormant(tk_row, task_row["state"]):
                if tk_row["role"] == "builder":
                    waiting_on, blocked_by = self._dependency_status_in_tx(
                        json.loads(task_row["depends_on_json"] or "[]")
                    )
                    raise TaskStagedError(
                        f"Ticket {ticket_id!r} is pre-staged: task {task_row['id']!r} is STAGED, waiting on "
                        f"{', '.join(waiting_on) or 'its dependencies'} to land. It becomes takeable the "
                        "moment they do.",
                        details={"task_id": task_row["id"], "waiting_on": waiting_on, "blocked_by": blocked_by},
                    )
                raise StateTransitionError(
                    f"Ticket {ticket_id!r} is a pre-staged verifier ticket: task {task_row['id']!r} is "
                    f"{task_row['state']}, so there is no submitted build to verify yet."
                )
            # A paused lane hands out nothing (builder lanes by task lane; `verifier` for Stage 1).
            self._require_lane_open_in_tx(
                tk_row["project_id"],
                self._task_lane(task_row) if tk_row["role"] == "builder" else "verifier",
                what=f"taking ticket {ticket_id}",
            )
            if parse_iso(tk_row["expires_at"]) <= now:
                self._conn.execute(
                    "UPDATE tickets SET status = 'EXPIRED', updated_at = ? WHERE id = ?",
                    (now_iso, ticket_id),
                )
                raise StateTransitionError(f"Ticket {ticket_id!r} has expired.")

            eff_waiver = waiver_token or tk_row["waiver_token"]
            resolved = self._validate_worker_assignment_in_tx(
                task_row=task_row,
                role=tk_row["role"],
                required_tier=tk_row["required_tier"],
                allowed_model=tk_row["allowed_model"],
                ticket_specialist_tag=tk_row["specialist_tag"],
                issued_by_head_session=tk_row["issued_by_head_session"],
                agent_id=agent_id,
                model=model,
                worker_specialist_tag=specialist_tag,
                waiver_token=eff_waiver,
            )

            self._conn.execute(
                """
                UPDATE tickets
                SET assigned_agent_id = ?, assigned_model = ?, assigned_tier = ?,
                    status = 'ACTIVE', waiver_token = ?, last_heartbeat_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    agent_id.strip(),
                    resolved["model"],
                    resolved["tier"],
                    eff_waiver,
                    now_iso,
                    now_iso,
                    ticket_id,
                ),
            )
            # Write gate: the session that takes a ticket is the one it covers.
            self._bind_session_in_tx(caller_pid, table="tickets", row_id=ticket_id, steal=True)
            if tk_row["role"] == "builder":
                self._conn.execute(
                    "UPDATE tasks SET state = 'BUILDING', updated_at = ? WHERE id = ?",
                    (now_iso, task_row["id"]),
                )

            append_event(
                self._conn,
                project_id=tk_row["project_id"],
                actor_type="verifier" if tk_row["role"] == "verifier" else "worker",
                actor_id=agent_id.strip(),
                event_type="TICKET_TAKEN",
                entity_type="ticket",
                entity_id=ticket_id,
                payload={
                    "task_id": task_row["id"],
                    "role": tk_row["role"],
                    "model": resolved["model"],
                    "tier": resolved["tier"],
                },
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            return self._format_ticket(updated)

    def heartbeat_ticket(self, *, ticket_id: str, agent_id: str, caller_pid: int | None = None) -> dict[str, Any]:
        with self._tx():
            tk_row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if tk_row is None:
                raise NotFoundError(f"Ticket {ticket_id!r} not found.")
            if tk_row["status"] != "ACTIVE":
                raise StateTransitionError(f"Ticket {ticket_id!r} is not ACTIVE.")
            if tk_row["assigned_agent_id"] != agent_id:
                raise PermissionDeniedError(
                    f"Ticket {ticket_id!r} is assigned to {tk_row['assigned_agent_id']!r}, not {agent_id!r}."
                )
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE tickets SET last_heartbeat_at = ?, updated_at = ? WHERE id = ?",
                (now_iso, now_iso, ticket_id),
            )
            # Write gate: a restarted agent picks its ticket back up by
            # heartbeating it (never taken from a session that still runs).
            self._bind_session_in_tx(caller_pid, table="tickets", row_id=ticket_id, steal=False)
            updated = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            return self._format_ticket(updated)

    def revoke_ticket(
        self,
        *,
        ticket_id: str,
        reason: str,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        with self._tx():
            tk_row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if tk_row is None:
                raise NotFoundError(f"Ticket {ticket_id!r} not found.")
            if not owner_tty:
                self._require_active_head_in_tx(tk_row["project_id"], agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE tickets SET status = 'REVOKED', updated_at = ? WHERE id = ?",
                (now_iso, ticket_id),
            )
            if tk_row["role"] == "builder" and tk_row["status"] == "ACTIVE":
                self._conn.execute(
                    "UPDATE tasks SET state = 'QUEUED', updated_at = ? WHERE id = ? AND state = 'BUILDING'",
                    (now_iso, tk_row["task_id"]),
                )
            append_event(
                self._conn,
                project_id=tk_row["project_id"],
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TICKET_REVOKED",
                entity_type="ticket",
                entity_id=ticket_id,
                payload={"task_id": tk_row["task_id"], "reason": reason.strip()},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            return self._format_ticket(updated)

    def list_tickets(
        self,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if task_id:
                clauses.append("task_id = ?")
                params.append(task_id)
            if status:
                clauses.append("status = ?")
                params.append(status.strip().upper())
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT * FROM tickets {where} ORDER BY created_at DESC", params
            ).fetchall()
            return [self._format_ticket(r) for r in rows]

    def submit_build(
        self,
        *,
        ticket_id: str,
        agent_id: str,
        commit_sha: str,
        touched_paths: list[str],
        deleted_paths: list[str] | None = None,
        diff_summary: str = "",
        unlock_tokens: list[str] | None = None,
    ) -> dict[str, Any]:
        cleaned_sha = commit_sha.strip()
        if not cleaned_sha:
            raise ValidationError("commit_sha is required when submitting a build.")
        if not diff_summary.strip():
            raise ValidationError("diff_summary is required when submitting a build.")
        del_paths = list(deleted_paths or [])
        all_paths = list(touched_paths)

        with self._tx():
            tk_row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if tk_row is None:
                raise NotFoundError(f"Ticket {ticket_id!r} not found.")
            if tk_row["role"] != "builder":
                raise ValidationError(f"Ticket {ticket_id!r} is a verifier ticket, not a builder ticket.")
            if tk_row["status"] != "ACTIVE":
                raise StateTransitionError(
                    f"Builder ticket {ticket_id!r} is in status {tk_row['status']!r}, expected ACTIVE."
                )
            if tk_row["assigned_agent_id"] != agent_id:
                raise PermissionDeniedError(
                    f"Builder ticket {ticket_id!r} is assigned to {tk_row['assigned_agent_id']!r}, not {agent_id!r}."
                )
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (tk_row["task_id"],)).fetchone()
            assert task_row is not None
            if task_row["state"] != "BUILDING":
                raise StateTransitionError(
                    f"Task {task_row['id']!r} is in state {task_row['state']!r}, expected BUILDING."
                )

            proj = self._get_project_row(tk_row["project_id"])
            locks = self._active_locks_for_project_in_tx(tk_row["project_id"])
            tokens = self._resolve_valid_unlock_tokens_in_tx(
                project_id=tk_row["project_id"],
                task_id=task_row["id"],
                explicit_tokens=unlock_tokens,
            )
            eval_res = evaluate_locks_and_deletions(
                paths=all_paths,
                deleted_paths=del_paths,
                locks=locks,
                unlock_tokens=tokens,
                repo_path=proj["repo_path"],
                caller_tier=tk_row["assigned_tier"],
                allowed_write_globs=json.loads(tk_row["allowed_write_globs_json"]),
            )
            if not eval_res["allowed"]:
                now_iso = self._now_iso()
                append_event(
                    self._conn,
                    project_id=tk_row["project_id"],
                    actor_type="worker",
                    actor_id=agent_id,
                    event_type="BUILD_SUBMIT_BLOCKED",
                    entity_type="ticket",
                    entity_id=ticket_id,
                    payload={"task_id": task_row["id"], "violations": eval_res["violations"]},
                    created_at=now_iso,
                )
                has_deletion = any(v["type"] == "DELETION_BLOCKED" for v in eval_res["violations"])
                msg = "; ".join(v["message"] for v in eval_res["violations"])
                if has_deletion:
                    raise DeletionBlockedError(msg, details={"violations": eval_res["violations"]})
                raise LockViolationError(msg, details={"violations": eval_res["violations"]})

            if eval_res["used_unlock_tokens"]:
                self._consume_unlock_tokens_in_tx(eval_res["used_unlock_tokens"], ticket_id=ticket_id)

            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE tickets
                SET status = 'SUBMITTED', commit_sha = ?, diff_summary = ?,
                    touched_paths_json = ?, deleted_paths_json = ?,
                    used_unlock_tokens_json = ?,
                    last_heartbeat_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    cleaned_sha,
                    diff_summary.strip(),
                    json.dumps(all_paths),
                    json.dumps(del_paths),
                    json.dumps(eval_res["used_unlock_tokens"]),
                    now_iso,
                    now_iso,
                    ticket_id,
                ),
            )
            self._conn.execute(
                "UPDATE tasks SET state = 'STAGE_1_VERIFY', updated_at = ? WHERE id = ?",
                (now_iso, task_row["id"]),
            )
            # Queue Deck: a verifier ticket pre-staged for this cycle becomes takeable now,
            # so its time-to-live clock starts now.
            prestaged_verifier = self._conn.execute(
                """
                SELECT * FROM tickets
                WHERE task_id = ? AND role = 'verifier' AND cycle_number = ? AND status = 'ISSUED'
                ORDER BY created_at DESC LIMIT 1
                """,
                (task_row["id"], task_row["cycle_number"]),
            ).fetchone()
            if prestaged_verifier is not None:
                self._restart_ticket_clock_in_tx(prestaged_verifier, now=self._now())
            append_event(
                self._conn,
                project_id=tk_row["project_id"],
                actor_type="worker",
                actor_id=agent_id,
                event_type="BUILD_SUBMITTED",
                entity_type="task",
                entity_id=task_row["id"],
                payload={
                    "ticket_id": ticket_id,
                    "commit_sha": cleaned_sha,
                    "touched_paths": all_paths,
                    "deleted_paths": del_paths,
                    "prestaged_verifier_ticket_id": prestaged_verifier["id"] if prestaged_verifier else None,
                },
                created_at=now_iso,
            )
            self._post_system_message_in_tx(
                project_id=tk_row["project_id"],
                task_id=task_row["id"],
                body=(
                    f"Build submitted for {task_row['id']} by {agent_id} ({tk_row['assigned_model']}) "
                    f"@ {cleaned_sha[:12]} -> awaiting independent Stage 1 verification."
                ),
                created_at=now_iso,
            )
            return {
                "ticket": self._format_ticket(
                    self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
                ),
                "task": self._format_task(
                    self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_row["id"],)).fetchone()
                ),
                "lock_check": eval_res,
            }

    # ------------------------------------------------------------------
    # Two-Stage Three-Party Verification Gate & 2-Strike Escalation (Rules 3 & 10)
    # ------------------------------------------------------------------

    def _handle_strike_failure_in_tx(
        self,
        *,
        task_row: sqlite3.Row,
        failed_stage: int,
        summary: str,
        verifier_agent_id: str,
        now_iso: str,
    ) -> dict[str, Any]:
        project_id = task_row["project_id"]
        task_id = task_row["id"]
        cycle = int(task_row["cycle_number"])

        builder_row = self._conn.execute(
            """
            SELECT * FROM tickets
            WHERE task_id = ? AND role = 'builder' AND cycle_number = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (task_id, cycle),
        ).fetchone()

        # Fail all cycle tickets
        self._conn.execute(
            """
            UPDATE tickets
            SET status = 'FAILED', updated_at = ?
            WHERE task_id = ? AND cycle_number = ? AND status IN ('ISSUED', 'ACTIVE', 'SUBMITTED')
            """,
            (now_iso, task_id, cycle),
        )

        new_strikes = int(task_row["strike_count"]) + 1
        new_cycle = cycle + 1
        locked_agents = json.loads(task_row["locked_out_agents_json"])
        locked_tiers = json.loads(task_row["locked_out_tiers_json"])
        min_tier_override = task_row["min_tier_override"]
        requires_owner_esc = int(task_row["requires_owner_escalation"])
        hold_reason = task_row["hold_reason"]
        next_state = "QUEUED"
        escalation_note = "Strike #1: returned to QUEUED; full Stage 1 -> Stage 2 chain reset."

        if new_strikes >= 2:
            prev_agent = builder_row["assigned_agent_id"] if builder_row else None
            prev_tier = builder_row["assigned_tier"] if builder_row else task_row["required_tier"]
            if prev_agent and prev_agent not in locked_agents:
                locked_agents.append(prev_agent)
            if prev_tier and prev_tier not in locked_tiers:
                locked_tiers.append(prev_tier)

            if task_row["specialist_tag"] is not None:
                # Rule 4: NEVER auto-escalate out of or into a specialist tag without Owner OK!
                next_state = "HELD"
                requires_owner_esc = 1
                hold_reason = (
                    f"Strike #{new_strikes} on specialist [{task_row['specialist_tag']}] task: "
                    "locked out previous builder; explicit Owner OK required before reassignment or retry."
                )
                escalation_note = hold_reason
                self._create_alert_in_tx(
                    project_id=project_id,
                    alert_type="STRIKE_ESCALATION",
                    severity="critical",
                    summary=f"{task_id}: Specialist [{task_row['specialist_tag']}] task hit Strike #{new_strikes} -> HELD for Owner OK",
                    details={
                        "task_id": task_id,
                        "strike_count": new_strikes,
                        "specialist_tag": task_row["specialist_tag"],
                        "locked_out_agents": locked_agents,
                        "locked_out_tiers": locked_tiers,
                    },
                    created_at=now_iso,
                )
            else:
                higher = next_tier_up(prev_tier) if prev_tier else None
                if higher is not None:
                    min_tier_override = max_tier(min_tier_override, higher)
                    next_state = "QUEUED"
                    escalation_note = (
                        f"Strike #{new_strikes}: locked out builder {prev_agent!r} and tier {prev_tier!r}; "
                        f"auto-escalated minimum tier to {min_tier_override!r}."
                    )
                    self._create_alert_in_tx(
                        project_id=project_id,
                        alert_type="STRIKE_ESCALATION",
                        severity="warn",
                        summary=f"{task_id}: Strike #{new_strikes} escalated tier {prev_tier} -> {min_tier_override}",
                        details={
                            "task_id": task_id,
                            "strike_count": new_strikes,
                            "locked_out_agents": locked_agents,
                            "locked_out_tiers": locked_tiers,
                            "min_tier_override": min_tier_override,
                        },
                        created_at=now_iso,
                    )
                else:
                    next_state = "HELD"
                    requires_owner_esc = 1
                    hold_reason = (
                        f"Strike #{new_strikes} reached flagship tier ceiling (locked out {prev_agent!r}); "
                        "HELD for Head/Owner intervention."
                    )
                    escalation_note = hold_reason
                    self._create_alert_in_tx(
                        project_id=project_id,
                        alert_type="STRIKE_ESCALATION",
                        severity="critical",
                        summary=f"{task_id}: Strike #{new_strikes} at flagship ceiling -> HELD for Owner/Head intervention",
                        details={
                            "task_id": task_id,
                            "strike_count": new_strikes,
                            "locked_out_agents": locked_agents,
                            "locked_out_tiers": locked_tiers,
                        },
                        created_at=now_iso,
                    )

        self._conn.execute(
            """
            UPDATE tasks
            SET state = ?,
                cycle_number = ?,
                strike_count = ?,
                min_tier_override = ?,
                locked_out_agents_json = ?,
                locked_out_tiers_json = ?,
                requires_owner_escalation = ?,
                hold_reason = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                next_state,
                new_cycle,
                new_strikes,
                min_tier_override,
                json.dumps(locked_agents),
                json.dumps(locked_tiers),
                requires_owner_esc,
                hold_reason,
                now_iso,
                task_id,
            ),
        )
        append_event(
            self._conn,
            project_id=project_id,
            actor_type="verifier" if failed_stage == 1 else "head",
            actor_id=verifier_agent_id,
            event_type=f"STRIKE_{new_strikes}_FAIL",
            entity_type="task",
            entity_id=task_id,
            payload={
                "failed_stage": failed_stage,
                "strike_count": new_strikes,
                "next_state": next_state,
                "min_tier_override": min_tier_override,
                "locked_out_agents": locked_agents,
                "locked_out_tiers": locked_tiers,
                "summary": summary,
            },
            created_at=now_iso,
        )
        self._post_system_message_in_tx(
            project_id=project_id,
            task_id=task_id,
            channel="alert",
            body=f"Stage {failed_stage} FAIL on {task_id} by {verifier_agent_id}: {summary} | {escalation_note}",
            created_at=now_iso,
        )
        return {
            "strike_count": new_strikes,
            "next_state": next_state,
            "escalation_note": escalation_note,
            "min_tier_override": min_tier_override,
            "locked_out_agents": locked_agents,
            "locked_out_tiers": locked_tiers,
        }

    def submit_verdict(
        self,
        *,
        task_id: str,
        stage: int,
        agent_id: str,
        model: str,
        verdict: str,
        diff_commit_sha: str,
        summary: str,
        checks: list[dict[str, Any]],
        ticket_id: str | None = None,
        waiver_token: str | None = None,
    ) -> dict[str, Any]:
        if stage not in (1, 2):
            raise ValidationError("Verification stage must be 1 (independent verifier) or 2 (Head).")
        cleaned_verdict = verdict.strip().upper()
        if cleaned_verdict not in {"PASS", "FAIL"}:
            raise ValidationError("verdict must be 'PASS' or 'FAIL'.")
        cleaned_agent = agent_id.strip()
        if not cleaned_agent:
            raise ValidationError("agent_id cannot be empty.")
        cleaned_sha = diff_commit_sha.strip()
        if not cleaned_sha:
            raise ValidationError("diff_commit_sha cannot be empty.")
        if not summary.strip():
            raise ValidationError("Verdict summary cannot be empty.")

        validated_checks = self._validate_checks_rule10(checks, verdict=cleaned_verdict)

        with self._tx():
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            project_id = task_row["project_id"]
            cycle = int(task_row["cycle_number"])
            resolved = resolve_model_tier(self._conn, model)
            now_iso = self._now_iso()

            used_waiver_token: str | None = None
            verifier_ticket_id: str | None = None

            if stage == 1:
                if task_row["state"] != "STAGE_1_VERIFY":
                    raise StateTransitionError(
                        f"Task {task_id!r} is in state {task_row['state']!r}, expected STAGE_1_VERIFY for Stage 1 verdict."
                    )
                builder_row = self._conn.execute(
                    """
                    SELECT * FROM tickets
                    WHERE task_id = ? AND role = 'builder' AND cycle_number = ? AND status = 'SUBMITTED'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (task_id, cycle),
                ).fetchone()
                if builder_row is None:
                    raise StateTransitionError(f"No SUBMITTED builder ticket found for {task_id!r} cycle {cycle}.")
                if builder_row["commit_sha"] != cleaned_sha:
                    raise ValidationError(
                        f"Stage 1 diff_commit_sha {cleaned_sha!r} does not match submitted build commit "
                        f"{builder_row['commit_sha']!r}."
                    )

                # Locate verifier ticket if present
                if ticket_id:
                    v_row = self._conn.execute(
                        "SELECT * FROM tickets WHERE id = ? AND task_id = ? AND role = 'verifier'",
                        (ticket_id, task_id),
                    ).fetchone()
                    if v_row is None:
                        raise NotFoundError(f"Verifier ticket {ticket_id!r} not found for task {task_id!r}.")
                else:
                    v_row = self._conn.execute(
                        """
                        SELECT * FROM tickets
                        WHERE task_id = ? AND role = 'verifier' AND cycle_number = ? AND status = 'ACTIVE'
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (task_id, cycle),
                    ).fetchone()

                eff_waiver = waiver_token or (v_row["waiver_token"] if v_row is not None else None)
                if v_row is not None:
                    if v_row["status"] != "ACTIVE":
                        raise StateTransitionError(
                            f"Verifier ticket {v_row['id']!r} is in status {v_row['status']!r}, expected ACTIVE."
                        )
                    if v_row["assigned_agent_id"] != cleaned_agent:
                        raise PermissionDeniedError(
                            f"Verifier ticket {v_row['id']!r} is assigned to {v_row['assigned_agent_id']!r}, not {cleaned_agent!r}."
                        )
                    verifier_ticket_id = v_row["id"]
                else:
                    # Without an ACTIVE verifier ticket, require explicit Owner waive_stage1_3party token
                    if not eff_waiver:
                        raise GateViolationError(
                            "Stage 1 verification requires an ACTIVE verifier ticket issued by Head "
                            "(or an explicit Owner `waive_stage1_3party` unlock token)."
                        )

                # Strict 3-Party Separation Check (Rule 3)
                if cleaned_agent == builder_row["assigned_agent_id"]:
                    raise GateViolationError(
                        f"3-Party Gate violation (Rule 3): Stage 1 Verifier {cleaned_agent!r} "
                        "cannot match Builder agent_id."
                    )
                self._expire_stale_leases_in_tx(project_id)
                active_head = self._conn.execute(
                    "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                    (project_id,),
                ).fetchone()
                head_ids = {builder_row["issued_by_head_session"]}
                if active_head is not None:
                    head_ids.add(active_head["agent_id"])

                if cleaned_agent in head_ids:
                    if not eff_waiver:
                        raise GateViolationError(
                            f"3-Party Gate violation (Rule 3): Stage 1 Verifier {cleaned_agent!r} "
                            "must differ from BOTH Builder and Head. Only an Owner TTY `waive_stage1_3party` "
                            "token may waive this for trivial doc edits."
                        )
                    valid_waivers = self._resolve_valid_unlock_tokens_in_tx(
                        project_id=project_id,
                        task_id=task_id,
                        explicit_tokens=[eff_waiver],
                        action_type="waive_stage1_3party",
                    )
                    if not valid_waivers:
                        raise GateViolationError("Invalid or expired waive_stage1_3party token.")
                    used_waiver_token = valid_waivers[0]["token"]
                    self._consume_unlock_tokens_in_tx([used_waiver_token])
                    # Renew Head heartbeat if Head used the owner waiver
                    self._auto_renew_head_in_tx(project_id, cleaned_agent)
                elif eff_waiver and v_row is None:
                    valid_waivers = self._resolve_valid_unlock_tokens_in_tx(
                        project_id=project_id,
                        task_id=task_id,
                        explicit_tokens=[eff_waiver],
                        action_type="waive_stage1_3party",
                    )
                    if not valid_waivers:
                        raise GateViolationError("Invalid or expired waive_stage1_3party token.")
                    used_waiver_token = valid_waivers[0]["token"]
                    self._consume_unlock_tokens_in_tx([used_waiver_token])

            else:
                # Stage 2: Active signed-in Head ONLY
                if task_row["state"] != "STAGE_2_HEAD":
                    raise StateTransitionError(
                        f"Task {task_id!r} is in state {task_row['state']!r}, expected STAGE_2_HEAD for Stage 2 verdict."
                    )
                self._require_active_head_in_tx(project_id, cleaned_agent)

                stage1_pass = self._conn.execute(
                    """
                    SELECT * FROM verifications
                    WHERE task_id = ? AND cycle_number = ? AND stage = 1 AND verdict = 'PASS'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (task_id, cycle),
                ).fetchone()
                if stage1_pass is None:
                    raise GateViolationError(
                        f"Cannot sign Stage 2 verdict on {task_id!r}: no Stage 1 PASS exists for cycle {cycle}."
                    )
                if stage1_pass["diff_commit_sha"] != cleaned_sha:
                    raise ValidationError(
                        f"Stage 2 diff_commit_sha {cleaned_sha!r} does not match Stage 1 verified commit "
                        f"{stage1_pass['diff_commit_sha']!r}."
                    )

            ver_id = next_id(self._conn, "VER")
            self._conn.execute(
                """
                INSERT INTO verifications (
                    id, project_id, task_id, ticket_id, stage, cycle_number,
                    verifier_agent_id, verifier_model, verifier_tier, verdict,
                    summary, checks_json, diff_commit_sha, waiver_token, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ver_id,
                    project_id,
                    task_id,
                    verifier_ticket_id,
                    stage,
                    cycle,
                    cleaned_agent,
                    resolved["model"],
                    resolved["tier"],
                    cleaned_verdict,
                    summary.strip(),
                    json.dumps(validated_checks),
                    cleaned_sha,
                    used_waiver_token,
                    now_iso,
                ),
            )

            escalation: dict[str, Any] | None = None
            if cleaned_verdict == "PASS":
                if stage == 1:
                    if verifier_ticket_id:
                        self._conn.execute(
                            "UPDATE tickets SET status = 'COMPLETED', updated_at = ? WHERE id = ?",
                            (now_iso, verifier_ticket_id),
                        )
                    self._conn.execute(
                        "UPDATE tasks SET state = 'STAGE_2_HEAD', updated_at = ? WHERE id = ?",
                        (now_iso, task_id),
                    )
                    self._post_system_message_in_tx(
                        project_id=project_id,
                        task_id=task_id,
                        body=(
                            f"Stage 1 PASS on {task_id} by independent verifier {cleaned_agent} "
                            f"({resolved['model']}) @ {cleaned_sha[:12]} -> awaiting Stage 2 Head review."
                        ),
                        created_at=now_iso,
                    )
                else:
                    self._post_system_message_in_tx(
                        project_id=project_id,
                        task_id=task_id,
                        body=(
                            f"Stage 2 Head PASS signed on {task_id} by {cleaned_agent} "
                            f"({resolved['model']}) @ {cleaned_sha[:12]} -> authorized to land."
                        ),
                        created_at=now_iso,
                    )
            else:
                escalation = self._handle_strike_failure_in_tx(
                    task_row=task_row,
                    failed_stage=stage,
                    summary=summary.strip(),
                    verifier_agent_id=cleaned_agent,
                    now_iso=now_iso,
                )

            append_event(
                self._conn,
                project_id=project_id,
                actor_type="verifier" if stage == 1 else "head",
                actor_id=cleaned_agent,
                event_type=f"STAGE_{stage}_VERDICT_{cleaned_verdict}",
                entity_type="verification",
                entity_id=ver_id,
                payload={
                    "task_id": task_id,
                    "cycle_number": cycle,
                    "commit_sha": cleaned_sha,
                    "model": resolved["model"],
                    "tier": resolved["tier"],
                    "waiver_token": used_waiver_token,
                },
                created_at=now_iso,
            )

            ver_row = self._conn.execute("SELECT * FROM verifications WHERE id = ?", (ver_id,)).fetchone()
            updated_task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return {
                "verification": self._format_verification(ver_row),
                "task": self._format_task(updated_task),
                "escalation": escalation,
            }

    # ------------------------------------------------------------------
    # Atomic Land & Hook Authorization Check (Rules 2, 3, 5, 6, 12)
    # ------------------------------------------------------------------

    def verify_commit_authorization(
        self,
        *,
        project_id: str,
        commit_sha: str,
        touched_paths: list[str],
        deleted_paths: list[str] | None = None,
        task_id: str | None = None,
        unlock_tokens: list[str] | None = None,
    ) -> dict[str, Any]:
        """Verify whether a commit/diff has signed Stage 1 + Stage 2 approval and passes all locks."""
        with self._tx():
            proj = self._get_project_row(project_id)
            reasons: list[str] = []

            if task_id:
                task_rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ? AND project_id = ?", (task_id, project_id)
                ).fetchall()
            else:
                task_rows = self._conn.execute(
                    """
                    SELECT DISTINCT t.*
                    FROM tasks t
                    JOIN verifications v ON v.task_id = t.id
                    WHERE t.project_id = ? AND v.diff_commit_sha = ?
                    ORDER BY t.updated_at DESC
                    """,
                    (project_id, commit_sha),
                ).fetchall()

            matched_task: sqlite3.Row | None = None
            stage1_row: sqlite3.Row | None = None
            stage2_row: sqlite3.Row | None = None

            for t in task_rows:
                s1 = self._conn.execute(
                    """
                    SELECT * FROM verifications
                    WHERE task_id = ? AND cycle_number = ? AND stage = 1 AND verdict = 'PASS' AND diff_commit_sha = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (t["id"], t["cycle_number"], commit_sha),
                ).fetchone()
                s2 = self._conn.execute(
                    """
                    SELECT * FROM verifications
                    WHERE task_id = ? AND cycle_number = ? AND stage = 2 AND verdict = 'PASS' AND diff_commit_sha = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (t["id"], t["cycle_number"], commit_sha),
                ).fetchone()
                if s1 is not None and s2 is not None:
                    matched_task = t
                    stage1_row = s1
                    stage2_row = s2
                    break

            if matched_task is None:
                reasons.append(
                    f"No task found with signed Stage 1 PASS and Stage 2 PASS for commit {commit_sha!r}."
                )

            locks = self._active_locks_for_project_in_tx(project_id)
            caller_tier = None
            builder_ticket_id = None
            combined_tokens = list(unlock_tokens or [])
            if matched_task is not None:
                b_row = self._conn.execute(
                    """
                    SELECT id, assigned_tier, used_unlock_tokens_json FROM tickets
                    WHERE task_id = ? AND role = 'builder' AND cycle_number = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (matched_task["id"], matched_task["cycle_number"]),
                ).fetchone()
                if b_row:
                    builder_ticket_id = b_row["id"]
                    caller_tier = b_row["assigned_tier"]
                    for tok in json.loads(b_row["used_unlock_tokens_json"]):
                        if tok not in combined_tokens:
                            combined_tokens.append(tok)

            tokens = self._resolve_valid_unlock_tokens_in_tx(
                project_id=project_id,
                task_id=matched_task["id"] if matched_task else task_id,
                ticket_id=builder_ticket_id,
                explicit_tokens=combined_tokens or None,
            )

            lock_check = evaluate_locks_and_deletions(
                paths=list(touched_paths),
                deleted_paths=list(deleted_paths or []),
                locks=locks,
                unlock_tokens=tokens,
                repo_path=proj["repo_path"],
                caller_tier=caller_tier,
            )
            if not lock_check["allowed"]:
                reasons.extend(v["message"] for v in lock_check["violations"])

            return {
                "authorized": len(reasons) == 0,
                "project_id": project_id,
                "commit_sha": commit_sha,
                "task_id": matched_task["id"] if matched_task else task_id,
                "stage1_verification_id": stage1_row["id"] if stage1_row else None,
                "stage2_verification_id": stage2_row["id"] if stage2_row else None,
                "lock_check": lock_check,
                "reasons": reasons,
            }

    def land_task(
        self,
        *,
        task_id: str,
        head_agent_id: str,
        landed_commit_sha: str,
        sync_live_sha: str | None = None,
        sync_local_sha: str | None = None,
        sync_github_sha: str | None = None,
        gate_checks: list[dict[str, Any]] | None = None,
        unlock_tokens: list[str] | None = None,
    ) -> dict[str, Any]:
        cleaned_sha = landed_commit_sha.strip()
        if not cleaned_sha:
            raise ValidationError("landed_commit_sha cannot be empty.")

        validated_gates: list[dict[str, Any]] = []
        if gate_checks is not None:
            validated_gates = self._validate_checks_rule10(gate_checks, verdict="PASS")

        with self._tx():
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            project_id = task_row["project_id"]
            self._require_active_head_in_tx(project_id, head_agent_id)

            if task_row["state"] != "STAGE_2_HEAD":
                raise StateTransitionError(
                    f"Cannot land task {task_id!r} in state {task_row['state']!r} (must be STAGE_2_HEAD)."
                )

            cycle = int(task_row["cycle_number"])
            s1 = self._conn.execute(
                """
                SELECT * FROM verifications
                WHERE task_id = ? AND cycle_number = ? AND stage = 1 AND verdict = 'PASS'
                ORDER BY created_at DESC LIMIT 1
                """,
                (task_id, cycle),
            ).fetchone()
            s2 = self._conn.execute(
                """
                SELECT * FROM verifications
                WHERE task_id = ? AND cycle_number = ? AND stage = 2 AND verdict = 'PASS'
                ORDER BY created_at DESC LIMIT 1
                """,
                (task_id, cycle),
            ).fetchone()
            if s1 is None or s2 is None:
                raise GateViolationError(
                    f"Cannot land task {task_id!r}: both Stage 1 PASS and Stage 2 Head PASS are required."
                )

            builder_row = self._conn.execute(
                """
                SELECT * FROM tickets
                WHERE task_id = ? AND role = 'builder' AND cycle_number = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (task_id, cycle),
            ).fetchone()

            if builder_row is not None:
                proj = self._get_project_row(project_id)
                locks = self._active_locks_for_project_in_tx(project_id)
                explicit_list = list(unlock_tokens or [])
                historical_tokens = [
                    tok
                    for tok in json.loads(builder_row["used_unlock_tokens_json"])
                    if tok not in explicit_list
                ]
                tokens = self._resolve_valid_unlock_tokens_in_tx(
                    project_id=project_id,
                    task_id=task_id,
                    ticket_id=builder_row["id"],
                    explicit_tokens=explicit_list or None,
                )
                for tok in historical_tokens:
                    try:
                        tokens.extend(
                            self._resolve_valid_unlock_tokens_in_tx(
                                project_id=project_id,
                                task_id=task_id,
                                ticket_id=builder_row["id"],
                                explicit_tokens=[tok],
                            )
                        )
                    except PermissionDeniedError:
                        # Historical build-time token expired/revoked since submission;
                        # allow fresh valid tokens passed at land time to authorize landing.
                        if not explicit_list:
                            raise
                eval_res = evaluate_locks_and_deletions(
                    paths=json.loads(builder_row["touched_paths_json"]),
                    deleted_paths=json.loads(builder_row["deleted_paths_json"]),
                    locks=locks,
                    unlock_tokens=tokens,
                    repo_path=proj["repo_path"],
                    caller_tier=builder_row["assigned_tier"],
                )
                if not eval_res["allowed"]:
                    msg = "; ".join(v["message"] for v in eval_res["violations"])
                    raise LockViolationError(
                        f"Landing blocked by active lock/deletion policy: {msg}",
                        details={"violations": eval_res["violations"]},
                    )

            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE tasks
                SET state = 'LANDED',
                    landed_commit_sha = ?,
                    landed_at = ?,
                    sync_live_sha = ?,
                    sync_local_sha = ?,
                    sync_github_sha = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    cleaned_sha,
                    now_iso,
                    sync_live_sha.strip() if sync_live_sha else cleaned_sha,
                    sync_local_sha.strip() if sync_local_sha else cleaned_sha,
                    sync_github_sha.strip() if sync_github_sha else None,
                    now_iso,
                    task_id,
                ),
            )
            if builder_row is not None:
                self._conn.execute(
                    "UPDATE tickets SET status = 'COMPLETED', updated_at = ? WHERE id = ?",
                    (now_iso, builder_row["id"]),
                )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type="head",
                actor_id=head_agent_id,
                event_type="TASK_LANDED",
                entity_type="task",
                entity_id=task_id,
                payload={
                    "landed_commit_sha": cleaned_sha,
                    "stage1_id": s1["id"],
                    "stage2_id": s2["id"],
                    "sync_live_sha": sync_live_sha or cleaned_sha,
                    "sync_local_sha": sync_local_sha or cleaned_sha,
                    "sync_github_sha": sync_github_sha,
                    "gate_checks": validated_gates,
                },
                created_at=now_iso,
            )
            self._post_system_message_in_tx(
                project_id=project_id,
                task_id=task_id,
                body=f"Task {task_id} LANDED by Head {head_agent_id} @ {cleaned_sha[:12]} (Stage 1={s1['id']}, Stage 2={s2['id']}).",
                created_at=now_iso,
            )
            # Queue Deck auto-unlock: in this same transaction, every STAGED task whose
            # dependencies have now all LANDED becomes QUEUED (its pre-staged ticket, if
            # any, is takeable from this instant).
            unlocked = self._unstage_ready_tasks_in_tx(
                project_id=project_id,
                unlocked_by=task_id,
                actor_type="system",
                actor_id="system",
                now=self._now(),
            )
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            out = self._format_task(updated)
            out["unlocked_tasks"] = unlocked
            return out

    # ------------------------------------------------------------------
    # Queue Deck: dependencies, lanes, pause, priority, and the zero-stall wait
    # ------------------------------------------------------------------

    def _rearrange_guard_in_tx(self, task_id: str, *, what: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Task {task_id!r} not found.")
        if row["state"] not in _REARRANGEABLE_STATES:
            raise StateTransitionError(
                f"Cannot change the {what} of task {task_id!r} in state {row['state']!r} "
                "(only while it is STAGED, QUEUED or HELD: once building, the work is under way)."
            )
        return row

    def set_task_dependencies(
        self,
        *,
        task_id: str,
        depends_on: list[str] | None,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        """Head or Owner: replace a task's depends_on (empty list clears it).

        Rejects unknown ids, other projects, self-dependency and cycles. A QUEUED
        task that gains an unmet dependency goes back to STAGED; a STAGED task whose
        remaining dependencies have all LANDED becomes QUEUED.
        """
        with self._tx():
            row = self._rearrange_guard_in_tx(task_id, what="dependencies")
            project_id = row["project_id"]
            if not owner_tty:
                self._require_active_head_in_tx(project_id, agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            deps = self._validate_dependencies_in_tx(project_id=project_id, task_id=task_id, depends_on=depends_on)
            previous = json.loads(row["depends_on_json"] or "[]")
            now = self._now()
            now_iso = now.isoformat(timespec="seconds")
            self._conn.execute(
                "UPDATE tasks SET depends_on_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(deps), now_iso, task_id),
            )
            waiting_on, _blocked = self._dependency_status_in_tx(deps)
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_DEPENDENCIES_CHANGED",
                entity_type="task",
                entity_id=task_id,
                payload={"previous": previous, "depends_on": deps, "waiting_on": waiting_on},
                created_at=now_iso,
            )
            if row["state"] == "QUEUED" and waiting_on:
                self._conn.execute(
                    "UPDATE tasks SET state = 'STAGED', updated_at = ? WHERE id = ?", (now_iso, task_id)
                )
                append_event(
                    self._conn,
                    project_id=project_id,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_type="TASK_STAGED",
                    entity_type="task",
                    entity_id=task_id,
                    payload={"reason": "DEPENDENCIES_ADDED", "waiting_on": waiting_on},
                    created_at=now_iso,
                )
            elif row["state"] == "STAGED" and not waiting_on:
                self._unstage_ready_tasks_in_tx(
                    project_id=project_id,
                    unlocked_by=None,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    now=now,
                    only_task_id=task_id,
                )
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            out = self._format_task(updated)
            out["waiting_on"], out["blocked_by"] = self._dependency_status_in_tx(deps)
            return out

    def set_task_lane(
        self,
        *,
        task_id: str,
        lane: str | None,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        """Head or Owner: move a not-yet-building task to another lane (None = back to the derived lane).

        Moving a task out of, or into, a lane the Owner has paused needs the Owner:
        otherwise re-laning would be a way round the pause.
        """
        with self._tx():
            row = self._rearrange_guard_in_tx(task_id, what="lane")
            project_id = row["project_id"]
            new_lane = normalize_lane(lane)
            old_eff = self._task_lane(row)
            new_eff = new_lane or derive_lane(row["specialist_tag"], row["required_tier"])
            if not owner_tty:
                self._require_active_head_in_tx(project_id, agent_id)
                for touched in {old_eff, new_eff}:
                    if self._lane_pause_row_in_tx(project_id, touched) is not None:
                        raise OwnerTTYRequiredError(
                            f"Lane {touched!r} is paused by the Owner: moving task {task_id!r} "
                            "out of or into it requires interactive Owner TTY approval."
                        )
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE tasks SET lane = ?, updated_at = ? WHERE id = ?", (new_lane, now_iso, task_id)
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_LANE_CHANGED",
                entity_type="task",
                entity_id=task_id,
                payload={"previous_lane": old_eff, "lane": new_eff, "explicit": new_lane is not None},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._format_task(updated)

    def set_task_priority(
        self,
        *,
        task_id: str,
        priority: int | str,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        """Owner (interactive TTY) or the active Head: bump a task's priority (1 urgent, 2 normal, 3 low)."""
        prio = self._parse_priority_value(priority)
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Task {task_id!r} not found.")
            if row["state"] in _TERMINAL_STATES:
                raise StateTransitionError(
                    f"Cannot change the priority of task {task_id!r} in terminal state {row['state']!r}."
                )
            if not owner_tty:
                if not agent_id or not str(agent_id).strip():
                    raise OwnerTTYRequiredError(
                        f"Action 'queue priority {task_id}' is restricted to interactive Owner TTY use "
                        "(or the active Head, with its agent_id)."
                    )
                self._require_active_head_in_tx(row["project_id"], agent_id)
            actor_type = "owner" if owner_tty else "head"
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE tasks SET priority = ?, updated_at = ? WHERE id = ?", (prio, now_iso, task_id)
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="TASK_PRIORITY_CHANGED",
                entity_type="task",
                entity_id=task_id,
                payload={"previous": row["priority"], "priority": prio},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._format_task(updated)

    def _format_lane_pause(self, project_id: str, lane: str, row: sqlite3.Row | None) -> dict[str, Any]:
        paused = bool(row["paused"]) if row is not None else False
        return {
            "project_id": project_id,
            "lane": lane,
            "paused": paused,
            "pause_reason": row["reason"] if paused and row is not None else None,
            "paused_at": row["paused_at"] if paused and row is not None else None,
            "paused_by": row["paused_by"] if paused and row is not None else None,
        }

    def set_lane_pause(
        self,
        *,
        project_id: str,
        lane: str,
        paused: bool,
        reason: str = "",
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        """Owner-only (real interactive TTY): pause or resume one lane of one project.

        A paused lane hands out nothing: its tickets cannot be taken or assigned and
        nyx-board-wait reports LANE_PAUSED. Work already being built is not interrupted.
        `verifier` pauses Stage 1 verifier tickets; the Head's lane cannot be paused.
        """
        verb = "pause" if paused else "resume"
        self._require_owner_tty(owner_tty, f"queue {verb} {project_id}/{lane}")
        norm = normalize_lane(lane, allow_role=True)
        if norm is None:
            raise ValidationError("A lane name is required.")
        if norm == "head":
            raise ValidationError("The Head's lane cannot be paused: Head must always be able to review and land.")
        clean_reason = (reason or "").strip() or None
        with self._tx():
            self._get_project_row(project_id)
            now_iso = self._now_iso()
            existing = self._conn.execute(
                "SELECT * FROM lane_pauses WHERE project_id = ? AND lane = ?", (project_id, norm)
            ).fetchone()
            was_paused = bool(existing["paused"]) if existing is not None else False
            if paused:
                self._conn.execute(
                    """
                    INSERT INTO lane_pauses (project_id, lane, paused, reason, paused_at, paused_by, updated_at)
                    VALUES (?, ?, 1, ?, ?, 'owner', ?)
                    ON CONFLICT(project_id, lane) DO UPDATE SET
                        paused = 1,
                        reason = excluded.reason,
                        paused_at = CASE WHEN lane_pauses.paused = 1 THEN lane_pauses.paused_at ELSE excluded.paused_at END,
                        paused_by = 'owner',
                        updated_at = excluded.updated_at
                    """,
                    (project_id, norm, clean_reason, now_iso, now_iso),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO lane_pauses (project_id, lane, paused, reason, paused_at, paused_by, updated_at)
                    VALUES (?, ?, 0, NULL, NULL, NULL, ?)
                    ON CONFLICT(project_id, lane) DO UPDATE SET
                        paused = 0, reason = NULL, paused_at = NULL, paused_by = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (project_id, norm, now_iso),
                )
            if paused != was_paused or paused:
                append_event(
                    self._conn,
                    project_id=project_id,
                    actor_type="owner",
                    actor_id="owner",
                    event_type="LANE_PAUSED" if paused else "LANE_RESUMED",
                    entity_type="lane",
                    entity_id=norm,
                    payload={"lane": norm, "reason": clean_reason, "was_paused": was_paused},
                    created_at=now_iso,
                )
                if paused != was_paused:
                    why = f": {clean_reason}" if clean_reason else ""
                    self._post_system_message_in_tx(
                        project_id=project_id,
                        channel="owner",
                        body=(
                            f"Owner PAUSED lane [{norm}]{why}. Nothing is handed out in this lane until it is resumed."
                            if paused
                            else f"Owner RESUMED lane [{norm}]. Ready tickets in this lane can be taken again."
                        ),
                        created_at=now_iso,
                    )
            row = self._conn.execute(
                "SELECT * FROM lane_pauses WHERE project_id = ? AND lane = ?", (project_id, norm)
            ).fetchone()
            return self._format_lane_pause(project_id, norm, row)

    def queue_show(
        self,
        *,
        project_id: str,
        include_all: bool = False,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """The queue deck of one project: every lane with its pause state and counts, and every
        STAGED / QUEUED / BUILDING task with what it waits on and its pre-staged ticket."""
        with self._tx():
            self._get_project_row(project_id)
            self._auto_renew_head_in_tx(project_id, agent_id)
            now = self._now()
            task_rows = self._conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? ORDER BY priority ASC, created_at ASC, id ASC",
                (project_id,),
            ).fetchall()
            state_by_id = {r["id"]: r["state"] for r in task_rows}
            pauses = {
                r["lane"]: r
                for r in self._conn.execute(
                    "SELECT * FROM lane_pauses WHERE project_id = ?", (project_id,)
                ).fetchall()
            }
            open_builder: dict[str, sqlite3.Row] = {}
            for tk in self._conn.execute(
                """
                SELECT * FROM tickets
                WHERE project_id = ? AND role = 'builder' AND status IN ('ISSUED', 'ACTIVE')
                ORDER BY created_at ASC
                """,
                (project_id,),
            ).fetchall():
                open_builder[tk["task_id"]] = tk

            shown_states = (
                ("STAGED", "QUEUED", "BUILDING", "STAGE_1_VERIFY", "STAGE_2_HEAD", "HELD")
                if include_all
                else ("STAGED", "QUEUED", "BUILDING")
            )
            counts: dict[str, dict[str, int]] = {}
            tasks_out: list[dict[str, Any]] = []
            for row in task_rows:
                if row["state"] in _TERMINAL_STATES:
                    continue
                lane = self._task_lane(row)
                lane_counts = counts.setdefault(lane, {"staged": 0, "ready": 0, "building": 0})
                if row["state"] == "STAGED":
                    lane_counts["staged"] += 1
                elif row["state"] == "QUEUED":
                    lane_counts["ready"] += 1
                elif row["state"] == "BUILDING":
                    lane_counts["building"] += 1
                if row["state"] not in shown_states:
                    continue
                deps = json.loads(row["depends_on_json"] or "[]")
                waiting_on = [d for d in deps if state_by_id.get(d) != "LANDED"]
                blocked_by = [d for d in deps if state_by_id.get(d) in ("SUPERSEDED", None)]
                tk = open_builder.get(row["id"])
                issued = tk if tk is not None and tk["status"] == "ISSUED" else None
                active = tk if tk is not None and tk["status"] == "ACTIVE" else None
                lane_paused = lane in pauses and bool(pauses[lane]["paused"])
                tasks_out.append(
                    {
                        "id": row["id"],
                        "state": row["state"],
                        "lane": lane,
                        "priority": row["priority"],
                        "depends_on": deps,
                        "waiting_on": waiting_on,
                        "ticket": issued["id"] if issued is not None else None,
                        "worktree": tk["worktree_path"] if tk is not None else None,
                        # Extras beyond the UI contract (additive):
                        "title": row["title"],
                        "blocked_by": blocked_by,
                        "ticket_ready": bool(
                            issued is not None
                            and row["state"] == "QUEUED"
                            and not lane_paused
                            and parse_iso(issued["expires_at"]) > now
                        ),
                        "active_ticket": active["id"] if active is not None else None,
                    }
                )

            lane_names = sorted(set(counts) | {ln for ln, r in pauses.items() if r["paused"]})
            lanes_out = []
            for ln in lane_names:
                pause = self._format_lane_pause(project_id, ln, pauses.get(ln))
                c = counts.get(ln, {"staged": 0, "ready": 0, "building": 0})
                lanes_out.append(
                    {
                        "lane": ln,
                        "paused": pause["paused"],
                        "pause_reason": pause["pause_reason"],
                        "paused_at": pause["paused_at"],
                        "staged": c["staged"],
                        "ready": c["ready"],
                        "building": c["building"],
                        "paused_by": pause["paused_by"],
                    }
                )
            return {"project_id": project_id, "lanes": lanes_out, "tasks": tasks_out}

    def _queue_recent_messages(self, project_id: str, limit: int = 4) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE project_id = ? ORDER BY id DESC LIMIT ?", (project_id, limit)
        ).fetchall()
        out = [dict(r) for r in rows]
        out.reverse()
        return out

    def _queue_task_brief(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "state": row["state"],
            "lane": self._task_lane(row),
            "priority": row["priority"],
            "cycle_number": row["cycle_number"],
            "specialist_tag": row["specialist_tag"],
            "depends_on": json.loads(row["depends_on_json"] or "[]"),
        }

    def queue_next(
        self,
        *,
        project_id: str,
        lane: str,
        claim: bool = False,
        agent_id: str | None = None,
        model: str | None = None,
        specialist_tag: str | None = None,
        waiver_token: str | None = None,
        since_event_id: int | None = None,
        caller_pid: int | None = None,
    ) -> dict[str, Any]:
        """One look at what a lane has to do right now (never blocks; `queue_wait` is the waiting form).

        Builder lane (any lane name, or `any`): the next READY pre-staged builder ticket, i.e.
        ISSUED, task QUEUED (dependencies landed), lane not paused. With `claim` it is taken
        for `agent_id`/`model` in the same transaction, under every rule `take_ticket` enforces.
        `verifier`: a build awaiting Stage 1 (a takeable verifier ticket if one was issued).
        `head`: a task that passed Stage 1 and awaits the Head's Stage 2 review and landing.
        """
        wait_lane = normalize_lane(lane, allow_role=True, allow_wildcard=True)
        if wait_lane is None:
            raise ValidationError("A lane is required (a builder lane such as opus or fable, or verifier, head, any).")
        if claim:
            if wait_lane == "head":
                raise ValidationError("--claim does not apply to the head lane: there is no ticket to take.")
            if not agent_id or not str(agent_id).strip() or not model or not str(model).strip():
                raise ValidationError("--claim needs both --agent-id and --model.")
        since = int(since_event_id) if since_event_id is not None else None

        with self._lock:
            self._get_project_row(project_id)
            if claim:
                resolve_model_tier(self._conn, str(model))  # an unknown model is an error now, not a silent skip
            now = self._now()
            cursor = int(
                self._conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS m FROM events WHERE project_id = ?", (project_id,)
                ).fetchone()["m"]
            )
            task_rows = self._conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? ORDER BY priority ASC, created_at ASC, id ASC",
                (project_id,),
            ).fetchall()
            tasks_by_id = {r["id"]: r for r in task_rows}
            paused_lanes = {
                r["lane"]: r
                for r in self._conn.execute(
                    "SELECT * FROM lane_pauses WHERE project_id = ? AND paused = 1", (project_id,)
                ).fetchall()
            }
            base: dict[str, Any] = {"lane": wait_lane, "project_id": project_id, "cursor": cursor}

            def _fresh_task_ids(event_types: tuple[str, ...]) -> set[str] | None:
                """Tasks whose wake-up event is newer than --since (None = no filter)."""
                if since is None:
                    return None
                marks = ",".join("?" for _ in event_types)
                fresh: set[str] = set()
                for ev in self._conn.execute(
                    f"SELECT entity_type, entity_id, payload_json FROM events "
                    f"WHERE project_id = ? AND id > ? AND event_type IN ({marks})",
                    (project_id, since, *event_types),
                ).fetchall():
                    if ev["entity_type"] == "task" and ev["entity_id"]:
                        fresh.add(ev["entity_id"])
                    else:
                        tid = json.loads(ev["payload_json"] or "{}").get("task_id")
                        if tid:
                            fresh.add(tid)
                return fresh

            def _pending(remaining: int, skipped: list[dict[str, Any]] | None = None) -> dict[str, Any]:
                if task_rows and remaining == 0:
                    return {"status": "ALL_DONE", **base}
                out = {
                    "status": "WAIT_AGAIN",
                    **base,
                    "remaining_lane_tasks": remaining,
                    "note": "Nothing ready in this lane yet. Call nyx-board-wait again.",
                }
                if skipped:
                    out["skipped"] = skipped
                    out["note"] = (
                        "Tickets are ready in this lane but none could be claimed by this agent "
                        "(see skipped). Call nyx-board-wait again."
                    )
                return out

            def _paused(pause_rows: list[sqlite3.Row], remaining: int, held_back: list[str]) -> dict[str, Any]:
                first = pause_rows[0]
                return {
                    "status": "LANE_PAUSED",
                    **base,
                    "paused": True,
                    "paused_lanes": [r["lane"] for r in pause_rows],
                    "pause_reason": first["reason"],
                    "paused_at": first["paused_at"],
                    "held_back_tickets": held_back,
                    "remaining_lane_tasks": remaining,
                    "note": (
                        "The Owner paused this lane: no ticket is handed out until it is resumed. "
                        "Call nyx-board-wait again."
                    ),
                }

            def _try_claim(candidates: list[sqlite3.Row]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
                skipped: list[dict[str, Any]] = []
                for tk in candidates:
                    try:
                        taken = self.take_ticket(
                            ticket_id=tk["id"],
                            agent_id=str(agent_id),
                            model=str(model),
                            specialist_tag=specialist_tag,
                            waiver_token=waiver_token,
                            caller_pid=caller_pid,
                        )
                        return taken, skipped
                    except BoardError as exc:
                        # Locked out, wrong specialist, tier too low, same agent as the builder,
                        # or someone else took it first: this ticket is not for this agent.
                        skipped.append({"ticket": tk["id"], "task": tk["task_id"], "code": exc.code, "message": exc.message})
                return None, skipped

            def _already_held(role: str) -> dict[str, Any] | None:
                """With --claim: the open ticket this agent already holds in the lane, if any.

                One job at a time per agent. It also makes a claim safe to repeat: if the
                answer to an earlier claim never reached the worker (killed waiter, daemon
                restart), asking again returns the same ticket instead of a second one.
                """
                if not claim:
                    return None
                want_state = "BUILDING" if role == "builder" else "STAGE_1_VERIFY"
                for tk in self._conn.execute(
                    """
                    SELECT * FROM tickets
                    WHERE project_id = ? AND role = ? AND status = 'ACTIVE' AND assigned_agent_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (project_id, role, str(agent_id).strip()),
                ).fetchall():
                    held_task = tasks_by_id.get(tk["task_id"])
                    if held_task is None or held_task["state"] != want_state:
                        continue
                    if tk["cycle_number"] != held_task["cycle_number"] or parse_iso(tk["expires_at"]) <= now:
                        continue
                    if role == "builder" and wait_lane != WILDCARD_LANE and self._task_lane(held_task) != wait_lane:
                        continue
                    out: dict[str, Any] = {
                        "status": "TICKET_READY",
                        **base,
                        "claimed": True,
                        "resumed": True,
                        "recommended_ticket": self._format_ticket(tk),
                        "task": self._queue_task_brief(held_task),
                    }
                    if role == "verifier":
                        build = self._conn.execute(
                            """
                            SELECT * FROM tickets
                            WHERE task_id = ? AND role = 'builder' AND cycle_number = ? AND status = 'SUBMITTED'
                            ORDER BY created_at DESC LIMIT 1
                            """,
                            (held_task["id"], held_task["cycle_number"]),
                        ).fetchone()
                        out["commit_sha"] = build["commit_sha"] if build is not None else None
                        out["builder_agent_id"] = build["assigned_agent_id"] if build is not None else None
                    out["all_matching_tickets"] = [tk["id"]]
                    out["recent_messages"] = self._queue_recent_messages(project_id)
                    out["note"] = (
                        f"{agent_id} already holds {tk['id']} and has not finished it. "
                        "Finish it (or ask Head to release it) before claiming another."
                    )
                    return out
                return None

            # ---- head: tasks that passed Stage 1 and await Stage 2 review + landing
            if wait_lane == "head":
                remaining = sum(1 for r in task_rows if r["state"] not in _TERMINAL_STATES)
                fresh = _fresh_task_ids(("STAGE_1_VERDICT_PASS",))
                ready = [
                    r for r in task_rows
                    if r["state"] == "STAGE_2_HEAD" and (fresh is None or r["id"] in fresh)
                ]
                if not ready:
                    return _pending(remaining)
                first = ready[0]
                s1 = self._conn.execute(
                    """
                    SELECT * FROM verifications
                    WHERE task_id = ? AND cycle_number = ? AND stage = 1 AND verdict = 'PASS'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (first["id"], first["cycle_number"]),
                ).fetchone()
                return {
                    "status": "HEAD_REVIEW_READY",
                    **base,
                    "task": self._queue_task_brief(first),
                    "commit_sha": s1["diff_commit_sha"] if s1 is not None else None,
                    "stage1_verification": self._format_verification(s1) if s1 is not None else None,
                    "all_ready_tasks": [r["id"] for r in ready],
                    "recent_messages": self._queue_recent_messages(project_id),
                    "note": "Stage 1 passed. Review the diff, sign the Stage 2 verdict, then land it.",
                }

            # ---- verifier: builds awaiting independent Stage 1 verification
            if wait_lane == "verifier":
                held = _already_held("verifier")
                if held is not None:
                    return held
                remaining = sum(1 for r in task_rows if r["state"] not in _TERMINAL_STATES)
                in_verify = [r for r in task_rows if r["state"] == "STAGE_1_VERIFY"]
                open_v = {
                    tk["task_id"]: tk
                    for tk in self._conn.execute(
                        "SELECT * FROM tickets WHERE project_id = ? AND role = 'verifier' AND status IN ('ISSUED', 'ACTIVE')",
                        (project_id,),
                    ).fetchall()
                }
                takeable = [
                    open_v[r["id"]]
                    for r in in_verify
                    if r["id"] in open_v
                    and open_v[r["id"]]["status"] == "ISSUED"
                    and open_v[r["id"]]["cycle_number"] == r["cycle_number"]
                    and parse_iso(open_v[r["id"]]["expires_at"]) > now
                ]
                unticketed = [r for r in in_verify if r["id"] not in open_v]
                pause_row = paused_lanes.get("verifier")
                if pause_row is not None:
                    if takeable or unticketed:
                        return _paused([pause_row], remaining, [tk["id"] for tk in takeable])
                    return _pending(remaining)
                skipped: list[dict[str, Any]] = []
                if takeable:
                    ticket: dict[str, Any] | None
                    if claim:
                        ticket, skipped = _try_claim(takeable)
                    else:
                        ticket = self._format_ticket(takeable[0])
                    if ticket is not None:
                        task_row = self._conn.execute(
                            "SELECT * FROM tasks WHERE id = ?", (ticket["task_id"],)
                        ).fetchone()
                        build = self._conn.execute(
                            """
                            SELECT * FROM tickets
                            WHERE task_id = ? AND role = 'builder' AND cycle_number = ? AND status = 'SUBMITTED'
                            ORDER BY created_at DESC LIMIT 1
                            """,
                            (task_row["id"], task_row["cycle_number"]),
                        ).fetchone()
                        return {
                            "status": "TICKET_READY",
                            **base,
                            "claimed": bool(claim),
                            "recommended_ticket": ticket,
                            "task": self._queue_task_brief(task_row),
                            "commit_sha": build["commit_sha"] if build is not None else None,
                            "builder_agent_id": build["assigned_agent_id"] if build is not None else None,
                            "all_matching_tickets": [tk["id"] for tk in takeable],
                            "recent_messages": self._queue_recent_messages(project_id),
                        }
                fresh = _fresh_task_ids(("BUILD_SUBMITTED",))
                news = [r for r in unticketed if fresh is None or r["id"] in fresh]
                if news:
                    first = news[0]
                    build = self._conn.execute(
                        """
                        SELECT * FROM tickets
                        WHERE task_id = ? AND role = 'builder' AND cycle_number = ? AND status = 'SUBMITTED'
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (first["id"], first["cycle_number"]),
                    ).fetchone()
                    return {
                        "status": "VERIFY_READY",
                        **base,
                        "task": self._queue_task_brief(first),
                        "commit_sha": build["commit_sha"] if build is not None else None,
                        "builder_agent_id": build["assigned_agent_id"] if build is not None else None,
                        "all_ready_tasks": [r["id"] for r in news],
                        "recent_messages": self._queue_recent_messages(project_id),
                        "note": (
                            "A build was submitted and awaits Stage 1, but no verifier ticket is issued for it "
                            "yet. Ask Head for one (Head can pre-stage it: ticket issue --role verifier --prestage)."
                        ),
                    }
                return _pending(remaining, skipped)

            # ---- builder lanes: the next READY pre-staged ticket
            def _in_lane(row: sqlite3.Row) -> bool:
                return wait_lane == WILDCARD_LANE or self._task_lane(row) == wait_lane

            held = _already_held("builder")
            if held is not None:
                return held
            remaining = sum(1 for r in task_rows if r["state"] not in _TERMINAL_STATES and _in_lane(r))
            issued = self._conn.execute(
                "SELECT * FROM tickets WHERE project_id = ? AND role = 'builder' AND status = 'ISSUED'",
                (project_id,),
            ).fetchall()
            ready: list[sqlite3.Row] = []
            held_back: list[sqlite3.Row] = []
            for tk in issued:
                task_row = tasks_by_id.get(tk["task_id"])
                if task_row is None or not _in_lane(task_row):
                    continue
                if task_row["state"] != "QUEUED" or task_row["requires_owner_escalation"]:
                    continue  # STAGED (dependencies not landed) or otherwise not buildable yet
                if tk["cycle_number"] != task_row["cycle_number"] or parse_iso(tk["expires_at"]) <= now:
                    continue
                if self._task_lane(task_row) in paused_lanes:
                    held_back.append(tk)
                    continue
                ready.append(tk)

            def _order(tk: sqlite3.Row) -> tuple[Any, ...]:
                t = tasks_by_id[tk["task_id"]]
                # Retries (cycle 2+) first so fixes land, then priority, then oldest task.
                return (-int(tk["cycle_number"] or 1), int(t["priority"]), str(t["created_at"]), str(tk["id"]))

            ready.sort(key=_order)
            skipped = []
            if ready:
                if claim:
                    ticket, skipped = _try_claim(ready)
                else:
                    ticket = self._format_ticket(ready[0])
                if ticket is not None:
                    task_row = self._conn.execute(
                        "SELECT * FROM tasks WHERE id = ?", (ticket["task_id"],)
                    ).fetchone()
                    return {
                        "status": "TICKET_READY",
                        **base,
                        "claimed": bool(claim),
                        "recommended_ticket": ticket,
                        "task": self._queue_task_brief(task_row),
                        "all_matching_tickets": [tk["id"] for tk in ready],
                        "recent_messages": self._queue_recent_messages(project_id),
                    }
            if not ready and (held_back or (wait_lane != WILDCARD_LANE and wait_lane in paused_lanes and remaining)):
                if wait_lane in paused_lanes:
                    pause_rows = [paused_lanes[wait_lane]]
                else:
                    held_lanes = sorted({self._task_lane(tasks_by_id[tk["task_id"]]) for tk in held_back})
                    pause_rows = [paused_lanes[ln] for ln in held_lanes]
                return _paused(pause_rows, remaining, [tk["id"] for tk in held_back])
            return _pending(remaining, skipped)

    def queue_wait(
        self,
        *,
        project_id: str,
        lane: str,
        timeout_seconds: float = 0.0,
        claim: bool = False,
        agent_id: str | None = None,
        model: str | None = None,
        specialist_tag: str | None = None,
        waiver_token: str | None = None,
        since_event_id: int | None = None,
        caller_pid: int | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Long-poll form of `queue_next`: return the instant the lane has something to do.

        Sleeps on the engine's commit signal, so a submit-build, a Stage 1 PASS or a
        landing (which unlocks STAGED tasks in the same transaction) wakes the waiter
        at once. Writes made by another process on the same database are noticed
        within one short tick. Returns the pending answer (WAIT_AGAIN / LANE_PAUSED)
        once `timeout_seconds` (capped at MAX_QUEUE_WAIT_SECONDS) has passed.

        `cancel_check` (set by the daemon, never by a client) says the caller has gone
        away: the wait ends there, so no ticket is claimed for a worker that cannot
        hear the answer.
        """
        try:
            budget = float(timeout_seconds or 0.0)
        except (TypeError, ValueError) as exc:
            raise ValidationError("timeout_seconds must be a number.") from exc
        budget = max(0.0, min(budget, MAX_QUEUE_WAIT_SECONDS))
        deadline = time.monotonic() + budget
        with self._commit_cond:
            self._queue_waiter_ids += 1
            waiter_id = self._queue_waiter_ids
            self._queue_waiters[waiter_id] = {
                "project_id": project_id,
                "lane": str(lane).strip().lower(),
                "agent_id": agent_id,
                "claim": bool(claim),
                "since": self._now_iso(),
            }
        try:
            return self._queue_wait_loop(
                deadline=deadline,
                project_id=project_id,
                lane=lane,
                claim=claim,
                agent_id=agent_id,
                model=model,
                specialist_tag=specialist_tag,
                waiver_token=waiver_token,
                since_event_id=since_event_id,
                caller_pid=caller_pid,
                cancel_check=cancel_check,
            )
        finally:
            with self._commit_cond:
                self._queue_waiters.pop(waiter_id, None)

    def queue_waiters(self) -> list[dict[str, Any]]:
        """Who is blocked in `queue_wait` on this engine right now (lane listeners)."""
        with self._commit_cond:
            return [dict(w) for w in self._queue_waiters.values()]

    def _queue_wait_loop(
        self,
        *,
        deadline: float,
        project_id: str,
        lane: str,
        claim: bool,
        agent_id: str | None,
        model: str | None,
        specialist_tag: str | None,
        waiver_token: str | None,
        since_event_id: int | None,
        caller_pid: int | None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        last_token: tuple[int, int] | None = None
        last_eval = 0.0
        result: dict[str, Any] | None = None
        while True:
            with self._commit_cond:
                seq = self._commit_seq
                if self._closed and result is not None:
                    return result
            with self._lock:
                # data_version moves when another process commits to this database.
                dv = int(self._conn.execute("PRAGMA data_version").fetchone()[0])
            token = (seq, dv)
            mono = time.monotonic()
            if result is not None and cancel_check is not None and cancel_check():
                return result  # the caller hung up: stop here, claim nothing on its behalf
            if result is None or token != last_token or mono - last_eval >= 2.0:
                result = self.queue_next(
                    project_id=project_id,
                    lane=lane,
                    claim=claim,
                    agent_id=agent_id,
                    model=model,
                    specialist_tag=specialist_tag,
                    waiver_token=waiver_token,
                    since_event_id=since_event_id,
                    caller_pid=caller_pid,
                )
                last_token = token
                last_eval = mono
                if result["status"] in QUEUE_READY_STATUSES:
                    return result
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._closed:
                return result
            with self._commit_cond:
                if self._commit_seq == seq and not self._closed:
                    self._commit_cond.wait(min(_QUEUE_WAIT_TICK_SECONDS, remaining))

    # ------------------------------------------------------------------
    # Board Feed Messages, Drift Alerts, Staged Root Scripts, Audit Events
    # ------------------------------------------------------------------

    def post_message(
        self,
        *,
        project_id: str,
        author_role: str,
        author_id: str,
        body: str,
        task_id: str | None = None,
        model: str | None = None,
        channel: str = "board",
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        role = author_role.strip().lower()
        if role not in {"owner", "head", "builder", "verifier", "system"}:
            raise ValidationError("author_role must be one of: owner, head, builder, verifier, system.")
        if role == "owner" and not owner_tty:
            raise OwnerTTYRequiredError("Posting with author_role='owner' requires interactive Owner TTY.")
        if channel not in {"board", "alert", "handoff", "owner", "proposal"}:
            raise ValidationError("channel must be one of: board, alert, handoff, owner, proposal.")
        if not body.strip():
            raise ValidationError("Message body cannot be empty.")

        with self._tx():
            self._get_project_row(project_id)
            if role == "head":
                self._require_active_head_in_tx(project_id, author_id)
            else:
                self._auto_renew_head_in_tx(project_id, author_id)
            if task_id:
                t_row = self._conn.execute(
                    "SELECT project_id FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if t_row is None or t_row["project_id"] != project_id:
                    raise NotFoundError(f"Task {task_id!r} not found in project {project_id!r}.")
            now_iso = self._now_iso()
            cur = self._conn.execute(
                """
                INSERT INTO messages (project_id, task_id, author_role, author_id, model, channel, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    task_id,
                    role,
                    author_id.strip(),
                    model.strip() if model else None,
                    channel,
                    body.strip(),
                    now_iso,
                ),
            )
            row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def list_messages(
        self,
        *,
        project_id: str,
        task_id: str | None = None,
        limit: int = 30,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._tx():
            self._get_project_row(project_id)
            self._auto_renew_head_in_tx(project_id, agent_id)
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE project_id = ? AND task_id = ? ORDER BY id DESC LIMIT ?",
                    (project_id, task_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE project_id = ? ORDER BY id DESC LIMIT ?",
                    (project_id, int(limit)),
                ).fetchall()
            out = [dict(r) for r in rows]
            out.reverse()
            return out

    def list_alerts(self, *, project_id: str | None = None, status: str | None = "OPEN") -> list[dict[str, Any]]:
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if status:
                clauses.append("status = ?")
                params.append(status.strip().upper())
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT * FROM drift_alerts {where} ORDER BY created_at DESC", params
            ).fetchall()
            return [{**dict(r), "details": json.loads(r["details_json"])} for r in rows]

    def resolve_alert(
        self,
        *,
        alert_id: str,
        agent_id: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT * FROM drift_alerts WHERE id = ?", (alert_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Alert {alert_id!r} not found.")
            if not owner_tty:
                self._require_active_head_in_tx(row["project_id"], agent_id)
            actor_id = "owner" if owner_tty else str(agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE drift_alerts SET status = 'RESOLVED', resolved_at = ?, resolved_by = ? WHERE id = ?",
                (now_iso, actor_id, alert_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type="owner" if owner_tty else "head",
                actor_id=actor_id,
                event_type="DRIFT_ALERT_RESOLVED",
                entity_type="drift_alert",
                entity_id=alert_id,
                payload={},
                created_at=now_iso,
            )
            updated = self._conn.execute("SELECT * FROM drift_alerts WHERE id = ?", (alert_id,)).fetchone()
            return {**dict(updated), "details": json.loads(updated["details_json"])}

    def stage_root_script(
        self,
        *,
        project_id: str,
        script_path: str,
        summary: str,
        agent_id: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a SHA-256-pinned reversible root script for Owner review (Rule 7)."""
        p = Path(script_path).expanduser().resolve()
        if not p.is_file():
            raise ValidationError(f"Staged root script does not exist: {p}")
        content_bytes = p.read_bytes()
        content_text = content_bytes.decode("utf-8", errors="replace")
        supports_dry_run = "--dry-run" in content_text
        supports_apply = "--apply" in content_text
        supports_undo = "--undo" in content_text
        if not (supports_dry_run and supports_apply and supports_undo):
            raise ValidationError(
                "Rule 7 violation: staged root scripts MUST implement --dry-run, --apply, and --undo."
            )
        digest = hashlib.sha256(content_bytes).hexdigest()

        with self._tx():
            self._get_project_row(project_id)
            self._auto_renew_head_in_tx(project_id, agent_id)
            now_iso = self._now_iso()
            root_id = next_id(self._conn, "ROOT")
            self._conn.execute(
                """
                INSERT INTO staged_root_scripts (
                    id, project_id, task_id, script_path, sha256,
                    supports_dry_run, supports_apply, supports_undo,
                    summary, status, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, 1, 1, 1, ?, 'STAGED', ?, ?)
                """,
                (root_id, project_id, task_id, str(p), digest, summary.strip(), agent_id.strip(), now_iso),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type="head",
                actor_id=agent_id.strip(),
                event_type="ROOT_SCRIPT_STAGED",
                entity_type="staged_root_script",
                entity_id=root_id,
                payload={"script_path": str(p), "sha256": digest, "summary": summary.strip()},
                created_at=now_iso,
            )
            row = self._conn.execute("SELECT * FROM staged_root_scripts WHERE id = ?", (root_id,)).fetchone()
            return dict(row)

    def decide_root_script(
        self,
        *,
        script_id: str,
        decision: str,
        note: str = "",
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        self._require_owner_tty(owner_tty, f"decide staged root script {script_id}")
        cleaned = decision.strip().upper()
        if cleaned not in {"APPROVED", "APPLIED", "UNDONE", "REJECTED"}:
            raise ValidationError("decision must be APPROVED, APPLIED, UNDONE, or REJECTED.")
        with self._tx():
            row = self._conn.execute(
                "SELECT * FROM staged_root_scripts WHERE id = ?", (script_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Staged root script {script_id!r} not found.")
            # Verify SHA-256 has not been tampered with since staging!
            p = Path(row["script_path"])
            if cleaned in {"APPROVED", "APPLIED"}:
                if not p.is_file():
                    raise ValidationError(f"Staged root script vanished: {p}")
                current_sha = hashlib.sha256(p.read_bytes()).hexdigest()
                if current_sha != row["sha256"]:
                    raise LockViolationError(
                        f"Rule 7 SHA-256 mismatch on {p}: expected {row['sha256']}, got {current_sha}!"
                    )
            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE staged_root_scripts
                SET status = ?, owner_decision_at = ?, owner_note = ?
                WHERE id = ?
                """,
                (cleaned, now_iso, note.strip() or None, script_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type="owner",
                actor_id="owner",
                event_type=f"ROOT_SCRIPT_{cleaned}",
                entity_type="staged_root_script",
                entity_id=script_id,
                payload={"sha256": row["sha256"], "note": note.strip()},
                created_at=now_iso,
            )
            updated = self._conn.execute(
                "SELECT * FROM staged_root_scripts WHERE id = ?", (script_id,)
            ).fetchone()
            return dict(updated)

    def list_root_scripts(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if project_id:
                rows = self._conn.execute(
                    "SELECT * FROM staged_root_scripts WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM staged_root_scripts ORDER BY created_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Agent Recommendations / Proposals Inbox
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_priority_value(priority: int | str) -> int:
        if isinstance(priority, int):
            if priority in (1, 2, 3):
                return priority
            raise ValidationError("priority must be 1/P1, 2/P2, or 3/P3.")
        raw = str(priority).strip().upper()
        if raw in {"1", "P1"}:
            return 1
        if raw in {"2", "P2"}:
            return 2
        if raw in {"3", "P3"}:
            return 3
        raise ValidationError("priority must be P1/1, P2/2, or P3/3.")

    def propose(
        self,
        *,
        project_id: str,
        author_agent: str,
        author_model: str,
        title: str,
        rationale: str,
        area: str = "",
        impact: str = "med",
        related_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit an out-of-scope recommendation/idea from any agent for Head vetting & Owner decision."""
        agent_clean = author_agent.strip()
        model_clean = author_model.strip()
        title_clean = title.strip()
        rationale_clean = rationale.strip()
        area_clean = area.strip()
        impact_clean = impact.strip().lower()

        if not agent_clean:
            raise ValidationError("author_agent cannot be empty.")
        if not model_clean:
            raise ValidationError("author_model cannot be empty.")
        if not title_clean:
            raise ValidationError("Proposal title cannot be empty.")
        if not rationale_clean:
            raise ValidationError("Proposal rationale cannot be empty.")
        if impact_clean not in {"low", "med", "high"}:
            raise ValidationError("Proposal impact must be one of: low, med, high.")

        with self._tx():
            self._get_project_row(project_id)
            self._auto_renew_head_in_tx(project_id, agent_clean)
            if related_task_id:
                t_row = self._conn.execute(
                    "SELECT project_id FROM tasks WHERE id = ?", (related_task_id,)
                ).fetchone()
                if t_row is None or t_row["project_id"] != project_id:
                    raise NotFoundError(f"Related task {related_task_id!r} not found in project {project_id!r}.")

            # Infer author_role cleanly for the feed post
            head_row = self._conn.execute(
                "SELECT agent_id FROM leases WHERE project_id = ? AND status = 'ACTIVE'",
                (project_id,),
            ).fetchone()
            if head_row is not None and head_row["agent_id"] == agent_clean:
                post_role = "head"
            else:
                ver_row = self._conn.execute(
                    """
                    SELECT 1 FROM tickets
                    WHERE project_id = ? AND assigned_agent_id = ? AND role = 'verifier'
                      AND status IN ('ISSUED', 'ACTIVE', 'SUBMITTED')
                    LIMIT 1
                    """,
                    (project_id, agent_clean),
                ).fetchone()
                post_role = "verifier" if ver_row is not None else "builder"

            now_iso = self._now_iso()
            prop_id = next_id(self._conn, "PRP")
            self._conn.execute(
                """
                INSERT INTO proposals (
                    id, project_id, author_agent, author_model, related_task_id,
                    title, rationale, area, impact, status,
                    head_recommendation, head_reviewed_by, head_note, owner_note,
                    promoted_task_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', NULL, NULL, NULL, NULL, NULL, ?, ?)
                """,
                (
                    prop_id,
                    project_id,
                    agent_clean,
                    model_clean,
                    related_task_id,
                    title_clean,
                    rationale_clean,
                    area_clean,
                    impact_clean,
                    now_iso,
                    now_iso,
                ),
            )
            append_event(
                self._conn,
                project_id=project_id,
                actor_type=post_role,
                actor_id=agent_clean,
                event_type="PROPOSAL_CREATED",
                entity_type="proposal",
                entity_id=prop_id,
                payload={
                    "title": title_clean,
                    "area": area_clean,
                    "impact": impact_clean,
                    "related_task_id": related_task_id,
                    "author_model": model_clean,
                },
                created_at=now_iso,
            )

            area_bit = f"/{area_clean}" if area_clean else ""
            short_rat = rationale_clean if len(rationale_clean) <= 120 else rationale_clean[:119].rstrip() + "…"
            post_body = f"[proposal {prop_id}] ({impact_clean}{area_bit}) {title_clean} — {short_rat}"
            self._conn.execute(
                """
                INSERT INTO messages (project_id, task_id, author_role, author_id, model, channel, body, created_at)
                VALUES (?, ?, ?, ?, ?, 'proposal', ?, ?)
                """,
                (
                    project_id,
                    related_task_id,
                    post_role,
                    agent_clean,
                    model_clean,
                    post_body,
                    now_iso,
                ),
            )
            row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (prop_id,)).fetchone()
            return dict(row)

    def review_proposal(
        self,
        *,
        proposal_id: str,
        head_agent_id: str,
        head_note: str,
        recommendation: str = "bring_to_owner",
    ) -> dict[str, Any]:
        """Head-only: vet an agent proposal and record recommendation + note for Owner review."""
        note_clean = head_note.strip()
        rec_clean = recommendation.strip().lower()
        if not note_clean:
            raise ValidationError("head_note cannot be empty.")
        if rec_clean not in {"bring_to_owner", "defer", "dismiss"}:
            raise ValidationError("recommendation must be one of: bring_to_owner, defer, dismiss.")

        with self._tx():
            row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Proposal {proposal_id!r} not found.")
            if row["status"] in {"OWNER_APPROVED", "DEFERRED", "DISMISSED"}:
                raise StateTransitionError(
                    f"Cannot review proposal {proposal_id!r} in decided state {row['status']!r}."
                )
            lease = self._require_active_head_in_tx(row["project_id"], head_agent_id)
            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE proposals
                SET status = 'HEAD_REVIEWED',
                    head_recommendation = ?,
                    head_reviewed_by = ?,
                    head_note = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (rec_clean, head_agent_id.strip(), note_clean, now_iso, proposal_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type="head",
                actor_id=head_agent_id.strip(),
                event_type="PROPOSAL_REVIEWED",
                entity_type="proposal",
                entity_id=proposal_id,
                payload={"recommendation": rec_clean, "head_note": note_clean},
                created_at=now_iso,
            )
            self._conn.execute(
                """
                INSERT INTO messages (project_id, task_id, author_role, author_id, model, channel, body, created_at)
                VALUES (?, ?, 'head', ?, ?, 'proposal', ?, ?)
                """,
                (
                    row["project_id"],
                    row["related_task_id"],
                    head_agent_id.strip(),
                    lease["model"],
                    f"[proposal {proposal_id}] Head vetted ({rec_clean}): {note_clean}",
                    now_iso,
                ),
            )
            updated = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return dict(updated)

    def decide_proposal(
        self,
        *,
        proposal_id: str,
        decision: str,
        owner_note: str = "",
        priority: int | str = "P2",
        model_tier: str = "mid",
        specialist: str | None = None,
        owner_tty: bool = False,
    ) -> dict[str, Any]:
        """Owner-only (real interactive TTY): approve (auto-creating QUEUED task), defer, or dismiss a proposal."""
        self._require_owner_tty(owner_tty, f"decide proposal {proposal_id}")
        dec = decision.strip().lower()
        if dec not in {"approve", "defer", "dismiss"}:
            raise ValidationError("decision must be one of: approve, defer, dismiss.")
        prio_int = self._parse_priority_value(priority)
        eff_tier = validate_tier(model_tier) if dec == "approve" else "mid"
        norm_spec = normalize_specialist_tag(specialist) if dec == "approve" else None
        note_clean = owner_note.strip()

        with self._tx():
            row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Proposal {proposal_id!r} not found.")
            if row["status"] == "OWNER_APPROVED":
                raise StateTransitionError(
                    f"Proposal {proposal_id!r} was already approved and promoted to {row['promoted_task_id']}."
                )
            if row["status"] == "DISMISSED":
                raise StateTransitionError(f"Proposal {proposal_id!r} was already dismissed.")

            now_iso = self._now_iso()
            promoted_task: dict[str, Any] | None = None
            promoted_task_id: str | None = None

            if dec == "approve":
                new_status = "OWNER_APPROVED"
                task_id = next_id(self._conn, "T")
                promoted_task_id = task_id
                desc_parts = [row["rationale"]]
                if row["area"]:
                    desc_parts.append(f"Area: {row['area']} (impact: {row['impact']})")
                if row["related_task_id"]:
                    desc_parts.append(f"Related task: {row['related_task_id']}")
                if row["head_note"]:
                    desc_parts.append(f"Head review ({row['head_recommendation'] or 'reviewed'}): {row['head_note']}")
                if note_clean:
                    desc_parts.append(f"Owner note: {note_clean}")
                task_desc = "\n".join(desc_parts)
                evidence = (
                    f"Promoted from proposal {proposal_id} by {row['author_agent']} "
                    f"({row['author_model']}): {row['rationale']}"
                )
                self._conn.execute(
                    """
                    INSERT INTO tasks (
                        id, project_id, title, description, state, priority,
                        required_tier, min_tier_override, specialist_tag,
                        cycle_number, strike_count, locked_out_agents_json, locked_out_tiers_json,
                        requires_owner_escalation, reality_evidence, target_paths_json,
                        created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'QUEUED', ?, ?, NULL, ?, 1, 0, '[]', '[]', 0, ?, '[]', 'owner', ?, ?)
                    """,
                    (
                        task_id,
                        row["project_id"],
                        row["title"],
                        task_desc,
                        prio_int,
                        eff_tier,
                        norm_spec,
                        evidence,
                        now_iso,
                        now_iso,
                    ),
                )
                append_event(
                    self._conn,
                    project_id=row["project_id"],
                    actor_type="owner",
                    actor_id="owner",
                    event_type="TASK_CREATED",
                    entity_type="task",
                    entity_id=task_id,
                    payload={
                        "title": row["title"],
                        "required_tier": eff_tier,
                        "specialist_tag": norm_spec,
                        "promoted_from_proposal_id": proposal_id,
                    },
                    created_at=now_iso,
                )
                task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                promoted_task = self._format_task(task_row)
                event_type = "PROPOSAL_APPROVED"
                msg_body = (
                    f"[proposal {proposal_id}] Owner APPROVED -> queued as {task_id} "
                    f"(P{prio_int} {eff_tier}): {row['title']}"
                )
            elif dec == "defer":
                new_status = "DEFERRED"
                event_type = "PROPOSAL_DEFERRED"
                suffix = f": {note_clean}" if note_clean else ""
                msg_body = f"[proposal {proposal_id}] Owner DEFERRED '{row['title']}'{suffix}"
            else:
                new_status = "DISMISSED"
                event_type = "PROPOSAL_DISMISSED"
                suffix = f": {note_clean}" if note_clean else ""
                msg_body = f"[proposal {proposal_id}] Owner DISMISSED '{row['title']}'{suffix}"

            self._conn.execute(
                """
                UPDATE proposals
                SET status = ?,
                    owner_note = ?,
                    promoted_task_id = COALESCE(?, promoted_task_id),
                    updated_at = ?
                WHERE id = ?
                """,
                (new_status, note_clean or None, promoted_task_id, now_iso, proposal_id),
            )
            append_event(
                self._conn,
                project_id=row["project_id"],
                actor_type="owner",
                actor_id="owner",
                event_type=event_type,
                entity_type="proposal",
                entity_id=proposal_id,
                payload={
                    "decision": dec,
                    "owner_note": note_clean,
                    "promoted_task_id": promoted_task_id,
                },
                created_at=now_iso,
            )
            self._conn.execute(
                """
                INSERT INTO messages (project_id, task_id, author_role, author_id, model, channel, body, created_at)
                VALUES (?, ?, 'owner', 'owner', NULL, 'proposal', ?, ?)
                """,
                (
                    row["project_id"],
                    promoted_task_id or row["related_task_id"],
                    msg_body,
                    now_iso,
                ),
            )
            updated = dict(
                self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            )
            if promoted_task is not None:
                updated["promoted_task"] = promoted_task
            return updated

    def list_proposals(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._tx():
            if project_id:
                self._get_project_row(project_id)
                self._auto_renew_head_in_tx(project_id, agent_id)
            clauses: list[str] = []
            params: list[Any] = []
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if status:
                st = status.strip().upper()
                if st == "OPEN":
                    clauses.append("status IN ('NEW', 'HEAD_REVIEWED')")
                else:
                    clauses.append("status = ?")
                    params.append(st)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"""
                SELECT * FROM proposals
                {where}
                ORDER BY
                    CASE status
                        WHEN 'HEAD_REVIEWED' THEN 0
                        WHEN 'NEW' THEN 1
                        WHEN 'DEFERRED' THEN 2
                        WHEN 'OWNER_APPROVED' THEN 3
                        ELSE 4
                    END,
                    CASE impact WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END,
                    created_at DESC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def list_events(self, *, project_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if project_id:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE project_id = ? OR project_id IS NULL ORDER BY id DESC LIMIT ?",
                    (project_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(limit),)
                ).fetchall()
            out = [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]
            out.reverse()
            return out

    # ------------------------------------------------------------------
    # Background Janitor Sweep (Lease Expiry & Stalled Worker Detection)
    # ------------------------------------------------------------------

    def sweep_maintenance(
        self, *, stale_ticket_seconds: int = DEFAULT_STALE_TICKET_SECONDS
    ) -> dict[str, Any]:
        """Expire missed-heartbeat Head leases, expire old tickets, and flag stalled workers."""
        with self._tx():
            expired_leases = self._expire_stale_leases_in_tx()
            now = self._now()
            now_iso = now.isoformat(timespec="seconds")

            expired_tickets: list[str] = []
            stalled_alerts: list[str] = []

            open_tickets = self._conn.execute(
                "SELECT * FROM tickets WHERE status IN ('ISSUED', 'ACTIVE')"
            ).fetchall()
            for tk in open_tickets:
                if tk["status"] == "ISSUED":
                    # Queue Deck: a pre-staged ticket whose moment has not come (task still
                    # STAGED / build not submitted) is dormant: its clock has not started.
                    state_row = self._conn.execute(
                        "SELECT state FROM tasks WHERE id = ?", (tk["task_id"],)
                    ).fetchone()
                    if self._ticket_is_dormant(tk, state_row["state"] if state_row else None):
                        continue
                if parse_iso(tk["expires_at"]) <= now:
                    self._conn.execute(
                        "UPDATE tickets SET status = 'EXPIRED', updated_at = ? WHERE id = ?",
                        (now_iso, tk["id"]),
                    )
                    if tk["role"] == "builder" and tk["status"] == "ACTIVE":
                        self._conn.execute(
                            "UPDATE tasks SET state = 'QUEUED', updated_at = ? WHERE id = ? AND state = 'BUILDING'",
                            (now_iso, tk["task_id"]),
                        )
                    expired_tickets.append(tk["id"])
                    append_event(
                        self._conn,
                        project_id=tk["project_id"],
                        actor_type="system",
                        actor_id="system",
                        event_type="TICKET_EXPIRED",
                        entity_type="ticket",
                        entity_id=tk["id"],
                        payload={"task_id": tk["task_id"], "role": tk["role"]},
                        created_at=now_iso,
                    )
                    continue

                if tk["status"] == "ACTIVE":
                    idle = (now - parse_iso(tk["last_heartbeat_at"])).total_seconds()
                    if idle >= stale_ticket_seconds:
                        # Avoid duplicate OPEN stalled alerts for the same ticket
                        existing = self._conn.execute(
                            """
                            SELECT 1 FROM drift_alerts
                            WHERE project_id = ? AND alert_type = 'STALLED_WORKER'
                              AND status = 'OPEN' AND details_json LIKE ?
                            """,
                            (tk["project_id"], f'%"{tk["id"]}"%'),
                        ).fetchone()
                        if existing is None:
                            alert_id = self._create_alert_in_tx(
                                project_id=tk["project_id"],
                                alert_type="STALLED_WORKER",
                                severity="warn",
                                summary=(
                                    f"Worker {tk['assigned_agent_id']} on {tk['task_id']} "
                                    f"(ticket {tk['id']}) has been idle for {int(idle // 60)}m."
                                ),
                                details={
                                    "ticket_id": tk["id"],
                                    "task_id": tk["task_id"],
                                    "agent_id": tk["assigned_agent_id"],
                                    "idle_seconds": int(idle),
                                },
                                created_at=now_iso,
                            )
                            stalled_alerts.append(alert_id)

            # Queue Deck safety net: a STAGED task whose dependencies are all LANDED should not
            # exist (landing unlocks it in the same transaction). If one does, e.g. because an
            # older nyx-board landed its dependency on this database, release it here.
            unstaged: list[str] = []
            for proj_row in self._conn.execute(
                "SELECT DISTINCT project_id FROM tasks WHERE state = 'STAGED'"
            ).fetchall():
                unstaged.extend(
                    u["id"]
                    for u in self._unstage_ready_tasks_in_tx(
                        project_id=proj_row["project_id"],
                        unlocked_by=None,
                        actor_type="system",
                        actor_id="janitor",
                        now=now,
                    )
                )

            return {
                "expired_leases": [l["id"] for l in expired_leases],
                "expired_tickets": expired_tickets,
                "stalled_alerts": stalled_alerts,
                "unstaged_tasks": unstaged,
            }

    # ------------------------------------------------------------------
    # Phase 2a Support: Reconciler Alert Sync & Worktree Ticket Lookup
    # ------------------------------------------------------------------

    def find_active_ticket_for_worktree(
        self,
        *,
        project_id: str,
        worktree_path: str,
        role: str = "builder",
    ) -> dict[str, Any] | None:
        """Locate an ACTIVE scoped ticket matching a worktree checkout path."""
        target = str(Path(worktree_path).expanduser().resolve())
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tickets WHERE project_id = ? AND role = ? AND status = 'ACTIVE'",
                (project_id, role),
            ).fetchall()
            for r in rows:
                try:
                    wt = str(Path(r["worktree_path"]).expanduser().resolve())
                except OSError:
                    wt = r["worktree_path"]
                if wt == target:
                    return self._format_ticket(r)
            return None

    def record_reconcile_state(
        self,
        *,
        project_id: str,
        sync_status: dict[str, Any],
        findings: list[dict[str, Any]],
        managed_alert_types: list[str],
    ) -> dict[str, Any]:
        """Atomically persist 3-way sync status, upsert current findings, and auto-resolve cleared alerts."""
        with self._tx():
            self._get_project_row(project_id)
            now_iso = self._now_iso()
            self._conn.execute(
                """
                UPDATE projects
                SET last_reconciled_at = ?, last_sync_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, json.dumps(sync_status, sort_keys=True), now_iso, project_id),
            )

            active_fingerprints: set[str] = set()
            opened_ids: list[str] = []
            updated_ids: list[str] = []

            for f in findings:
                fp = str(f["fingerprint"])
                active_fingerprints.add(fp)
                existing = self._conn.execute(
                    """
                    SELECT id, summary, severity, details_json FROM drift_alerts
                    WHERE project_id = ? AND fingerprint = ? AND status = 'OPEN'
                    LIMIT 1
                    """,
                    (project_id, fp),
                ).fetchone()
                details_str = json.dumps(f.get("details") or {}, sort_keys=True)
                if existing is not None:
                    if (
                        existing["summary"] != f["summary"]
                        or existing["severity"] != f["severity"]
                        or existing["details_json"] != details_str
                    ):
                        self._conn.execute(
                            """
                            UPDATE drift_alerts
                            SET severity = ?, summary = ?, details_json = ?
                            WHERE id = ?
                            """,
                            (f["severity"], f["summary"], details_str, existing["id"]),
                        )
                        updated_ids.append(existing["id"])
                else:
                    alr_id = self._create_alert_in_tx(
                        project_id=project_id,
                        alert_type=f["alert_type"],
                        severity=f["severity"],
                        summary=f["summary"],
                        details=f.get("details") or {},
                        fingerprint=fp,
                        created_at=now_iso,
                    )
                    opened_ids.append(alr_id)

            # Auto-resolve previously open reconciler alerts whose condition is now clean
            resolved_ids: list[str] = []
            if managed_alert_types:
                placeholders = ",".join("?" for _ in managed_alert_types)
                open_rows = self._conn.execute(
                    f"""
                    SELECT id, alert_type, fingerprint FROM drift_alerts
                    WHERE project_id = ? AND status = 'OPEN'
                      AND fingerprint IS NOT NULL
                      AND alert_type IN ({placeholders})
                    """,
                    [project_id, *managed_alert_types],
                ).fetchall()
                for row in open_rows:
                    if row["fingerprint"] not in active_fingerprints:
                        self._conn.execute(
                            """
                            UPDATE drift_alerts
                            SET status = 'RESOLVED', resolved_at = ?, resolved_by = 'reconciler'
                            WHERE id = ?
                            """,
                            (now_iso, row["id"]),
                        )
                        append_event(
                            self._conn,
                            project_id=project_id,
                            actor_type="system",
                            actor_id="reconciler",
                            event_type="DRIFT_ALERT_AUTO_RESOLVED",
                            entity_type="drift_alert",
                            entity_id=row["id"],
                            payload={"alert_type": row["alert_type"], "fingerprint": row["fingerprint"]},
                            created_at=now_iso,
                        )
                        resolved_ids.append(row["id"])

            append_event(
                self._conn,
                project_id=project_id,
                actor_type="system",
                actor_id="reconciler",
                event_type="PROJECT_RECONCILED",
                entity_type="project",
                entity_id=project_id,
                payload={
                    "in_sync": bool(sync_status.get("in_sync")),
                    "opened_alerts": opened_ids,
                    "updated_alerts": updated_ids,
                    "auto_resolved_alerts": resolved_ids,
                },
                created_at=now_iso,
            )
            return {
                "reconciled_at": now_iso,
                "opened_alerts": opened_ids,
                "updated_alerts": updated_ids,
                "auto_resolved_alerts": resolved_ids,
            }
