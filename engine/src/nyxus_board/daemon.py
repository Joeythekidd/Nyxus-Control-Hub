"""UNIX domain socket daemon owning board.db (Phase 1 user mode, Phase 2b privilege-separation ready)."""

from __future__ import annotations

import argparse
import os
import secrets
import select
import signal
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import BoardConfig, DEFAULT_SOCKET_MODE, resolve_config
from .engine import ControlPlaneEngine
from .errors import BoardError, PermissionDeniedError, ValidationError
from .protocol import (
    PeerCredentials,
    encode_message,
    get_peer_credentials,
    peer_agent_program,
    peer_is_sandboxed,
    recv_line,
    verify_peer_interactive_tty,
)
from .reconciler import reconcile_all_projects, reconcile_project
from .snapshots import render_project_snapshots
from .timeutil import utc_now_iso

# Methods that accept daemon-verified `owner_tty` (stripped from untrusted params!)
_OWNER_TTY_METHODS = frozenset(
    {
        "claim_head",
        "release_head",
        "create_project",
        "update_project",
        "add_project_rule",
        "update_rule",
        "set_model_tier",
        "remove_model_tier",
        "add_lock",
        "disable_lock",
        "mint_unlock_token",
        "revoke_unlock_token",
        "create_task",
        "hold_task",
        "unhold_task",
        "close_superseded",
        "revoke_ticket",
        "post_message",
        "resolve_alert",
        "decide_root_script",
        "decide_proposal",
        "set_gate_policy",
        "set_gate_off",
        "clear_gate_off",
        "set_task_dependencies",
        "set_task_lane",
        "set_task_priority",
        "set_lane_pause",
    }
)

# Methods that receive the kernel-verified pid of the calling process, so the
# engine can tell which signed-in session is calling (never taken from params).
_CALLER_PID_METHODS = frozenset(
    {
        "session_start",
        "session_end",
        "gate_check",
        "take_ticket",
        "heartbeat_ticket",
        "claim_head",
        "heartbeat_head",
        "queue_next",
        "queue_wait",
    }
)

# What a caller inside a sandbox may not ask of this daemon, which runs outside it as the user: to stop,
# to use the network, or to be pointed at a folder or a command. None: the whole method.
_NOT_FROM_A_SANDBOX: dict[str, frozenset[str] | None] = {
    "daemon_shutdown": None,
    "create_project": None,
    "update_project": frozenset({"repo_path", "live_repo_path", "live_subdir", "state_dir", "live_restart_cmd",
                                 "gate_commands", "health_commands"}),
    "render_snapshots": frozenset({"out_dir"}),
    "reconcile_project": frozenset({"snapshot_out_dir", "fetch_remote"}),
    "reconcile_all": frozenset({"fetch_remote"}),
}

# A board kept in a temporary folder is a test or a demo and guards nothing, so an agent running the test
# suites may answer its Owner prompts, and stop it from inside a sandbox. Fixed paths: $TMPDIR is chosen by
# whoever starts the daemon.
_SCRATCH_FOLDERS = tuple(Path(p) for p in ("/tmp", "/var/tmp", "/dev/shm", "/private/tmp", "/private/var/tmp",
                                           "/private/var/folders"))


def _is_scratch_board(home: Path) -> bool:
    return any(folder in home.resolve().parents for folder in _SCRATCH_FOLDERS)


def _refuse_from_sandbox(method: str, params: dict[str, Any], peer: PeerCredentials | None) -> None:
    if method not in _NOT_FROM_A_SANDBOX or not peer_is_sandboxed(peer):
        return
    fields = _NOT_FROM_A_SANDBOX[method]
    used = sorted(k for k in fields or () if params.get(k) not in (None, False))
    if fields is None or used:
        raise PermissionDeniedError(
            f"{method}{' with ' + ', '.join(used) if used else ''} is refused for a program inside a sandbox: "
            "it would act outside it. Run it from a terminal outside the sandbox.",
            code="SANDBOXED_CALLER",
        )


_ENGINE_METHODS = frozenset(
    {
        "create_project",
        "update_project",
        "list_projects",
        "get_project",
        "list_rules",
        "add_project_rule",
        "update_rule",
        "list_model_tiers",
        "set_model_tier",
        "remove_model_tier",
        "resolve_model",
        "add_lock",
        "disable_lock",
        "list_locks",
        "mint_unlock_token",
        "revoke_unlock_token",
        "list_unlock_tokens",
        "check_locks",
        "claim_head",
        "heartbeat_head",
        "release_head",
        "get_active_head",
        "boot",
        "create_task",
        "get_task",
        "list_tasks",
        "hold_task",
        "unhold_task",
        "close_superseded",
        "issue_ticket",
        "take_ticket",
        "heartbeat_ticket",
        "revoke_ticket",
        "list_tickets",
        "submit_build",
        "submit_verdict",
        "verify_commit_authorization",
        "land_task",
        "post_message",
        "list_messages",
        "list_alerts",
        "resolve_alert",
        "stage_root_script",
        "decide_root_script",
        "list_root_scripts",
        "propose",
        "review_proposal",
        "decide_proposal",
        "list_proposals",
        "list_events",
        "sweep_maintenance",
        "find_active_ticket_for_worktree",
        "session_start",
        "session_end",
        "list_sessions",
        "gate_check",
        "gate_status",
        "gate_map",
        "list_gate_events",
        "set_gate_policy",
        "set_gate_off",
        "clear_gate_off",
        "set_task_dependencies",
        "set_task_lane",
        "set_task_priority",
        "set_lane_pause",
        "queue_show",
        "queue_next",
        "queue_wait",
    }
)


def _is_socket_alive(socket_path: Path) -> bool:
    if not socket_path.exists():
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect(str(socket_path))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _peer_hung_up(conn: socket.socket) -> bool:
    """True once the client end of `conn` is closed (its process exited or gave up waiting)."""
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            return False  # open and silent: the client is still waiting for its answer
        return conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class _RequestHandler(socketserver.BaseRequestHandler):
    server: ControlPlaneDaemon

    def handle(self) -> None:
        conn: socket.socket = self.request
        conn.settimeout(30.0)
        peer = get_peer_credentials(conn)
        while True:
            try:
                req = recv_line(conn)
            except BoardError as exc:
                conn.sendall(encode_message({"id": None, "ok": False, "error": exc.to_dict()}))
                return
            except OSError:
                return

            if req is None:
                return

            req_id = req.get("id")
            response = self.server.dispatch(req, peer, conn)
            response["id"] = req_id
            try:
                conn.sendall(encode_message(response))
            except OSError:
                return


class ControlPlaneDaemon(socketserver.ThreadingUnixStreamServer):
    """Multi-threaded UNIX socket daemon owning SQLite state and verifying peer credentials."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(
        self,
        config: BoardConfig,
        *,
        engine: ControlPlaneEngine | None = None,
        allowed_owner_uids: set[int] | None = None,
        janitor_interval_seconds: float = 15.0,
        reconcile_interval_seconds: float = 0.0,
        agents_may_confirm: bool | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.agents_may_confirm = (
            _is_scratch_board(self.config.home_dir) if agents_may_confirm is None else agents_may_confirm
        )
        self.allowed_owner_uids = (
            set(allowed_owner_uids) if allowed_owner_uids is not None else {os.getuid()}
        )
        self.janitor_interval_seconds = janitor_interval_seconds
        self.reconcile_interval_seconds = reconcile_interval_seconds
        self.started_at = utc_now_iso()
        self._stop_event = threading.Event()
        self._janitor_thread: threading.Thread | None = None
        self._reconciler_thread: threading.Thread | None = None
        self._challenge_lock = threading.Lock()
        self._owner_challenges: dict[str, dict[str, Any]] = {}

        if _is_socket_alive(self.config.socket_path):
            raise RuntimeError(f"Another daemon is already listening on {self.config.socket_path}")
        if self.config.socket_path.exists():
            self.config.socket_path.unlink()

        self.engine = engine if engine is not None else ControlPlaneEngine(self.config.db_path)
        self._owns_engine = engine is None

        super().__init__(str(self.config.socket_path), _RequestHandler)
        os.chmod(self.config.socket_path, self.config.socket_mode)
        self.config.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    def _issue_owner_challenge(self, action: str, meta: dict[str, Any], peer: PeerCredentials | None) -> dict[str, Any]:
        client_kind = str(meta.get("client_kind", ""))
        if client_kind != "cli_owner_tty" or peer is None or peer.uid not in self.allowed_owner_uids:
            raise PermissionDeniedError(
                "Owner TTY challenge is restricted to interactive Owner CLI sessions.",
                code="OWNER_TTY_REQUIRED",
            )
        if peer_is_sandboxed(peer):
            raise PermissionDeniedError(
                "Caller is inside a sandbox or container, where any program can open a terminal of its own. "
                "Confirm as the Owner from a terminal outside it.",
                code="OWNER_TTY_REQUIRED",
            )
        if agent := ControlPlaneDaemon._agent_above(self, peer):
            raise PermissionDeniedError(
                f"This terminal was started by an AI agent program ({agent}), so it cannot confirm as the Owner. "
                "Run the command in a terminal you opened yourself.",
                code="OWNER_TTY_REQUIRED",
            )
        if not verify_peer_interactive_tty(peer):
            raise PermissionDeniedError(
                "Caller is not attached to a real interactive TTY "
                "(stdin and stdout must be a terminal: /proc/<pid>/fd on Linux, ps + lsof on macOS).",
                code="OWNER_TTY_REQUIRED",
            )
        now_mono = time.monotonic()
        challenge_id = secrets.token_hex(12)
        code = secrets.token_hex(2).upper()  # 4-char uppercase hex confirmation code
        with self._challenge_lock:
            # Prune expired challenges
            expired = [cid for cid, c in self._owner_challenges.items() if c["expires_mono"] <= now_mono]
            for cid in expired:
                del self._owner_challenges[cid]
            self._owner_challenges[challenge_id] = {
                "code": code,
                "pid": peer.pid,
                "uid": peer.uid,
                "action": action,
                "expires_mono": now_mono + 60.0,
            }
        return {"challenge_id": challenge_id, "code": code, "expires_in_seconds": 60}

    def _agent_above(self, peer: PeerCredentials | None) -> str | None:
        """The agent program that started the caller, unless this is a scratch board."""
        return None if getattr(self, "agents_may_confirm", False) else peer_agent_program(peer)

    def _why_no_probes(self, peer: PeerCredentials | None) -> str | None:
        """Health probes run here, as the user. Only somebody who could run them alone may set them off."""
        if peer is None or peer.uid not in self.allowed_owner_uids:
            return "the caller is not the Owner's user"
        if peer_is_sandboxed(peer):
            return "the caller is inside a sandbox"
        agent = self._agent_above(peer)
        return f"the caller was started by an AI agent program ({agent})" if agent else None

    def _compute_verified_owner_tty(self, meta: dict[str, Any], peer: PeerCredentials | None) -> bool:
        """Independently verify Owner TTY eligibility: kernel peer credentials (SO_PEERCRED on Linux,
        LOCAL_PEERCRED + LOCAL_PEERPID on macOS) + a real interactive TTY + the server challenge."""
        client_kind = str(meta.get("client_kind", ""))
        if client_kind == "mcp":
            return False
        if client_kind != "cli_owner_tty" or not bool(meta.get("claim_owner_tty", False)):
            return False
        if peer is None or peer.uid not in self.allowed_owner_uids:
            return False
        if ControlPlaneDaemon._agent_above(self, peer) or not verify_peer_interactive_tty(peer):
            return False

        challenge_id = str(meta.get("owner_challenge_id", "")).strip()
        provided_code = str(meta.get("owner_challenge_code", "")).strip().upper()
        if not challenge_id or not provided_code:
            return False

        now_mono = time.monotonic()
        with self._challenge_lock:
            entry = self._owner_challenges.pop(challenge_id, None)
        if entry is None:
            return False
        if entry["expires_mono"] <= now_mono:
            return False
        if entry["pid"] != peer.pid or entry["uid"] != peer.uid:
            return False
        return secrets.compare_digest(provided_code, entry["code"])

    def dispatch(
        self, req: dict[str, Any], peer: PeerCredentials | None, conn: socket.socket | None = None
    ) -> dict[str, Any]:
        method = req.get("method")
        params = req.get("params") or {}
        meta = req.get("meta") or {}

        if not isinstance(method, str) or not method:
            return {
                "ok": False,
                "error": ValidationError("Request 'method' must be a non-empty string.").to_dict(),
            }
        if not isinstance(params, dict):
            return {
                "ok": False,
                "error": ValidationError("Request 'params' must be an object.").to_dict(),
            }
        if not isinstance(meta, dict):
            meta = {}

        # Always strip untrusted owner_tty from client params; only daemon may set it
        safe_params = {k: v for k, v in params.items()
                       if k not in ("owner_tty", "caller_pid", "cancel_check", "health_skipped")}

        try:
            if not (method == "daemon_shutdown" and self.agents_may_confirm):
                _refuse_from_sandbox(method, safe_params, peer)
            if method == "ping":
                return {
                    "ok": True,
                    "result": {
                        "pong": True,
                        "version": __version__,
                        "pid": os.getpid(),
                        "uid": os.getuid(),
                        "started_at": self.started_at,
                        "db_path": str(self.config.db_path),
                        "socket_path": str(self.config.socket_path),
                        "queue_waiters": self.engine.queue_waiters(),
                        "peer": (
                            {"pid": peer.pid, "uid": peer.uid, "gid": peer.gid}
                            if peer is not None
                            else None
                        ),
                    },
                }

            if method == "daemon_shutdown":
                if peer is None or peer.uid not in self.allowed_owner_uids:
                    raise PermissionDeniedError("Only an authorized owner UID may shut down the daemon.")
                threading.Thread(target=self.shutdown, daemon=True).start()
                return {"ok": True, "result": {"shutting_down": True, "pid": os.getpid()}}

            if method == "request_owner_challenge":
                action = str(safe_params.get("action", "owner action")).strip() or "owner action"
                return {"ok": True, "result": self._issue_owner_challenge(action, meta, peer)}

            if method == "render_snapshots":
                return {"ok": True, "result": render_project_snapshots(self.engine, **safe_params)}

            if method in ("reconcile_project", "reconcile_all") and safe_params.get("run_health", True):
                if why := self._why_no_probes(peer):
                    safe_params.update(run_health=False, health_skipped=f"Health probes were not run: {why}.")

            if method == "reconcile_project":
                return {"ok": True, "result": reconcile_project(self.engine, **safe_params)}

            if method == "reconcile_all":
                return {"ok": True, "result": reconcile_all_projects(self.engine, **safe_params)}

            if method not in _ENGINE_METHODS:
                raise ValidationError(f"Unknown RPC method: {method!r}")

            if method in _OWNER_TTY_METHODS:
                safe_params["owner_tty"] = self._compute_verified_owner_tty(meta, peer)
            if method in _CALLER_PID_METHODS:
                safe_params["caller_pid"] = peer.pid if peer is not None else None
            if method == "queue_wait" and conn is not None:
                # A long-poll must not outlive its caller: never claim a ticket for a dead waiter.
                safe_params["cancel_check"] = lambda: _peer_hung_up(conn)

            fn = getattr(self.engine, method)
            result = fn(**safe_params)
            return {"ok": True, "result": result}
        except BoardError as exc:
            return {"ok": False, "error": exc.to_dict()}
        except TypeError as exc:
            return {"ok": False, "error": ValidationError(f"Invalid parameters for {method}: {exc}").to_dict()}
        except Exception as exc:
            return {
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"Unhandled daemon error in {method}: {exc}",
                },
            }

    def _janitor_loop(self) -> None:
        while not self._stop_event.wait(self.janitor_interval_seconds):
            try:
                self.engine.sweep_maintenance()
            except Exception as exc:
                sys.stderr.write(f"[nyx-board-daemon] janitor sweep error: {exc}\n")
                sys.stderr.flush()

    def _reconciler_loop(self) -> None:
        while not self._stop_event.wait(self.reconcile_interval_seconds):
            try:
                reconcile_all_projects(self.engine, fetch_remote=False, run_health=True, render_snapshots=True)
            except Exception as exc:
                sys.stderr.write(f"[nyx-board-daemon] reconciler sweep error: {exc}\n")
                sys.stderr.flush()

    def start_janitor(self) -> None:
        if self.janitor_interval_seconds > 0 and self._janitor_thread is None:
            self._janitor_thread = threading.Thread(
                target=self._janitor_loop, name="nyx-board-janitor", daemon=True
            )
            self._janitor_thread.start()
        if self.reconcile_interval_seconds > 0 and self._reconciler_thread is None:
            self._reconciler_thread = threading.Thread(
                target=self._reconciler_loop, name="nyx-board-reconciler", daemon=True
            )
            self._reconciler_thread.start()

    def server_close(self) -> None:
        self._stop_event.set()
        super().server_close()
        if self._owns_engine:
            try:
                self.engine.close()
            except Exception:
                pass
        try:
            if self.config.socket_path.exists():
                self.config.socket_path.unlink()
        except OSError:
            pass
        try:
            if self.config.pid_path.exists():
                self.config.pid_path.unlink()
        except OSError:
            pass


def serve_forever(
    config: BoardConfig,
    *,
    allowed_owner_uids: set[int] | None = None,
    janitor_interval_seconds: float = 15.0,
    reconcile_interval_seconds: float = 0.0,
) -> None:
    daemon = ControlPlaneDaemon(
        config,
        allowed_owner_uids=allowed_owner_uids,
        janitor_interval_seconds=janitor_interval_seconds,
        reconcile_interval_seconds=reconcile_interval_seconds,
    )
    daemon.start_janitor()

    def _handle_signal(signum: int, _frame: Any) -> None:
        threading.Thread(target=daemon.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        daemon.serve_forever(poll_interval=0.25)
    finally:
        daemon.server_close()


def _parse_owner_uids(values: list[str] | None) -> set[int] | None:
    raw_items: list[str] = list(values or [])
    env_uids = os.environ.get("NYX_BOARD_OWNER_UIDS", "").strip()
    if env_uids:
        raw_items.extend(part.strip() for part in env_uids.split(",") if part.strip())
    if not raw_items:
        return None
    return {int(v) for v in raw_items}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nyx-board-daemon",
        description="Run the Nyxus Control Board UNIX domain socket daemon.",
    )
    parser.add_argument("--home", help="Control-plane home directory (default ~/.nyxus/control)")
    parser.add_argument("--db", help="Path to SQLite board.db")
    parser.add_argument("--socket", help="Path to UNIX domain socket")
    parser.add_argument("--pid", help="Path to daemon PID file")
    parser.add_argument(
        "--socket-mode",
        help=f"Octal permissions for UNIX socket (default {oct(DEFAULT_SOCKET_MODE)})",
    )
    parser.add_argument(
        "--owner-uid",
        action="append",
        help="Authorized Owner UID for interactive TTY privileges (repeatable; Phase 2b ready)",
    )
    parser.add_argument(
        "--janitor-interval",
        type=float,
        default=15.0,
        help="Background maintenance sweep interval in seconds (default 15)",
    )
    parser.add_argument(
        "--reconcile-interval",
        type=float,
        default=0.0,
        help="Background self-reconciler interval in seconds (0 disables; e.g. 180 for 3m watcher)",
    )
    args = parser.parse_args(argv)

    if args.socket_mode:
        os.environ["NYX_BOARD_SOCKET_MODE"] = args.socket_mode

    cfg = resolve_config(
        home_dir=args.home,
        db_path=args.db,
        socket_path=args.socket,
        pid_path=args.pid,
    )
    owner_uids = _parse_owner_uids(args.owner_uid)

    try:
        serve_forever(
            cfg,
            allowed_owner_uids=owner_uids,
            janitor_interval_seconds=args.janitor_interval,
            reconcile_interval_seconds=args.reconcile_interval,
        )
        return 0
    except RuntimeError as exc:
        sys.stderr.write(f"nyx-board-daemon: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
