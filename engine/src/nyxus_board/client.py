"""UNIX domain socket RPC client used by CLI, MCP server, hooks, and future TUI."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .config import BoardConfig, resolve_config
from .errors import TransportError
from .protocol import encode_message, error_from_payload, recv_line


class ControlPlaneClient:
    """Thin client talking to ControlPlaneDaemon over a UNIX domain socket."""

    def __init__(
        self,
        config: BoardConfig | None = None,
        *,
        client_kind: str = "cli",
        timeout_seconds: float = 15.0,
    ) -> None:
        self.config = config or resolve_config()
        self.client_kind = client_kind
        self.timeout_seconds = timeout_seconds

    def _raw_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        claim_owner_tty: bool = False,
        client_kind_override: str | None = None,
        owner_challenge_id: str | None = None,
        owner_challenge_code: str | None = None,
    ) -> Any:
        meta: dict[str, Any] = {
            "client_kind": client_kind_override or self.client_kind,
            "claim_owner_tty": bool(claim_owner_tty),
        }
        if owner_challenge_id is not None:
            meta["owner_challenge_id"] = owner_challenge_id
        if owner_challenge_code is not None:
            meta["owner_challenge_code"] = owner_challenge_code
        req = {
            "id": uuid.uuid4().hex[:12],
            "method": method,
            "params": params or {},
            "meta": meta,
        }
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout_seconds)
        try:
            sock.connect(str(self.config.socket_path))
            sock.sendall(encode_message(req))
            resp = recv_line(sock)
        finally:
            sock.close()

        if resp is None:
            raise TransportError("Daemon closed connection before sending a response.")
        if resp.get("ok"):
            return resp.get("result")
        err_payload = resp.get("error") or {}
        raise error_from_payload(err_payload)

    def is_daemon_running(self) -> bool:
        try:
            res = self._raw_call("ping")
            return bool(res and res.get("pong"))
        except OSError:
            return False
        except TransportError:
            return False

    def start_daemon(self, *, wait_seconds: float = 4.0) -> dict[str, Any]:
        """Launch a user-mode daemon detached in the background and wait until it answers ping."""
        if self.is_daemon_running():
            return self._raw_call("ping")

        self.config.ensure_dirs()
        log_path = self.config.home_dir / "daemon.log"
        env = os.environ.copy()
        pkg_src = str(Path(__file__).resolve().parent.parent)
        existing_pp = env.get("PYTHONPATH", "")
        if pkg_src not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{pkg_src}{os.pathsep}{existing_pp}" if existing_pp else pkg_src

        cmd = [
            sys.executable,
            "-m",
            "nyxus_board.daemon",
            "--home",
            str(self.config.home_dir),
            "--db",
            str(self.config.db_path),
            "--socket",
            str(self.config.socket_path),
            "--pid",
            str(self.config.pid_path),
        ]
        with log_path.open("ab") as log_file:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                env=env,
                start_new_session=True,
                close_fds=True,
            )

        deadline = time.monotonic() + wait_seconds
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = ""
                try:
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-500:]
                except OSError:
                    pass
                raise TransportError(
                    f"nyx-board-daemon exited early (code={proc.returncode}). Log tail:\n{tail}"
                )
            try:
                res = self._raw_call("ping")
                if res and res.get("pong"):
                    return res
            except OSError as exc:
                last_err = exc
            time.sleep(0.05)

        raise TransportError(
            f"Timed out waiting for nyx-board-daemon on {self.config.socket_path} ({last_err})."
        )

    def stop_daemon(self) -> dict[str, Any]:
        if not self.is_daemon_running():
            return {"running": False, "stopped": False}
        res = self._raw_call("daemon_shutdown")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not self.is_daemon_running():
                return {"running": False, "stopped": True, **res}
            time.sleep(0.05)
        return {"running": True, "stopped": False, **res}

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        claim_owner_tty: bool = False,
        client_kind_override: str | None = None,
        owner_challenge_id: str | None = None,
        owner_challenge_code: str | None = None,
    ) -> Any:
        try:
            return self._raw_call(
                method,
                params,
                claim_owner_tty=claim_owner_tty,
                client_kind_override=client_kind_override,
                owner_challenge_id=owner_challenge_id,
                owner_challenge_code=owner_challenge_code,
            )
        except OSError as exc:
            if not self.config.auto_start_daemon:
                raise TransportError(
                    f"Cannot connect to nyx-board-daemon at {self.config.socket_path}: {exc}. "
                    "Start it with `nyx-board daemon start`."
                ) from exc
            self.start_daemon()
            try:
                return self._raw_call(
                    method,
                    params,
                    claim_owner_tty=claim_owner_tty,
                    client_kind_override=client_kind_override,
                    owner_challenge_id=owner_challenge_id,
                    owner_challenge_code=owner_challenge_code,
                )
            except OSError as retry_exc:
                raise TransportError(
                    f"Failed communicating with nyx-board-daemon after startup: {retry_exc}"
                ) from retry_exc
