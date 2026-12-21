"""Pure-stdlib MCP server over stdio (JSON-RPC 2.0) backed by the UNIX socket daemon."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, BinaryIO

from . import __version__
from .client import ControlPlaneClient
from .config import resolve_config
from .errors import BoardError, OwnerTTYRequiredError, ValidationError
from .timeutil import format_local_12h

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "board_boot",
        "description": (
            "Boot a session on a project: returns the 12 curated house rules, active Head lease "
            "(auto-renewing heartbeat if agent_id is active Head), model tier ladder, active path locks, "
            "pipeline counts, open drift alerts, and recent board feed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "agent_id": {"type": "string", "description": "Optional session ID for Head heartbeat renewal"},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "board_claim_head",
        "description": (
            "Claim or renew the single active Head lease for a project (20m default TTL, auto-renews "
            "on commands/MCP calls). Never supports force-owner takeover (interactive Owner TTY only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "model": {"type": "string"},
                "ttl_seconds": {"type": "integer", "minimum": 60},
            },
            "required": ["project_id", "agent_id", "model"],
        },
    },
    {
        "name": "board_release_head",
        "description": "Cleanly release/handoff the active Head lease for a project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["project_id", "agent_id"],
        },
    },
    {
        "name": "board_list",
        "description": (
            "List board entities: tasks (default), tickets, locks, alerts, messages, proposals, rules, models, projects, or events."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["tasks", "tickets", "locks", "alerts", "messages", "proposals", "rules", "models", "projects", "events"],
                    "default": "tasks",
                },
                "project_id": {"type": "string"},
                "task_id": {"type": "string"},
                "state": {"type": "string"},
                "status": {"type": "string"},
                "specialist_tag": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "agent_id": {"type": "string"},
            },
        },
    },
    {
        "name": "board_create_task",
        "description": (
            "Head-only: create a task with mandatory Rule 9 reality_evidence. It starts QUEUED, or STAGED "
            "when depends_on names tasks that have not LANDED yet (it unlocks the moment they all land)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "agent_id": {"type": "string", "description": "Active Head session ID"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "reality_evidence": {"type": "string"},
                "required_tier": {"type": "string", "enum": ["fast", "mid", "flagship"]},
                "specialist_tag": {"type": "string"},
                "target_paths": {"type": "array", "items": {"type": "string"}},
                "priority": {"type": "integer", "enum": [1, 2, 3]},
                "depends_on": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Task IDs in the same project that must be LANDED first",
                },
                "lane": {
                    "type": "string",
                    "description": "Builder lane (e.g. fable, opus, codex); default: specialist tag, else opus",
                },
            },
            "required": ["project_id", "agent_id", "title", "reality_evidence"],
        },
    },
    {
        "name": "board_queue",
        "description": (
            "Queue Deck (read-only): every lane of a project with its pause state and staged/ready/building "
            "counts, and every STAGED / QUEUED / BUILDING task with what it waits on and its pre-staged ticket."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "include_all": {
                    "type": "boolean",
                    "description": "Also list tasks in verification and HELD tasks",
                },
                "agent_id": {"type": "string"},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "board_issue_ticket",
        "description": (
            "Head-only: issue a scoped builder or verifier ticket bound to 1 task, 1 worktree, "
            "and explicit read/write path boundaries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "role": {"type": "string", "enum": ["builder", "verifier"]},
                "worktree_path": {"type": "string"},
                "head_agent_id": {"type": "string"},
                "allowed_write_globs": {"type": "array", "items": {"type": "string"}},
                "allowed_read_globs": {"type": "array", "items": {"type": "string"}},
                "allowed_model": {"type": "string"},
                "required_tier": {"type": "string", "enum": ["fast", "mid", "flagship"]},
                "assigned_agent_id": {"type": "string"},
                "assigned_model": {"type": "string"},
                "specialist_tag": {"type": "string"},
                "branch_name": {"type": "string"},
                "ttl_seconds": {"type": "integer", "minimum": 60},
                "waiver_token": {"type": "string"},
                "unlock_tokens": {"type": "array", "items": {"type": "string"}},
                "prestage": {
                    "type": "boolean",
                    "description": (
                        "Verifier only: issue ahead of time; takeable once the build is submitted. "
                        "(Builder tickets can always be pre-staged on a STAGED or QUEUED task.)"
                    ),
                },
            },
            "required": ["task_id", "role", "worktree_path", "head_agent_id"],
        },
    },
    {
        "name": "board_take_ticket",
        "description": "Worker/Verifier: claim an ISSUED scoped ticket with agent_id and model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "model": {"type": "string"},
                "specialist_tag": {"type": "string"},
                "waiver_token": {"type": "string"},
            },
            "required": ["ticket_id", "agent_id", "model"],
        },
    },
    {
        "name": "board_submit_build",
        "description": (
            "Builder: submit commit_sha, touched_paths, deleted_paths, and diff_summary to move "
            "task BUILDING -> STAGE_1_VERIFY (enforces write boundaries, path locks, and Rule 5)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "touched_paths": {"type": "array", "items": {"type": "string"}},
                "deleted_paths": {"type": "array", "items": {"type": "string"}},
                "diff_summary": {"type": "string"},
                "unlock_tokens": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["ticket_id", "agent_id", "commit_sha", "touched_paths", "diff_summary"],
        },
    },
    {
        "name": "board_submit_verdict",
        "description": (
            "Submit Stage 1 (independent Verifier != Builder and != Head) or Stage 2 (active Head) verdict "
            "with real Rule 10 check evidence (rejects stderr suppression like 2>/dev/null)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "stage": {"type": "integer", "enum": [1, 2]},
                "agent_id": {"type": "string"},
                "model": {"type": "string"},
                "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
                "diff_commit_sha": {"type": "string"},
                "summary": {"type": "string"},
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "exit_code": {"type": "integer"},
                            "output": {"type": "string"},
                        },
                        "required": ["command", "exit_code"],
                    },
                },
                "ticket_id": {"type": "string"},
                "waiver_token": {"type": "string"},
            },
            "required": ["task_id", "stage", "agent_id", "model", "verdict", "diff_commit_sha", "summary", "checks"],
        },
    },
    {
        "name": "board_post",
        "description": "Post a message to the live cross-model board feed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "author_role": {"type": "string", "enum": ["head", "builder", "verifier"]},
                "author_id": {"type": "string"},
                "body": {"type": "string"},
                "task_id": {"type": "string"},
                "model": {"type": "string"},
                "channel": {"type": "string", "enum": ["board", "alert", "handoff", "proposal"]},
            },
            "required": ["project_id", "author_role", "author_id", "body"],
        },
    },
    {
        "name": "board_check_locks",
        "description": "Dry-run check paths and deletions against active path locks, ticket boundaries, and unlock tokens.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "deleted_paths": {"type": "array", "items": {"type": "string"}},
                "task_id": {"type": "string"},
                "ticket_id": {"type": "string"},
                "caller_model": {"type": "string"},
                "unlock_tokens": {"type": "array", "items": {"type": "string"}},
                "agent_id": {"type": "string"},
            },
            "required": ["project_id", "paths"],
        },
    },
    {
        "name": "board_land",
        "description": (
            "Head-only: atomically mark a task LANDED after both Stage 1 PASS and Stage 2 Head PASS, "
            "recording landed commit SHA and 3-way sync SHAs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "head_agent_id": {"type": "string"},
                "landed_commit_sha": {"type": "string"},
                "sync_live_sha": {"type": "string"},
                "sync_local_sha": {"type": "string"},
                "sync_github_sha": {"type": "string"},
                "gate_checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "exit_code": {"type": "integer"},
                            "output": {"type": "string"},
                        },
                        "required": ["command", "exit_code"],
                    },
                },
                "unlock_tokens": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["task_id", "head_agent_id", "landed_commit_sha"],
        },
    },
    {
        "name": "board_close_superseded",
        "description": "Head-only: close an already-finished or superseded task with mandatory Rule 9 close_evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "close_evidence": {"type": "string"},
            },
            "required": ["task_id", "agent_id", "close_evidence"],
        },
    },
    {
        "name": "board_stage_root_script",
        "description": (
            "Stage a SHA-256-pinned root script supporting --dry-run, --apply, and --undo for Owner review (Rule 7)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "script_path": {"type": "string"},
                "summary": {"type": "string"},
                "agent_id": {"type": "string"},
                "task_id": {"type": "string"},
            },
            "required": ["project_id", "script_path", "summary", "agent_id"],
        },
    },
    {
        "name": "board_reconcile",
        "description": (
            "Run the self-reconciler for a project: compares 3-way LIVE/SHIP/GITHUB SHAs, flags unmerged "
            "branches, stashes, dirty/stale worktrees, orphaned scratch, runs health probes, and refreshes "
            "read-only MASTER-TODO.md and SESSION-BRIEF.md snapshots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "fetch_remote": {"type": "boolean"},
                "run_health": {"type": "boolean"},
                "render_snapshots": {"type": "boolean"},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "board_render_snapshots",
        "description": "Re-render read-only MASTER-TODO.md and SESSION-BRIEF.md from board.db.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "out_dir": {"type": "string"},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "board_verify_commit",
        "description": (
            "Dry-run check whether a commit SHA has signed Stage 1 PASS + Stage 2 Head PASS and clears "
            "all active path locks and Rule 5 deletion checks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "touched_paths": {"type": "array", "items": {"type": "string"}},
                "deleted_paths": {"type": "array", "items": {"type": "string"}},
                "task_id": {"type": "string"},
                "unlock_tokens": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["project_id", "commit_sha", "touched_paths"],
        },
    },
    {
        "name": "board_propose",
        "description": (
            "Submit an out-of-scope agent recommendation or missed edge-case proposal (PRP-xxxx) "
            "for Head vetting and Owner decision without breaking current ticket scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "author_agent": {"type": "string"},
                "author_model": {"type": "string"},
                "title": {"type": "string"},
                "rationale": {"type": "string"},
                "area": {"type": "string"},
                "impact": {"type": "string", "enum": ["low", "med", "high"], "default": "med"},
                "related_task_id": {"type": "string"},
            },
            "required": ["project_id", "author_agent", "author_model", "title", "rationale"],
        },
    },
    {
        "name": "board_list_proposals",
        "description": "List agent proposals/recommendations for a project (optionally filtered by status or 'OPEN').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["OPEN", "NEW", "HEAD_REVIEWED", "OWNER_APPROVED", "DEFERRED", "DISMISSED"],
                },
                "agent_id": {"type": "string"},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "board_review_proposal",
        "description": (
            "Head-only: vet an agent proposal and attach a recommendation (bring_to_owner|defer|dismiss) "
            "and head_note for Owner TTY review. Owner approval/promotion is strictly interactive Owner TTY only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string"},
                "head_agent_id": {"type": "string"},
                "head_note": {"type": "string"},
                "recommendation": {
                    "type": "string",
                    "enum": ["bring_to_owner", "defer", "dismiss"],
                    "default": "bring_to_owner",
                },
            },
            "required": ["proposal_id", "head_agent_id", "head_note"],
        },
    },
]

MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "nyxboard://rules",
        "name": "Curated House Constitution (12 Rules)",
        "description": "The 12 curated house rules enforced by the Nyxus Control Board.",
        "mimeType": "application/json",
    },
    {
        "uri": "nyxboard://models",
        "name": "Configurable Model Tier Ladder",
        "description": "Current fast < mid < flagship model tier mappings stored in board.db.",
        "mimeType": "application/json",
    },
    {
        "uri": "nyxboard://projects",
        "name": "Registered Control Board Projects",
        "description": "Projects registered on the Nyxus Control Board and their active Head leases.",
        "mimeType": "application/json",
    },
]


class MCPServer:
    """JSON-RPC 2.0 MCP server delegating strictly to ControlPlaneClient (client_kind='mcp')."""

    def __init__(self, client: ControlPlaneClient) -> None:
        self.client = client

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        args = dict(arguments or {})

        if name == "board_boot":
            data = self.client.call(
                "boot",
                {"project_id": args["project_id"], "agent_id": args.get("agent_id")},
            )
            data["server_time_12h"] = format_local_12h(data.get("server_time_utc"))
            if data.get("active_head"):
                data["active_head"]["expires_at_12h"] = format_local_12h(
                    data["active_head"]["expires_at"]
                )
            return data

        if name == "board_claim_head":
            if args.get("force_owner"):
                raise OwnerTTYRequiredError(
                    "claim-head --force-owner is forbidden over MCP; interactive Owner TTY only."
                )
            payload: dict[str, Any] = {
                "project_id": args["project_id"],
                "agent_id": args["agent_id"],
                "model": args["model"],
                "force_owner": False,
            }
            if "ttl_seconds" in args and args["ttl_seconds"] is not None:
                payload["ttl_seconds"] = int(args["ttl_seconds"])
            lease = self.client.call("claim_head", payload)
            lease["expires_at_12h"] = format_local_12h(lease["expires_at"])
            return lease

        if name == "board_release_head":
            return self.client.call(
                "release_head",
                {
                    "project_id": args["project_id"],
                    "agent_id": args["agent_id"],
                    "reason": args.get("reason", "Clean handoff"),
                },
            )

        if name == "board_list":
            kind = str(args.get("kind", "tasks")).strip().lower()
            if kind == "tasks":
                return self.client.call(
                    "list_tasks",
                    {
                        "project_id": args.get("project_id"),
                        "state": args.get("state"),
                        "specialist_tag": args.get("specialist_tag"),
                        "agent_id": args.get("agent_id"),
                    },
                )
            if kind == "tickets":
                return self.client.call(
                    "list_tickets",
                    {
                        "project_id": args.get("project_id"),
                        "task_id": args.get("task_id"),
                        "status": args.get("status"),
                    },
                )
            if kind == "locks":
                return self.client.call("list_locks", {"project_id": args.get("project_id")})
            if kind == "alerts":
                return self.client.call(
                    "list_alerts",
                    {"project_id": args.get("project_id"), "status": args.get("status", "OPEN")},
                )
            if kind == "messages":
                if not args.get("project_id"):
                    raise ValidationError("project_id is required when listing messages.")
                return self.client.call(
                    "list_messages",
                    {
                        "project_id": args["project_id"],
                        "task_id": args.get("task_id"),
                        "limit": int(args.get("limit", 30)),
                        "agent_id": args.get("agent_id"),
                    },
                )
            if kind == "proposals":
                return self.client.call(
                    "list_proposals",
                    {
                        "project_id": args.get("project_id"),
                        "status": args.get("status"),
                        "agent_id": args.get("agent_id"),
                    },
                )
            if kind == "rules":
                return self.client.call("list_rules", {"project_id": args.get("project_id")})
            if kind == "models":
                return self.client.call("list_model_tiers")
            if kind == "projects":
                return self.client.call("list_projects")
            if kind == "events":
                return self.client.call(
                    "list_events",
                    {"project_id": args.get("project_id"), "limit": int(args.get("limit", 30))},
                )
            raise ValidationError(f"Unsupported board_list kind: {kind!r}")

        if name == "board_create_task":
            return self.client.call(
                "create_task",
                {
                    "project_id": args["project_id"],
                    "agent_id": args["agent_id"],
                    "title": args["title"],
                    "description": args.get("description", ""),
                    "reality_evidence": args["reality_evidence"],
                    "required_tier": args.get("required_tier", "mid"),
                    "specialist_tag": args.get("specialist_tag"),
                    "target_paths": args.get("target_paths", []),
                    "priority": int(args.get("priority", 2)),
                    "depends_on": args.get("depends_on") or [],
                    "lane": args.get("lane"),
                },
            )

        if name == "board_queue":
            return self.client.call(
                "queue_show",
                {
                    "project_id": args["project_id"],
                    "include_all": bool(args.get("include_all", False)),
                    "agent_id": args.get("agent_id"),
                },
            )

        if name == "board_issue_ticket":
            return self.client.call(
                "issue_ticket",
                {
                    "task_id": args["task_id"],
                    "role": args["role"],
                    "worktree_path": args["worktree_path"],
                    "head_agent_id": args["head_agent_id"],
                    "allowed_write_globs": args.get("allowed_write_globs"),
                    "allowed_read_globs": args.get("allowed_read_globs"),
                    "allowed_model": args.get("allowed_model"),
                    "required_tier": args.get("required_tier"),
                    "assigned_agent_id": args.get("assigned_agent_id"),
                    "assigned_model": args.get("assigned_model"),
                    "specialist_tag": args.get("specialist_tag"),
                    "branch_name": args.get("branch_name"),
                    "ttl_seconds": int(args.get("ttl_seconds", 3600)),
                    "waiver_token": args.get("waiver_token"),
                    "unlock_tokens": args.get("unlock_tokens"),
                    "prestage": bool(args.get("prestage", False)),
                },
            )

        if name == "board_take_ticket":
            return self.client.call(
                "take_ticket",
                {
                    "ticket_id": args["ticket_id"],
                    "agent_id": args["agent_id"],
                    "model": args["model"],
                    "specialist_tag": args.get("specialist_tag"),
                    "waiver_token": args.get("waiver_token"),
                },
            )

        if name == "board_submit_build":
            return self.client.call(
                "submit_build",
                {
                    "ticket_id": args["ticket_id"],
                    "agent_id": args["agent_id"],
                    "commit_sha": args["commit_sha"],
                    "touched_paths": args["touched_paths"],
                    "deleted_paths": args.get("deleted_paths", []),
                    "diff_summary": args["diff_summary"],
                    "unlock_tokens": args.get("unlock_tokens"),
                },
            )

        if name == "board_submit_verdict":
            return self.client.call(
                "submit_verdict",
                {
                    "task_id": args["task_id"],
                    "stage": int(args["stage"]),
                    "agent_id": args["agent_id"],
                    "model": args["model"],
                    "verdict": args["verdict"],
                    "diff_commit_sha": args["diff_commit_sha"],
                    "summary": args["summary"],
                    "checks": args["checks"],
                    "ticket_id": args.get("ticket_id"),
                    "waiver_token": args.get("waiver_token"),
                },
            )

        if name == "board_post":
            if str(args.get("author_role", "")).strip().lower() == "owner":
                raise OwnerTTYRequiredError("Posting with author_role='owner' is forbidden over MCP.")
            return self.client.call(
                "post_message",
                {
                    "project_id": args["project_id"],
                    "author_role": args["author_role"],
                    "author_id": args["author_id"],
                    "body": args["body"],
                    "task_id": args.get("task_id"),
                    "model": args.get("model"),
                    "channel": args.get("channel", "board"),
                },
            )

        if name == "board_check_locks":
            return self.client.call(
                "check_locks",
                {
                    "project_id": args["project_id"],
                    "paths": args["paths"],
                    "deleted_paths": args.get("deleted_paths", []),
                    "task_id": args.get("task_id"),
                    "ticket_id": args.get("ticket_id"),
                    "caller_model": args.get("caller_model"),
                    "unlock_tokens": args.get("unlock_tokens"),
                    "agent_id": args.get("agent_id"),
                },
            )

        if name == "board_land":
            return self.client.call(
                "land_task",
                {
                    "task_id": args["task_id"],
                    "head_agent_id": args["head_agent_id"],
                    "landed_commit_sha": args["landed_commit_sha"],
                    "sync_live_sha": args.get("sync_live_sha"),
                    "sync_local_sha": args.get("sync_local_sha"),
                    "sync_github_sha": args.get("sync_github_sha"),
                    "gate_checks": args.get("gate_checks"),
                    "unlock_tokens": args.get("unlock_tokens"),
                },
            )

        if name == "board_close_superseded":
            return self.client.call(
                "close_superseded",
                {
                    "task_id": args["task_id"],
                    "agent_id": args["agent_id"],
                    "close_evidence": args["close_evidence"],
                },
            )

        if name == "board_stage_root_script":
            return self.client.call(
                "stage_root_script",
                {
                    "project_id": args["project_id"],
                    "script_path": args["script_path"],
                    "summary": args["summary"],
                    "agent_id": args["agent_id"],
                    "task_id": args.get("task_id"),
                },
            )

        if name == "board_reconcile":
            return self.client.call(
                "reconcile_project",
                {
                    "project_id": args["project_id"],
                    "fetch_remote": bool(args.get("fetch_remote", False)),
                    "run_health": bool(args.get("run_health", True)),
                    "render_snapshots": bool(args.get("render_snapshots", True)),
                },
            )

        if name == "board_render_snapshots":
            return self.client.call(
                "render_snapshots",
                {
                    "project_id": args["project_id"],
                    "out_dir": args.get("out_dir"),
                },
            )

        if name == "board_verify_commit":
            return self.client.call(
                "verify_commit_authorization",
                {
                    "project_id": args["project_id"],
                    "commit_sha": args["commit_sha"],
                    "touched_paths": args["touched_paths"],
                    "deleted_paths": args.get("deleted_paths", []),
                    "task_id": args.get("task_id"),
                    "unlock_tokens": args.get("unlock_tokens"),
                },
            )

        if name == "board_propose":
            return self.client.call(
                "propose",
                {
                    "project_id": args["project_id"],
                    "author_agent": args["author_agent"],
                    "author_model": args["author_model"],
                    "title": args["title"],
                    "rationale": args["rationale"],
                    "area": args.get("area", ""),
                    "impact": args.get("impact", "med"),
                    "related_task_id": args.get("related_task_id"),
                },
            )

        if name == "board_list_proposals":
            return self.client.call(
                "list_proposals",
                {
                    "project_id": args["project_id"],
                    "status": args.get("status"),
                    "agent_id": args.get("agent_id"),
                },
            )

        if name == "board_review_proposal":
            return self.client.call(
                "review_proposal",
                {
                    "proposal_id": args["proposal_id"],
                    "head_agent_id": args["head_agent_id"],
                    "head_note": args["head_note"],
                    "recommendation": args.get("recommendation", "bring_to_owner"),
                },
            )

        raise ValidationError(f"Unknown MCP tool: {name!r}")

    def _read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "nyxboard://rules":
            data = self.client.call("list_rules")
        elif uri == "nyxboard://models":
            data = self.client.call("list_model_tiers")
        elif uri == "nyxboard://projects":
            data = self.client.call("list_projects")
        else:
            raise ValidationError(f"Unknown resource URI: {uri!r}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, indent=2, ensure_ascii=False),
                }
            ]
        }

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and expect no response
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion", SUPPORTED_PROTOCOL_VERSIONS[0]))
            chosen = client_proto if client_proto in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": chosen,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "nyxus-board", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": MCP_RESOURCES}}

        if method == "resources/read":
            try:
                uri = str(params.get("uri", ""))
                return {"jsonrpc": "2.0", "id": req_id, "result": self._read_resource(uri)}
            except BoardError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": exc.message, "data": exc.to_dict()},
                }

        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            try:
                result = self._call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, indent=2, ensure_ascii=False),
                            }
                        ],
                        "structuredContent": result,
                        "isError": False,
                    },
                }
            except KeyError as exc:
                err = ValidationError(f"Missing required argument {exc} for tool {tool_name!r}.")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err.to_dict(), indent=2)}],
                        "structuredContent": err.to_dict(),
                        "isError": True,
                    },
                }
            except BoardError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(exc.to_dict(), indent=2)}],
                        "structuredContent": exc.to_dict(),
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }


def _read_framed_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read either NDJSON (standard MCP stdio) or Content-Length framed JSON-RPC."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "ndjson"
        # Header-based framing (Content-Length: N)
        headers: dict[str, str] = {}
        first = line.decode("ascii", errors="replace").strip()
        if ":" in first:
            k, v = first.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        while True:
            hdr_line = stream.readline()
            if not hdr_line or hdr_line in (b"\r\n", b"\n"):
                break
            decoded = hdr_line.decode("ascii", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers.get("content-length", "0"))
        if length <= 0:
            continue
        body = stream.read(length)
        if not body:
            return None, "content-length"
        return json.loads(body.decode("utf-8")), "content-length"


def _write_framed_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(server: MCPServer, *, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    in_stream = stdin or sys.stdin.buffer
    out_stream = stdout or sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_framed_message(in_stream)
        except json.JSONDecodeError as exc:
            _write_framed_message(
                out_stream,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                "ndjson",
            )
            continue
        if msg is None:
            return 0
        resp = server.handle_request(msg)
        if resp is not None:
            _write_framed_message(out_stream, resp, framing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nyx-board-mcp",
        description="Run the Nyxus Control Board MCP server over stdio.",
    )
    parser.add_argument("--home", help="Control-plane home directory")
    parser.add_argument("--db", help="Path to SQLite board.db")
    parser.add_argument("--socket", help="Path to UNIX domain socket")
    parser.add_argument("--no-autostart", action="store_true", help="Do not auto-start daemon")
    args = parser.parse_args(argv)

    cfg = resolve_config(
        home_dir=args.home,
        db_path=args.db,
        socket_path=args.socket,
        auto_start_daemon=False if args.no_autostart else None,
    )
    client = ControlPlaneClient(cfg, client_kind="mcp")
    server = MCPServer(client)
    return serve_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())
