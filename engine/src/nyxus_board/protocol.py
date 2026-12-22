"""NDJSON wire protocol and kernel peer-credential / TTY verification over UNIX domain sockets.

Who is on the other end of the daemon socket is asked of the kernel, never of
the client:

  Linux   SO_PEERCRED gives (pid, uid, gid); /proc/<pid>/fd/{0,1} must be a
          real terminal device.
  macOS   LOCAL_PEERCRED (struct xucred) gives uid and gid, LOCAL_PEERPID the
          pid; `ps -o uid=,tty= -p <pid>` must show the same uid and a real
          controlling terminal (ttys003, not ??), and `lsof -a -p <pid> -d 0,1`
          must show fds 0 and 1 on real terminal devices: the same evidence the
          Linux check reads from /proc.

Anything else, or any answer that does not parse exactly, is "unknown", and
unknown never passes an Owner check.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable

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


# macOS <sys/un.h> / <sys/ucred.h>. Python exposes some of these on macOS
# builds; the numeric fallbacks are the values in the SDK headers.
SOL_LOCAL = getattr(socket, "SOL_LOCAL", 0)
LOCAL_PEERCRED = getattr(socket, "LOCAL_PEERCRED", 0x001)
LOCAL_PEERPID = getattr(socket, "LOCAL_PEERPID", 0x002)
XUCRED_VERSION = 0
XUCRED_NGROUPS = 16
# struct xucred { u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]; }
_XUCRED = struct.Struct(f"=IIhxx{XUCRED_NGROUPS}I")   # 76 bytes, the same on x86_64 and arm64


def _platform(platform: str | None) -> str:
    return platform if platform is not None else sys.platform


def get_peer_credentials(conn: socket.socket, *, platform: str | None = None) -> PeerCredentials | None:
    """Kernel-verified (pid, uid, gid) of the process on the other end, or None if the kernel will not say."""
    plat = _platform(platform)
    if plat.startswith("linux"):
        return _linux_peer_credentials(conn)
    if plat == "darwin":
        return _darwin_peer_credentials(conn)
    return None


def _linux_peer_credentials(conn: socket.socket) -> PeerCredentials | None:
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return None
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
        return PeerCredentials(pid=pid, uid=uid, gid=gid)
    except (OSError, struct.error, TypeError):
        return None


def _darwin_peer_credentials(conn: socket.socket) -> PeerCredentials | None:
    """LOCAL_PEERCRED (uid, effective gid) + LOCAL_PEERPID (pid). Malformed means None, never a guess."""
    try:
        raw = conn.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, _XUCRED.size)
    except (OSError, TypeError):
        return None
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < _XUCRED.size:
        return None
    try:
        fields = _XUCRED.unpack(bytes(raw[: _XUCRED.size]))
    except struct.error:
        return None
    version, uid, ngroups, groups = fields[0], fields[1], fields[2], fields[3:]
    if version != XUCRED_VERSION or not 1 <= ngroups <= XUCRED_NGROUPS:
        return None
    pid = 0
    try:
        got = conn.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
        if isinstance(got, (bytes, bytearray)):
            got = struct.unpack("=i", bytes(got[:4]))[0] if len(got) >= 4 else 0
        pid = int(got) if isinstance(got, int) and got > 0 else 0
    except (OSError, TypeError, struct.error):
        pid = 0           # uid is still known; with no pid no Owner TTY check can pass
    return PeerCredentials(pid=pid, uid=int(uid), gid=int(groups[0]))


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


Runner = Callable[[list[str]], "str | None"]


SYSTEM_TOOL_PATH = os.pathsep.join(("/bin", "/usr/bin", "/usr/sbin", "/sbin"))


def _run_tool(argv: list[str]) -> str | None:
    """stdout of a short, read-only system tool; None if it is missing, fails or hangs.

    Only the system's own copy is ever run (never one found on the caller's
    PATH, which an agent could shadow), so a missing tool fails closed.
    """
    exe = shutil.which(argv[0], path=SYSTEM_TOOL_PATH)
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, *argv[1:]], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, env={"PATH": SYSTEM_TOOL_PATH, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


_DARWIN_TTY = re.compile(r"(?:tty[A-Za-z0-9]{1,12}|console)")


def verify_peer_interactive_tty(
    peer: PeerCredentials | None, *, platform: str | None = None, run: Runner | None = None
) -> bool:
    """Is the peer process attached to a real interactive terminal? Linux: /proc; macOS: ps + lsof."""
    if peer is None or peer.pid <= 0:
        return False
    plat = _platform(platform)
    if plat == "darwin":
        return _darwin_peer_tty(peer, run or _run_tool)
    if not plat.startswith("linux"):
        return False
    try:
        stdin_target = os.readlink(f"/proc/{peer.pid}/fd/0")
        stdout_target = os.readlink(f"/proc/{peer.pid}/fd/1")
    except OSError:
        return False
    return _is_real_tty_path(stdin_target) and _is_real_tty_path(stdout_target)


def darwin_controlling_tty(pid: int, uid: int, run: Runner) -> str | None:
    """/dev/ttysNNN the process `pid` (owned by `uid`) has as its controlling terminal, else None.

    `ps -o uid=,tty= -p PID` must print exactly one line: the same uid the kernel
    reported for the socket peer (so a recycled pid cannot stand in for it) and a
    terminal name. "??" (no controlling terminal), "-", anything with a path
    separator or anything else that is not a plain tty name is refused.
    """
    out = run(["ps", "-o", "uid=,tty=", "-p", str(int(pid))])
    if out is None:
        return None
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) != 1:
        return None
    parts = lines[0].split()
    if len(parts) != 2 or not parts[0].isdigit() or int(parts[0]) != uid:
        return None
    name = parts[1]
    if not _DARWIN_TTY.fullmatch(name):
        return None
    dev = f"/dev/{name}"
    return dev if _is_real_tty_path(dev) else None


def _darwin_fd_targets(pid: int, run: Runner) -> dict[int, str] | None:
    """{0: '/dev/ttys003', 1: '/dev/ttys003'} from `lsof -a -p PID -d 0,1 -F fn` (the macOS /proc/<pid>/fd)."""
    out = run(["lsof", "-n", "-P", "-w", "-a", "-p", str(int(pid)), "-d", "0,1", "-F", "pfn"])
    if out is None:
        return None
    fds: dict[int, str] = {}
    cur_fd: int | None = None
    seen_pid = False
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            if seen_pid or val != str(int(pid)):
                return None         # another process in the answer: do not guess which is ours
            seen_pid = True
        elif tag == "f":
            cur_fd = int(val) if val in ("0", "1") else None
        elif tag == "n" and cur_fd is not None:
            if cur_fd in fds:
                return None
            fds[cur_fd] = val
            cur_fd = None
    return fds if seen_pid else None


def _darwin_peer_tty(peer: PeerCredentials, run: Runner) -> bool:
    if darwin_controlling_tty(peer.pid, peer.uid, run) is None:
        return False
    fds = _darwin_fd_targets(peer.pid, run)
    if not fds or set(fds) != {0, 1}:
        return False                 # lsof missing, or stdin/stdout not both visible: fail closed
    return _is_real_tty_path(fds[0]) and _is_real_tty_path(fds[1])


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
