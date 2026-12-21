"""NDJSON wire protocol and Linux SO_PEERCRED / TTY verification over UNIX domain sockets."""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
from dataclasses import dataclass
from typing import Any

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
    TransportError,
    ValidationError,
)

MAX_MESSAGE_BYTES = 2 * 1024 * 1024  # 2 MiB ceiling per NDJSON line

ERROR_CLASS_BY_CODE: dict[str, type[BoardError]] = {
    "BOARD_ERROR": BoardError,
    "NOT_FOUND": NotFoundError,
    "CONFLICT": ConflictError,
    "VALIDATION_ERROR": ValidationError,
    "UNKNOWN_MODEL_TIER": ValidationError,
    "PERMISSION_DENIED": PermissionDeniedError,
    "OWNER_TTY_REQUIRED": OwnerTTYRequiredError,
    "HEAD_LEASE_ERROR": HeadLeaseError,
    "INVALID_STATE_TRANSITION": StateTransitionError,
    "GATE_VIOLATION": GateViolationError,
    "LOCK_VIOLATION": LockViolationError,
    "DELETION_BLOCKED": DeletionBlockedError,
    "STRIKE_LOCKOUT": StrikeLockoutError,
    "SPECIALIST_VIOLATION": SpecialistViolationError,
    "STDERR_SUPPRESSED": StderrSuppressionError,
    "TRANSPORT_ERROR": TransportError,
    "DEPENDENCY_ERROR": DependencyError,
    "DEPENDENCY_CYCLE": DependencyError,
    "TASK_STAGED": TaskStagedError,
    "LANE_PAUSED": LanePausedError,
}


@dataclass(frozen=True)
class PeerCredentials:
    pid: int
    uid: int
    gid: int


def get_peer_credentials(conn: socket.socket) -> PeerCredentials | None:
    """Extract kernel-verified peer (pid, uid, gid) via Linux SO_PEERCRED."""
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
        return PeerCredentials(pid=pid, uid=uid, gid=gid)
    except OSError:
        return None


def _is_real_tty_path(target: str) -> bool:
    if not (
        target.startswith("/dev/pts/")
        or target.startswith("/dev/tty")
        or target == "/dev/console"
    ):
        return False
    try:
        st = os.stat(target)
        return stat.S_ISCHR(st.st_mode)
    except OSError:
        return False


def verify_peer_interactive_tty(peer: PeerCredentials | None) -> bool:
    """Verify via kernel /proc/<pid>/fd/{0,1} that the peer process is attached to an interactive TTY."""
    if peer is None or peer.pid <= 0:
        return False
    try:
        stdin_target = os.readlink(f"/proc/{peer.pid}/fd/0")
        stdout_target = os.readlink(f"/proc/{peer.pid}/fd/1")
    except OSError:
        return False
    return _is_real_tty_path(stdin_target) and _is_real_tty_path(stdout_target)


def encode_message(obj: dict[str, Any]) -> bytes:
    raw = (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise TransportError(f"Message exceeds maximum frame size ({MAX_MESSAGE_BYTES} bytes).")
    return raw


def recv_line(sock: socket.socket) -> dict[str, Any] | None:
    """Read a single newline-delimited JSON object from a socket."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            if not chunks:
                return None
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            chunks.append(chunk[:nl])
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_MESSAGE_BYTES:
            raise TransportError(f"Incoming message exceeds {MAX_MESSAGE_BYTES} bytes.")
    raw = b"".join(chunks).strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransportError(f"Malformed JSON frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TransportError("JSON frame must be an object.")
    return parsed


def error_from_payload(payload: dict[str, Any]) -> BoardError:
    code = str(payload.get("code", "BOARD_ERROR"))
    message = str(payload.get("message", "Unknown control-plane error"))
    details = payload.get("details")
    cls = ERROR_CLASS_BY_CODE.get(code, BoardError)
    return cls(message, code=code, details=details if isinstance(details, dict) else None)
