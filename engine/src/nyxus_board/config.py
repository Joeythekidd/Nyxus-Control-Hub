"""Runtime configuration and path resolution for nyxus-board."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HEAD_TTL_SECONDS = 20 * 60  # 20 minutes per house constitution
DEFAULT_TICKET_TTL_SECONDS = 60 * 60  # 60 minutes default worker ticket TTL
DEFAULT_UNLOCK_TTL_SECONDS = 30 * 60  # 30 minutes default owner unlock token TTL
DEFAULT_STALE_TICKET_SECONDS = 20 * 60  # 20 minutes without heartbeat -> stall alert
DEFAULT_SOCKET_MODE = 0o600


@dataclass(frozen=True)
class BoardConfig:
    home_dir: Path
    db_path: Path
    socket_path: Path
    pid_path: Path
    socket_mode: int = DEFAULT_SOCKET_MODE
    auto_start_daemon: bool = True

    def ensure_dirs(self) -> None:
        self.home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.pid_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)


def resolve_config(
    *,
    home_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    socket_path: str | Path | None = None,
    pid_path: str | Path | None = None,
    auto_start_daemon: bool | None = None,
) -> BoardConfig:
    """Resolve runtime paths from explicit arguments or NYX_BOARD_* env vars.

    ``NYX_BOARD_HOME`` is the canonical home override; ``NYXUS_BOARD_HOME`` is
    accepted as an alias when ``NYX_BOARD_HOME`` is unset.
    """
    env_home = os.environ.get("NYX_BOARD_HOME") or os.environ.get("NYXUS_BOARD_HOME")
    resolved_home = Path(
        home_dir if home_dir is not None else (env_home or Path.home() / ".nyxus" / "control")
    ).expanduser().resolve()

    env_db = os.environ.get("NYX_BOARD_DB")
    resolved_db = Path(
        db_path if db_path is not None else (env_db or resolved_home / "board.db")
    ).expanduser().resolve()

    env_sock = os.environ.get("NYX_BOARD_SOCKET")
    resolved_sock = Path(
        socket_path if socket_path is not None else (env_sock or resolved_home / "board.sock")
    ).expanduser().resolve()

    env_pid = os.environ.get("NYX_BOARD_PID")
    resolved_pid = Path(
        pid_path if pid_path is not None else (env_pid or resolved_sock.with_suffix(".pid"))
    ).expanduser().resolve()

    if auto_start_daemon is None:
        env_no_auto = os.environ.get("NYX_BOARD_NO_AUTOSTART", "").strip().lower()
        resolved_auto = env_no_auto not in {"1", "true", "yes", "on"}
    else:
        resolved_auto = auto_start_daemon

    mode_str = os.environ.get("NYX_BOARD_SOCKET_MODE", "").strip()
    socket_mode = int(mode_str, 8) if mode_str else DEFAULT_SOCKET_MODE

    return BoardConfig(
        home_dir=resolved_home,
        db_path=resolved_db,
        socket_path=resolved_sock,
        pid_path=resolved_pid,
        socket_mode=socket_mode,
        auto_start_daemon=resolved_auto,
    )


def default_machine_name() -> str:
    """Machine name recorded on new projects: ``$NYXUS_MACHINE``, else the hostname.

    Never hardcoded: a fresh install on any Linux or macOS box names itself.
    """
    env_name = os.environ.get("NYXUS_MACHINE", "").strip()
    if env_name:
        return env_name
    try:
        host = socket.gethostname().strip()
    except OSError:
        host = ""
    return host.split(".", 1)[0] if host else "localhost"
