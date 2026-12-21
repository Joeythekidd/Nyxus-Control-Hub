"""Engine half of the write gate: sessions, the gate decision, and its policy.

Mixed into ControlPlaneEngine. Kept in its own file so the gate can be read
(and reviewed) in one place; engine.py only gains the hooks that bind a
session to the ticket or lease it takes.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from .errors import NotFoundError, PermissionDeniedError, ValidationError
from .locks import evaluate_locks_and_deletions
from .schema import append_event, next_id
from .timeutil import add_seconds_iso, format_local_12h, parse_iso
from .harnesses import ONE_SESSION_PER_PROCESS, canonical as _harness_name, from_comm as _harness_of
from .writegate import (
    MODES,
    TIERS,
    GateMap,
    ProcTree,
    Root,
    collect_touches,
    decide,
    needs_board,
    pick_harness,
    render_brief,
    resolve_path,
)

MAX_GATE_OFF_SECONDS = 8 * 3600
_EVENT_REPEAT_SECONDS = 60


def _real(p: str) -> str:
    return os.path.realpath(os.path.expanduser(str(p)))


class _GateContext:
    """What the decision needs to know about the calling session."""

    def __init__(self, engine: "WriteGateMixin", sess: sqlite3.Row | None) -> None:
        self._engine = engine
        self.session: dict[str, Any] | None = dict(sess) if sess is not None else None
        self.head_projects: set[str] = set()
        self.tickets: list[dict[str, Any]] = []
        if sess is None:
            return
        now = engine._now()
        for row in engine._conn.execute(
            "SELECT project_id, expires_at FROM leases WHERE session_id = ? AND status = 'ACTIVE'", (sess["id"],)
        ).fetchall():
            if parse_iso(row["expires_at"]) > now:
                self.head_projects.add(row["project_id"])
        for row in engine._conn.execute(
            "SELECT * FROM tickets WHERE session_id = ? AND status = 'ACTIVE'", (sess["id"],)
        ).fetchall():
            if parse_iso(row["expires_at"]) <= now:
                continue
            self.tickets.append({
                "id": row["id"], "role": row["role"], "project_id": row["project_id"], "task_id": row["task_id"],
                "worktree_path": _real(row["worktree_path"]) if row["worktree_path"] else "",
            })

    def check_paths(self, root: Root, rels: list[str], *, ticket_id: str | None = None,
                    deleted: bool = False, scoped: bool = True) -> tuple[bool, str]:
        """Locks, the ticket's write boundary and Rule 5, exactly as at commit time."""
        eng = self._engine
        proj = eng._get_project_row(root.project_id)
        task_id = caller_tier = None
        globs: list[str] | None = None
        if ticket_id:
            tk = eng._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if tk is not None:
                task_id, caller_tier = tk["task_id"], tk["assigned_tier"]
                if scoped:
                    globs = json.loads(tk["allowed_write_globs_json"])
        try:
            tokens = eng._resolve_valid_unlock_tokens_in_tx(
                project_id=root.project_id, task_id=task_id, ticket_id=ticket_id, explicit_tokens=None)
        except PermissionDeniedError:
            tokens = []
        res = evaluate_locks_and_deletions(
            paths=[] if deleted else list(rels),
            deleted_paths=list(rels) if deleted else [],
            locks=eng._active_locks_for_project_in_tx(root.project_id),
            unlock_tokens=tokens,
            repo_path=proj["repo_path"],
            caller_tier=caller_tier,
            allowed_write_globs=globs,
        )
        if res["allowed"]:
            return True, ""
        return False, str(res["violations"][0]["message"])


class WriteGateMixin:
    # Tests replace these.
    gate_proc: ProcTree | None = None
    gate_protected_override: list[dict[str, Any]] | None = None

    # ── plumbing ─────────────────────────────────────────────────────
    def _gate_proctree(self) -> ProcTree:
        if self.gate_proc is None:
            self.gate_proc = ProcTree()
        return self.gate_proc

    @property
    def gate_map_path(self) -> Path:
        return self.db_path.parent / "gate-map.json"

    def _meta_get(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else None

    def _meta_set(self, key: str, value: str) -> None:
        self._conn.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)", (key, value))

    def _gate_protected(self) -> list[dict[str, Any]]:
        """Paths no agent changes: the hook configuration, the board's own
        state, and the board's own code."""
        if self.gate_protected_override is not None:
            return [dict(p) for p in self.gate_protected_override]
        home = os.path.expanduser("~")
        code_root = Path(__file__).resolve().parents[2]
        if not (code_root / "src" / "nyxus_board").is_dir():
            code_root = Path(__file__).resolve().parent
        return [
            {"path": _real(f"{home}/.claude/settings.json"), "strict": True},
            {"path": _real(f"{home}/.claude/settings.local.json"), "strict": True},
            {"path": "/etc/claude-code", "strict": True},
            {"path": _real(str(self.db_path.parent)), "strict": True},
            {"path": str(code_root), "strict": False},
        ]

    def gate_map(self) -> dict[str, Any]:
        """Every registered path with its tier and mode: the gate's world."""
        with self._lock:
            now = self._now()
            projects = []
            for row in self._conn.execute("SELECT * FROM projects ORDER BY id").fetchall():
                roots = [{"path": _real(row["repo_path"]), "kind": "repo"}]
                if row["live_repo_path"]:
                    roots.append({"path": _real(row["live_repo_path"]), "kind": "live",
                                  "live_subdir": row["live_subdir"] or ""})
                if row["state_dir"]:
                    roots.append({"path": _real(row["state_dir"]), "kind": "state"})
                for extra in json.loads(row["extra_roots_json"] or "[]"):
                    roots.append({"path": _real(extra), "kind": "extra"})
                projects.append({"id": row["id"], "tier": row["tier"], "mode": row["write_gate"], "roots": roots})
            off = self._meta_get("gate_off_until")
            active_off = off if off and parse_iso(off) > now else None
            return {
                "version": 1,
                "generated_at": now.isoformat(timespec="seconds"),
                "gate_off_until": active_off,
                "gate_off_reason": self._meta_get("gate_off_reason") if active_off else None,
                "protected": self._gate_protected(),
                "projects": projects,
            }

    def _write_gate_map(self) -> None:
        """Cache the map beside the database so the hook can read it with
        the daemon down. Best effort: a failure here never fails the caller."""
        try:
            data = self.gate_map()
            stable = json.dumps({k: v for k, v in data.items() if k != "generated_at"}, sort_keys=True)
            if stable == getattr(self, "_gate_map_last", None) and self.gate_map_path.exists():
                return
            tmp = self.gate_map_path.with_suffix(".json.tmp")
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, self.gate_map_path)
            self._gate_map_last = stable
        except (OSError, sqlite3.Error, ValueError):
            pass

    # ── sessions ─────────────────────────────────────────────────────
    def _find_session_in_tx(self, harness_session_id: str | None, caller_pid: int | None,
                            harness: str = "claude-code") -> sqlite3.Row | None:
        if harness_session_id:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE harness = ? AND harness_session_id = ?",
                (harness, harness_session_id),
            ).fetchone()
            if row is not None:
                return row
        if caller_pid:
            for pid, start, _comm in self._gate_proctree().ancestry(caller_pid):
                rows = self._conn.execute(
                    "SELECT * FROM sessions WHERE harness_pid = ? AND harness_start = ? AND ended_at IS NULL "
                    "ORDER BY started_at DESC LIMIT 2",
                    (pid, start),
                ).fetchall()
                if len(rows) > 1:
                    return None  # one program hosting several conversations: the process proves nothing
                row = rows[0] if rows else None
                if row is not None:
                    if (harness_session_id and row["harness_session_id"]
                            and row["harness_session_id"] != harness_session_id
                            and row["harness"] not in ONE_SESSION_PER_PROCESS):
                        return None  # another conversation of the same program
                    if harness_session_id and not row["harness_session_id"]:
                        self._conn.execute("UPDATE sessions SET harness_session_id = ? WHERE id = ?",
                                           (harness_session_id, row["id"]))
                        row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (row["id"],)).fetchone()
                    return row
        return None

    def _bind_session_in_tx(self, caller_pid: int | None, *, table: str, row_id: str, steal: bool) -> str | None:
        """Tie a ticket or lease to the session whose process took it."""
        if table not in ("tickets", "leases") or not caller_pid:
            return None
        sess = self._find_session_in_tx(None, caller_pid)
        if sess is None:
            return None
        cur = self._conn.execute(f"SELECT session_id FROM {table} WHERE id = ?", (row_id,)).fetchone()
        if cur is None:
            return None
        if cur["session_id"] and cur["session_id"] != sess["id"] and not steal:
            other = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (cur["session_id"],)).fetchone()
            if (other is not None and other["ended_at"] is None
                    and self._gate_proctree().alive(other["harness_pid"], other["harness_start"])):
                return None  # the session that holds it is still running
        self._conn.execute(f"UPDATE {table} SET session_id = ? WHERE id = ?", (sess["id"], row_id))
        return str(sess["id"])

    def _reap_sessions_in_tx(self) -> None:
        proc = self._gate_proctree()
        now_iso = self._now_iso()
        for row in self._conn.execute(
            "SELECT id, harness_pid, harness_start FROM sessions WHERE ended_at IS NULL AND harness_pid IS NOT NULL"
        ).fetchall():
            if not proc.alive(row["harness_pid"], row["harness_start"]):
                self._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (now_iso, row["id"]))

    def _format_session(self, row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        ctx = _GateContext(self, row)
        roles = sorted({"head"} if ctx.head_projects else set()) + sorted({t["role"] for t in ctx.tickets})
        out["roles"] = roles
        out["tickets"] = [t["id"] for t in ctx.tickets]
        out["head_of"] = sorted(ctx.head_projects)
        return out

    def _session_brief(self, sess: sqlite3.Row) -> str:
        pid = sess["project_id"]
        if not pid:
            return render_brief(session_id=sess["id"], project=None, rules=[])
        proj = self._get_project_row(pid)
        rules = [(int(r["rule_number"]), str(r["title"]))
                 for r in self.list_rules(project_id=pid) if r.get("rule_number") is not None]
        lease = self._conn.execute(
            "SELECT * FROM leases WHERE project_id = ? AND status = 'ACTIVE'", (pid,)).fetchone()
        head = (f"Head: {lease['agent_id']} ({lease['model']}), lease ends {format_local_12h(lease['expires_at'])}."
                if lease is not None else "Head: nobody is signed in as Head.")
        ctx = _GateContext(self, sess)
        mine = [t for t in ctx.tickets if t["project_id"] == pid]
        if pid in ctx.head_projects:
            you = "You: the Head of this project."
        elif mine:
            parts = []
            for t in mine:
                tk = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (t["id"],)).fetchone()
                if t["role"] == "builder":
                    globs = ", ".join(json.loads(tk["allowed_write_globs_json"])) or "nothing"
                    parts.append(f"builder on {t['id']} (task {t['task_id']}) · worktree {t['worktree_path']} · "
                                 f"may write: {globs}")
                else:
                    parts.append(f"verifier on {t['id']} (task {t['task_id']}): read the project, write only scratch")
            you = "You: " + "; ".join(parts)
        elif proj["tier"] == "light":
            you = "You: no ticket needed here; path locks and protected branches still apply."
        else:
            you = ("You: no ticket yet. Take your assigned ticket (board_take_ticket) before changing "
                   "project files.")
        alerts = self._conn.execute(
            "SELECT COUNT(*) AS n FROM drift_alerts WHERE project_id = ? AND status = 'OPEN'", (pid,)).fetchone()["n"]
        props = self._conn.execute(
            "SELECT COUNT(*) AS n FROM proposals WHERE project_id = ? AND status IN ('NEW', 'HEAD_REVIEWED')",
            (pid,)).fetchone()["n"]
        states = {r["state"]: r["n"] for r in self._conn.execute(
            "SELECT state, COUNT(*) AS n FROM tasks WHERE project_id = ? GROUP BY state", (pid,)).fetchall()}
        staged = f"staged {states['STAGED']}, " if states.get("STAGED") else ""
        counts = (f"Open: {alerts} alerts · {props} proposals · {staged}queued {states.get('QUEUED', 0)}, building "
                  f"{states.get('BUILDING', 0)}, in verify {states.get('STAGE_1_VERIFY', 0) + states.get('STAGE_2_HEAD', 0)}. "
                  f"Full detail: nyx-board boot --project {pid}")
        return render_brief(session_id=sess["id"],
                            project={"id": pid, "tier": proj["tier"], "mode": proj["write_gate"]},
                            rules=rules, head=head, you=you, counts=counts)

    def session_start(self, *, hook: dict[str, Any] | None = None, cwd: str | None = None,
                      harness: str | None = None, harness_session_id: str | None = None,
                      source: str | None = None, model: str | None = None,
                      caller_pid: int | None = None) -> dict[str, Any]:
        """Sign a session in: record it, resolve its project from the folder,
        and return the short brief the agent reads."""
        hook = hook if isinstance(hook, dict) else {}
        cwd = cwd or hook.get("cwd")
        if not cwd or not str(cwd).strip():
            raise ValidationError("session_start needs the session's working folder (cwd).")
        hsid = (harness_session_id or hook.get("session_id") or None)
        source = source or hook.get("source") or None
        raw_model = model or hook.get("model")
        model = raw_model if isinstance(raw_model, str) else None
        cwd_real = resolve_path(str(cwd), "/")
        root = GateMap(self.gate_map()).locate(cwd_real)
        project_id = root.project_id if root is not None else None
        harness_proc = pick_harness(self._gate_proctree().ancestry(caller_pid)) if caller_pid else None
        # Which agent program: what the adapter said, else what the process is called.
        harness = (_harness_name(harness) or _harness_name(hook.get("harness"))
                   or (_harness_of(harness_proc[2]) if harness_proc else None) or "claude-code")

        with self._tx():
            now_iso = self._now_iso()
            self._reap_sessions_in_tx()
            row = None
            if hsid:
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE harness = ? AND harness_session_id = ?", (harness, hsid)).fetchone()
            if row is None and harness_proc is not None and (harness in ONE_SESSION_PER_PROCESS or not hsid):
                # The same agent program with a new conversation id (/clear):
                # it is still the same session, so its tickets stay bound.
                # Only where one program is one conversation: elsewhere a new
                # conversation id is a new session, never an heir to another's ticket.
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE harness = ? AND harness_pid = ? AND harness_start = ? "
                    "AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1",
                    (harness, harness_proc[0], harness_proc[1]),
                ).fetchone()
            elif row is None and harness_proc is not None:
                # A sign-in typed by hand from this program, before any hook named the conversation.
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE harness = ? AND harness_pid = ? AND harness_start = ? "
                    "AND ended_at IS NULL AND harness_session_id IS NULL ORDER BY started_at DESC LIMIT 1",
                    (harness, harness_proc[0], harness_proc[1]),
                ).fetchone()
            if row is not None:
                self._conn.execute(
                    """
                    UPDATE sessions SET cwd = ?, project_id = ?, source = COALESCE(?, source),
                        model = COALESCE(?, model), harness_session_id = COALESCE(?, harness_session_id),
                        harness_pid = COALESCE(?, harness_pid), harness_start = COALESCE(?, harness_start),
                        last_seen_at = ?, ended_at = NULL
                    WHERE id = ?
                    """,
                    (cwd_real, project_id, source, model, hsid,
                     harness_proc[0] if harness_proc else None, harness_proc[1] if harness_proc else None,
                     now_iso, row["id"]),
                )
                sid, created = row["id"], False
                revived = row["ended_at"] is not None   # it had ended (its program exited) and is back
            else:
                revived = False
                sid = next_id(self._conn, "S")
                self._conn.execute(
                    """
                    INSERT INTO sessions (id, harness, harness_session_id, harness_pid, harness_start, project_id,
                                          cwd, model, source, started_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, harness, hsid, harness_proc[0] if harness_proc else None,
                     harness_proc[1] if harness_proc else None, project_id, cwd_real, model, source,
                     now_iso, now_iso),
                )
                created = True
                append_event(
                    self._conn, project_id=project_id, actor_type="session", actor_id=sid,
                    event_type="SESSION_STARTED", entity_type="session", entity_id=sid,
                    payload={"harness": harness, "cwd": cwd_real, "source": source, "model": model},
                    created_at=now_iso,
                )
            sess = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
            return {"session": self._format_session(sess), "created": created, "revived": revived, "project_id": project_id,
                    "brief": self._session_brief(sess)}

    def session_end(self, *, harness_session_id: str | None = None, session_id: str | None = None,
                    harness: str | None = None, caller_pid: int | None = None) -> dict[str, Any]:
        harness = _harness_name(harness) or "claude-code"
        with self._tx():
            row = None
            if session_id:
                row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                row = self._find_session_in_tx(harness_session_id, caller_pid, harness)
            if row is None:
                return {"ended": False}
            now_iso = self._now_iso()
            self._conn.execute("UPDATE sessions SET ended_at = ?, last_seen_at = ? WHERE id = ?",
                               (now_iso, now_iso, row["id"]))
            return {"ended": True, "session_id": row["id"]}

    def list_sessions(self, *, project_id: str | None = None, active_only: bool = True,
                      limit: int = 100) -> list[dict[str, Any]]:
        with self._tx():
            self._reap_sessions_in_tx()
            sql = "SELECT * FROM sessions"
            where, vals = [], []
            if project_id:
                where.append("project_id = ?")
                vals.append(project_id)
            if active_only:
                where.append("ended_at IS NULL")
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY last_seen_at DESC LIMIT ?"
            vals.append(int(limit))
            return [self._format_session(r) for r in self._conn.execute(sql, vals).fetchall()]

    # ── the decision ─────────────────────────────────────────────────
    def gate_check(self, *, hook: dict[str, Any], caller_pid: int | None = None) -> dict[str, Any]:
        """Decide one tool call. `hook` is the PreToolUse input as Claude Code
        sends it. In observe mode a refusal is recorded and let through."""
        if not isinstance(hook, dict):
            raise ValidationError("gate_check needs the hook input as an object.")
        now = self._now()
        gmap = GateMap(self.gate_map())
        if gmap.gate_off(now):
            return {"action": "allow", "rule": "GATE_OFF", "reason": "", "would_deny": False}
        touches = collect_touches(hook, gmap)
        if not needs_board(touches, gmap):
            return {"action": "allow", "rule": "", "reason": "", "would_deny": False}

        with self._tx():
            sess = self._find_session_in_tx(hook.get("session_id") or None, caller_pid,
                                            _harness_name(hook.get("harness")) or "claude-code")
            d = decide(touches, gmap, _GateContext(self, sess))
            out = d.to_dict()
            out["would_deny"] = False
            out["session_id"] = sess["id"] if sess is not None else None
            now_iso = now.isoformat(timespec="seconds")
            column = "allowed_count"
            if d.action == "deny":
                observed = d.mode != "enforce"
                column = "would_deny_count" if observed else "denied_count"
                if observed:
                    out["action"], out["would_deny"] = "allow", True
                key = (out["session_id"], d.rule, d.path, observed)
                seen: dict = self.__dict__.setdefault("_gate_seen", {})
                last = seen.get(key)
                if last is None or (now - last).total_seconds() >= _EVENT_REPEAT_SECONDS:
                    seen[key] = now
                    if len(seen) > 2000:
                        for k in sorted(seen, key=seen.get)[:1000]:
                            del seen[k]
                    ti = hook.get("tool_input") if isinstance(hook.get("tool_input"), dict) else {}
                    append_event(
                        self._conn, project_id=d.project_id, actor_type="session",
                        actor_id=out["session_id"] or "unsigned",
                        event_type="GATE_WOULD_DENY" if observed else "GATE_DENY",
                        entity_type="path", entity_id=d.path[:400],
                        payload={"rule": d.rule, "reason": d.reason, "detail": d.detail,
                                 "tool": hook.get("tool_name"), "cwd": hook.get("cwd"),
                                 "agent_type": hook.get("agent_type"),
                                 "command": str(ti.get("command") or "")[:300] or None},
                        created_at=now_iso,
                    )
            if sess is not None:
                self._conn.execute(
                    f"UPDATE sessions SET {column} = {column} + 1, last_seen_at = ? WHERE id = ?",
                    (now_iso, sess["id"]),
                )
            return out

    def list_gate_events(self, *, project_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM events WHERE event_type IN ('GATE_DENY', 'GATE_WOULD_DENY')"
            vals: list[Any] = []
            if project_id:
                sql += " AND project_id = ?"
                vals.append(project_id)
            sql += " ORDER BY id DESC LIMIT ?"
            vals.append(int(limit))
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in self._conn.execute(sql, vals)]

    # ── policy (Owner only) ──────────────────────────────────────────
    def set_gate_policy(self, *, project_id: str, tier: str | None = None, mode: str | None = None,
                        extra_roots: list[str] | None = None, owner_tty: bool = False) -> dict[str, Any]:
        """Change a project's tier, its gate mode, or its extra governed
        folders. Owner TTY only: an agent must not be able to open the gate."""
        self._require_owner_tty(owner_tty, "gate policy")
        if tier is not None and tier not in TIERS:
            raise ValidationError(f"tier must be one of {', '.join(TIERS)}.")
        if mode is not None and mode not in MODES:
            raise ValidationError(f"mode must be one of {', '.join(MODES)}.")
        with self._tx():
            row = self._get_project_row(project_id)
            new_tier = tier or row["tier"]
            new_mode = mode or row["write_gate"]
            new_roots = ([_real(p) for p in extra_roots] if extra_roots is not None
                         else json.loads(row["extra_roots_json"] or "[]"))
            now_iso = self._now_iso()
            self._conn.execute(
                "UPDATE projects SET tier = ?, write_gate = ?, extra_roots_json = ?, updated_at = ? WHERE id = ?",
                (new_tier, new_mode, json.dumps(new_roots), now_iso, project_id),
            )
            append_event(
                self._conn, project_id=project_id, actor_type="owner", actor_id="owner",
                event_type="GATE_POLICY_CHANGED", entity_type="project", entity_id=project_id,
                payload={"tier": [row["tier"], new_tier], "mode": [row["write_gate"], new_mode],
                         "extra_roots": new_roots},
                created_at=now_iso,
            )
            result = {"project_id": project_id, "tier": new_tier, "mode": new_mode, "extra_roots": new_roots}
        self._write_gate_map()
        return result

    def set_gate_off(self, *, seconds: int, reason: str, owner_tty: bool = False) -> dict[str, Any]:
        """The Owner's way out: suspend the whole gate for a set time."""
        self._require_owner_tty(owner_tty, "gate-off")
        seconds = int(seconds)
        if seconds <= 0 or seconds > MAX_GATE_OFF_SECONDS:
            raise ValidationError(f"gate-off takes between 1 second and {MAX_GATE_OFF_SECONDS // 3600} hours.")
        if not reason or not reason.strip():
            raise ValidationError("gate-off needs a reason (it is written to the audit log).")
        with self._tx():
            now = self._now()
            until = add_seconds_iso(now, seconds)
            self._meta_set("gate_off_until", until)
            self._meta_set("gate_off_reason", reason.strip())
            append_event(
                self._conn, project_id=None, actor_type="owner", actor_id="owner", event_type="GATE_OFF",
                entity_type="gate", entity_id=None, payload={"until": until, "reason": reason.strip()},
                created_at=now.isoformat(timespec="seconds"),
            )
        self._write_gate_map()
        return {"gate_off_until": until, "reason": reason.strip()}

    def clear_gate_off(self, *, owner_tty: bool = False) -> dict[str, Any]:
        self._require_owner_tty(owner_tty, "gate-on")
        with self._tx():
            now_iso = self._now_iso()
            self._meta_set("gate_off_until", "")
            append_event(
                self._conn, project_id=None, actor_type="owner", actor_id="owner", event_type="GATE_ON",
                entity_type="gate", entity_id=None, payload={}, created_at=now_iso,
            )
        self._write_gate_map()
        return {"gate_off_until": None}

    def gate_status(self, *, project_id: str | None = None) -> dict[str, Any]:
        with self._tx():
            self._reap_sessions_in_tx()
            data = self.gate_map()
            if project_id and not any(p["id"] == project_id for p in data["projects"]):
                raise NotFoundError(f"Project {project_id!r} not found.")
            since = add_seconds_iso(self._now(), -24 * 3600)
            projects = []
            for p in data["projects"]:
                if project_id and p["id"] != project_id:
                    continue
                counts = {r["event_type"]: r["n"] for r in self._conn.execute(
                    "SELECT event_type, COUNT(*) AS n FROM events WHERE project_id = ? AND created_at >= ? "
                    "AND event_type IN ('GATE_DENY', 'GATE_WOULD_DENY') GROUP BY event_type",
                    (p["id"], since)).fetchall()}
                active = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM sessions WHERE project_id = ? AND ended_at IS NULL",
                    (p["id"],)).fetchone()["n"]
                projects.append({**p, "denied_24h": counts.get("GATE_DENY", 0),
                                 "would_deny_24h": counts.get("GATE_WOULD_DENY", 0), "active_sessions": active})
            return {"gate_off_until": data["gate_off_until"], "gate_off_reason": data["gate_off_reason"],
                    "protected": data["protected"], "projects": projects,
                    "map_path": str(self.gate_map_path)}
