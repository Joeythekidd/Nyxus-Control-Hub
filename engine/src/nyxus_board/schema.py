"""SQLite database initialization, schema DDL, and low-level helpers."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .constitution import CURATED_HOUSE_RULES, DEFAULT_MODEL_MAPPINGS
from .timeutil import utc_now_iso

SCHEMA_VERSION = 6

# The tasks table, with the table name left open so the schema v6 migration can
# build the replacement under a temporary name (SQLite cannot alter a CHECK).
_TASKS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {name} (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'STAGED',
            'QUEUED',
            'BUILDING',
            'STAGE_1_VERIFY',
            'STAGE_2_HEAD',
            'LANDED',
            'HELD',
            'SUPERSEDED'
        )
    ),
    priority INTEGER NOT NULL DEFAULT 2 CHECK (priority IN (1, 2, 3)),
    required_tier TEXT NOT NULL DEFAULT 'mid' CHECK (required_tier IN ('fast', 'mid', 'flagship')),
    min_tier_override TEXT CHECK (min_tier_override IS NULL OR min_tier_override IN ('fast', 'mid', 'flagship')),
    specialist_tag TEXT,
    cycle_number INTEGER NOT NULL DEFAULT 1,
    strike_count INTEGER NOT NULL DEFAULT 0,
    locked_out_agents_json TEXT NOT NULL DEFAULT '[]',
    locked_out_tiers_json TEXT NOT NULL DEFAULT '[]',
    requires_owner_escalation INTEGER NOT NULL DEFAULT 0 CHECK (requires_owner_escalation IN (0, 1)),
    hold_reason TEXT,
    reality_evidence TEXT NOT NULL,
    close_evidence TEXT,
    target_paths_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    landed_commit_sha TEXT,
    landed_at TEXT,
    sync_live_sha TEXT,
    sync_local_sha TEXT,
    sync_github_sha TEXT,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    lane TEXT
);
"""

SCHEMA_DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS id_counters (
    prefix TEXT PRIMARY KEY,
    next_value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    project_id TEXT,
    actor_type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    payload_json TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_events_no_update
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events table is append-only; UPDATE is forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_events_no_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events table is append-only; DELETE is forbidden');
END;

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    live_repo_path TEXT,
    live_subdir TEXT,
    target_machine TEXT,
    live_branch TEXT NOT NULL DEFAULT 'main',
    ship_branch TEXT NOT NULL DEFAULT 'main',
    remote_name TEXT NOT NULL DEFAULT 'origin',
    remote_branch TEXT NOT NULL DEFAULT 'main',
    public_compare_mode TEXT NOT NULL DEFAULT 'sha' CHECK (public_compare_mode IN ('sha', 'tree')),
    public_exclude_globs_json TEXT NOT NULL DEFAULT '[]',
    require_ticket_for_commits INTEGER NOT NULL DEFAULT 0 CHECK (require_ticket_for_commits IN (0, 1)),
    live_restart_cmd TEXT,
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    health_commands_json TEXT NOT NULL DEFAULT '[]',
    state_dir TEXT,
    default_head_ttl_seconds INTEGER NOT NULL DEFAULT 1200,
    last_reconciled_at TEXT,
    last_sync_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_number INTEGER NOT NULL,
    scope TEXT NOT NULL DEFAULT 'global',
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    enforcement TEXT NOT NULL CHECK (enforcement IN ('hard', 'policy')),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    immutable_core INTEGER NOT NULL DEFAULT 1 CHECK (immutable_core IN (0, 1)),
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(scope, rule_number)
);

CREATE TABLE IF NOT EXISTS model_tiers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL UNIQUE,
    tier TEXT NOT NULL CHECK (tier IN ('fast', 'mid', 'flagship')),
    priority INTEGER NOT NULL DEFAULT 200,
    notes TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS locks (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
    zone TEXT NOT NULL,
    pattern TEXT NOT NULL,
    requires_flagship INTEGER NOT NULL DEFAULT 0 CHECK (requires_flagship IN (0, 1)),
    specialist_tag TEXT,
    description TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS unlock_tokens (
    token TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id TEXT,
    action_type TEXT NOT NULL CHECK (
        action_type IN (
            'unlock_path',
            'approve_delete',
            'waive_stage1_3party',
            'reassign_specialist',
            'approve_system'
        )
    ),
    target_patterns_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL,
    issued_by TEXT NOT NULL,
    single_use INTEGER NOT NULL DEFAULT 0 CHECK (single_use IN (0, 1)),
    used_count INTEGER NOT NULL DEFAULT 0,
    consumed_by_ticket_id TEXT,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    model TEXT NOT NULL,
    model_tier TEXT NOT NULL CHECK (model_tier IN ('fast', 'mid', 'flagship')),
    ttl_seconds INTEGER NOT NULL,
    claimed_at TEXT NOT NULL,
    last_heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'RELEASED', 'EXPIRED', 'PREEMPTED')),
    released_at TEXT,
    release_reason TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_leases_one_active_head
ON leases(project_id)
WHERE status = 'ACTIVE';

__TASKS_TABLE__

CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('builder', 'verifier')),
    cycle_number INTEGER NOT NULL,
    issued_by_head_session TEXT NOT NULL,
    allowed_model TEXT,
    required_tier TEXT NOT NULL CHECK (required_tier IN ('fast', 'mid', 'flagship')),
    assigned_agent_id TEXT,
    assigned_model TEXT,
    assigned_tier TEXT CHECK (assigned_tier IS NULL OR assigned_tier IN ('fast', 'mid', 'flagship')),
    specialist_tag TEXT,
    worktree_path TEXT NOT NULL,
    branch_name TEXT,
    allowed_read_globs_json TEXT NOT NULL DEFAULT '["**"]',
    allowed_write_globs_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (
        status IN ('ISSUED', 'ACTIVE', 'SUBMITTED', 'COMPLETED', 'FAILED', 'REVOKED', 'EXPIRED')
    ),
    commit_sha TEXT,
    diff_summary TEXT,
    touched_paths_json TEXT NOT NULL DEFAULT '[]',
    deleted_paths_json TEXT NOT NULL DEFAULT '[]',
    used_unlock_tokens_json TEXT NOT NULL DEFAULT '[]',
    waiver_token TEXT,
    last_heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_one_open_per_role
ON tickets(task_id, role)
WHERE status IN ('ISSUED', 'ACTIVE');

CREATE TABLE IF NOT EXISTS verifications (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    ticket_id TEXT REFERENCES tickets(id) ON DELETE SET NULL,
    stage INTEGER NOT NULL CHECK (stage IN (1, 2)),
    cycle_number INTEGER NOT NULL,
    verifier_agent_id TEXT NOT NULL,
    verifier_model TEXT NOT NULL,
    verifier_tier TEXT NOT NULL CHECK (verifier_tier IN ('fast', 'mid', 'flagship')),
    verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'FAIL')),
    summary TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    diff_commit_sha TEXT NOT NULL,
    waiver_token TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    author_role TEXT NOT NULL CHECK (author_role IN ('owner', 'head', 'builder', 'verifier', 'system')),
    author_id TEXT NOT NULL,
    model TEXT,
    channel TEXT NOT NULL DEFAULT 'board' CHECK (channel IN ('board', 'alert', 'handoff', 'owner', 'proposal')),
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    author_agent TEXT NOT NULL,
    author_model TEXT NOT NULL,
    related_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL,
    area TEXT NOT NULL DEFAULT '',
    impact TEXT NOT NULL DEFAULT 'med' CHECK (impact IN ('low', 'med', 'high')),
    status TEXT NOT NULL DEFAULT 'NEW' CHECK (
        status IN ('NEW', 'HEAD_REVIEWED', 'OWNER_APPROVED', 'DEFERRED', 'DISMISSED')
    ),
    head_recommendation TEXT CHECK (
        head_recommendation IS NULL OR head_recommendation IN ('bring_to_owner', 'defer', 'dismiss')
    ),
    head_reviewed_by TEXT,
    head_note TEXT,
    owner_note TEXT,
    promoted_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drift_alerts (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    alert_type TEXT NOT NULL,
    fingerprint TEXT,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warn', 'critical')),
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'ACKED', 'RESOLVED')),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT
);

CREATE TABLE IF NOT EXISTS staged_root_scripts (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    script_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    supports_dry_run INTEGER NOT NULL CHECK (supports_dry_run IN (0, 1)),
    supports_apply INTEGER NOT NULL CHECK (supports_apply IN (0, 1)),
    supports_undo INTEGER NOT NULL CHECK (supports_undo IN (0, 1)),
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('STAGED', 'APPROVED', 'APPLIED', 'UNDONE', 'REJECTED')),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    owner_decision_at TEXT,
    owner_note TEXT
);

-- One row per agent session that signed in through the session-start hook.
-- The write gate looks a session up by its harness session id (sent with
-- every hook call) or, failing that, by the agent program's process.
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    harness TEXT NOT NULL DEFAULT 'claude-code',
    harness_session_id TEXT,
    harness_pid INTEGER,
    harness_start TEXT,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    cwd TEXT NOT NULL,
    model TEXT,
    source TEXT,
    started_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    ended_at TEXT,
    allowed_count INTEGER NOT NULL DEFAULT 0,
    denied_count INTEGER NOT NULL DEFAULT 0,
    would_deny_count INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_harness_id
ON sessions(harness, harness_session_id)
WHERE harness_session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_sessions_pid ON sessions(harness_pid) WHERE ended_at IS NULL;

-- Queue Deck (schema v6): the Owner can pause a lane; a paused lane hands out nothing.
CREATE TABLE IF NOT EXISTS lane_pauses (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    lane TEXT NOT NULL,
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    reason TEXT,
    paused_at TEXT,
    paused_by TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, lane)
);

CREATE INDEX IF NOT EXISTS idx_events_project_id ON events(project_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_project_state ON tasks(project_id, state);
CREATE INDEX IF NOT EXISTS idx_tickets_project_status ON tickets(project_id, status);
CREATE INDEX IF NOT EXISTS idx_verifications_task_cycle ON verifications(task_id, cycle_number, stage);
CREATE INDEX IF NOT EXISTS idx_messages_project_id ON messages(project_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_proposals_project_status ON proposals(project_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_project_status ON drift_alerts(project_id, status);
""".replace("__TASKS_TABLE__", _TASKS_TABLE_DDL.format(name="tasks").strip())


def open_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_ddl: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_ddl}")


def _ensure_messages_proposal_channel(conn: sqlite3.Connection) -> None:
    """Idempotently migrate existing messages table CHECK constraint to allow channel='proposal'."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
    ).fetchone()
    if row is None or not row["sql"] or "'proposal'" in row["sql"]:
        return
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE messages RENAME TO _messages_old_v3")
        conn.execute(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                author_role TEXT NOT NULL CHECK (author_role IN ('owner', 'head', 'builder', 'verifier', 'system')),
                author_id TEXT NOT NULL,
                model TEXT,
                channel TEXT NOT NULL DEFAULT 'board' CHECK (channel IN ('board', 'alert', 'handoff', 'owner', 'proposal')),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO messages (id, project_id, task_id, author_role, author_id, model, channel, body, created_at)
            SELECT id, project_id, task_id, author_role, author_id, model, channel, body, created_at
            FROM _messages_old_v3
            """
        )
        conn.execute("DROP TABLE _messages_old_v3")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_project_id ON messages(project_id, id DESC)")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _ensure_tasks_staged_state(conn: sqlite3.Connection) -> None:
    """Schema v6: let tasks be STAGED and carry depends_on / lane.

    SQLite cannot change a CHECK constraint in place, so an older tasks table is
    rebuilt the documented way: create the new table under a temporary name, copy
    every row, drop the old table, rename the new one into place. Every existing
    row is kept as it was; it gains depends_on '[]' and no explicit lane (the lane
    is then derived from its specialist tag). All in one transaction: a failure
    leaves the old table untouched. Tables that reference tasks(id) keep working
    because the name they reference exists again once the rename is done.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
    ).fetchone()
    if row is None or not row["sql"] or "'STAGED'" in row["sql"]:
        return
    tmp_name = "_tasks_new_v6"
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(f"DROP TABLE IF EXISTS {tmp_name}")
        conn.execute(_TASKS_TABLE_DDL.format(name=tmp_name))
        old_cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()]
        new_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tmp_name})").fetchall()}
        shared = ", ".join(c for c in old_cols if c in new_cols)
        before = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        conn.execute(f"INSERT INTO {tmp_name} ({shared}) SELECT {shared} FROM tasks")
        after = conn.execute(f"SELECT COUNT(*) AS n FROM {tmp_name}").fetchone()["n"]
        if before != after:
            raise sqlite3.IntegrityError(
                f"tasks migration copied {after} of {before} rows; leaving the old table in place"
            )
        conn.execute("DROP TABLE tasks")
        conn.execute(f"ALTER TABLE {tmp_name} RENAME TO tasks")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project_state ON tasks(project_id, state)")
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise sqlite3.IntegrityError(
                f"tasks migration would leave {len(broken)} dangling reference(s); leaving the old table in place"
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def init_db(conn: sqlite3.Connection) -> None:
    """Create schema tables, apply idempotent column migrations, and seed rules/models."""
    conn.executescript(SCHEMA_DDL)
    _ensure_messages_proposal_channel(conn)
    # Schema v6: Queue Deck. STAGED state, depends_on and lane on tasks, lane pauses.
    _ensure_tasks_staged_state(conn)
    _ensure_column(conn, "tasks", "depends_on_json", "TEXT NOT NULL DEFAULT '[]'")
    _ensure_column(conn, "tasks", "lane", "TEXT")
    _ensure_column(conn, "projects", "live_repo_path", "TEXT")
    _ensure_column(conn, "projects", "live_subdir", "TEXT")
    _ensure_column(conn, "projects", "public_compare_mode", "TEXT NOT NULL DEFAULT 'sha'")
    _ensure_column(conn, "projects", "public_exclude_globs_json", "TEXT NOT NULL DEFAULT '[]'")
    _ensure_column(conn, "projects", "require_ticket_for_commits", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "projects", "last_reconciled_at", "TEXT")
    _ensure_column(conn, "projects", "last_sync_json", "TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(conn, "drift_alerts", "fingerprint", "TEXT")
    _ensure_column(conn, "proposals", "head_recommendation", "TEXT")
    _ensure_column(conn, "proposals", "head_reviewed_by", "TEXT")
    # Schema v5: write gate. All additive; existing rows keep working unchanged
    # (every existing project starts as tier 'governed' with the gate 'off').
    _ensure_column(conn, "projects", "tier", "TEXT NOT NULL DEFAULT 'governed'")
    _ensure_column(conn, "projects", "write_gate", "TEXT NOT NULL DEFAULT 'off'")
    _ensure_column(conn, "projects", "extra_roots_json", "TEXT NOT NULL DEFAULT '[]'")
    _ensure_column(conn, "tickets", "session_id", "TEXT")
    _ensure_column(conn, "leases", "session_id", "TEXT")
    now = utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('created_at', ?)",
            (now,),
        )
        for rule in CURATED_HOUSE_RULES:
            conn.execute(
                """
                INSERT OR IGNORE INTO rules (
                    rule_number, scope, category, title, body,
                    enforcement, active, immutable_core, updated_by, updated_at
                ) VALUES (?, 'global', ?, ?, ?, ?, 1, 1, 'system', ?)
                """,
                (
                    rule.rule_number,
                    rule.category,
                    rule.title,
                    rule.body,
                    rule.enforcement,
                    now,
                ),
            )
        for mapping in DEFAULT_MODEL_MAPPINGS:
            conn.execute(
                """
                INSERT OR IGNORE INTO model_tiers (
                    pattern, tier, priority, notes, updated_by, updated_at
                ) VALUES (?, ?, ?, ?, 'system', ?)
                """,
                (
                    mapping.pattern.lower(),
                    mapping.tier,
                    mapping.priority,
                    mapping.notes,
                    now,
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def next_id(conn: sqlite3.Connection, prefix: str, width: int = 4) -> str:
    """Generate the next sequential human-readable ID within an active transaction."""
    row = conn.execute(
        "SELECT next_value FROM id_counters WHERE prefix = ?", (prefix,)
    ).fetchone()
    if row is None:
        val = 1
        conn.execute(
            "INSERT INTO id_counters(prefix, next_value) VALUES (?, ?)", (prefix, 2)
        )
    else:
        val = int(row["next_value"])
        conn.execute(
            "UPDATE id_counters SET next_value = ? WHERE prefix = ?", (val + 1, prefix)
        )
    return f"{prefix}-{val:0{width}d}"


def append_event(
    conn: sqlite3.Connection,
    *,
    project_id: str | None,
    actor_type: str,
    actor_id: str,
    event_type: str,
    entity_type: str,
    entity_id: str | None,
    payload: dict[str, Any],
    created_at: str | None = None,
) -> int:
    """Append an immutable audit event inside the current transaction."""
    ts = created_at or utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO events (
            created_at, project_id, actor_type, actor_id,
            event_type, entity_type, entity_id, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts,
            project_id,
            actor_type,
            actor_id,
            event_type,
            entity_type,
            entity_id,
            json.dumps(payload, sort_keys=True),
        ),
    )
    return int(cur.lastrowid)
