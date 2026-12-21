"""nyxus-agent-run: what runs inside an agent's window.

    nyxus-agent-run --role fable --project NAME --dir DIR --sandbox jail|host
                    [--profile claude] [--rw DIR]... [--kind claude] [--tmux SESSION] -- COMMAND ...

It writes the session down (so the board can show a green dot, find the
window again, and offer Resume), runs the command inside the jail or on
the host, records how it ended, and then leaves a shell open in the same
place so the window does not vanish with the agent's last words. For a
jailed agent that shell is jailed too: a window labelled JAIL never turns
into a host shell.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from .agents import ROOT, session_path, window_title
from .projects import path_locked as is_locked

JAIL = os.path.join(ROOT, "bin", "nyxus-agent-jail")
EMERALD, AMBER, DIM, BOLD, RESET = "\x1b[38;2;79;214;160m", "\x1b[38;2;232;168;76m", "\x1b[2m", "\x1b[1m", "\x1b[0m"


def _write(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f"{path}.tmp-{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass  # bookkeeping never stops an agent from starting


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    opt = {"role": "", "project": "", "dir": "", "sandbox": "jail", "profile": "none", "kind": "", "tmux": "", "rw": []}
    cmd: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            cmd = argv[i + 1:]
            break
        name = a[2:] if a.startswith("--") else ""
        if name in opt and i + 1 < len(argv):
            if name == "rw":
                opt["rw"].append(argv[i + 1])
            else:
                opt[name] = argv[i + 1]
            i += 2
            continue
        print(f"nyxus-agent-run: unknown option {a}", file=sys.stderr)
        return 2
    if not (opt["role"] and opt["project"] and opt["dir"] and cmd):
        print("nyxus-agent-run: --role, --project, --dir and a command are required", file=sys.stderr)
        return 2
    if opt["sandbox"] not in ("jail", "host"):
        print("nyxus-agent-run: --sandbox takes jail or host", file=sys.stderr)
        return 2
    if is_locked(opt["dir"]):
        print("nyxus-agent-run: that folder is a private locked path; no agent is started there", file=sys.stderr)
        return 3

    jailed = opt["sandbox"] == "jail"
    wrap = [JAIL, "--project", opt["dir"], "--profile", opt["profile"]]
    for d in opt["rw"]:
        wrap += ["--rw", d]
    wrap.append("--")
    full = wrap + cmd if jailed else cmd

    path = session_path(opt["project"], opt["role"])
    rec = {"project": opt["project"], "role": opt["role"], "dir": opt["dir"], "sandbox": opt["sandbox"],
           "profile": opt["profile"], "kind": opt["kind"], "argv": cmd, "title": window_title(opt["project"], opt["role"]),
           "pid": os.getpid(), "started": time.time(), "ended": None, "rc": None, "tmux": opt["tmux"]}
    _write(path, rec)

    tag = f"{EMERALD}[JAIL]{RESET} sees only this project" if jailed else f"{AMBER}[HOST]{RESET} runs on the real desktop"
    if opt["tmux"]:
        tag += f" · {DIM}survives logout (tmux){RESET}"
    print(f"{BOLD}NYXUS{RESET} · {opt['role']} in {opt['project']} · {tag}")
    print(f"{DIM}{opt['dir']}{RESET}\n", flush=True)
    try:
        rc = subprocess.call(full, cwd=None if jailed else opt["dir"])
    except OSError as e:
        print(f"nyxus-agent-run: could not start {cmd[0]}: {e}", file=sys.stderr)
        rc = 127
    except KeyboardInterrupt:
        rc = 130
    rec.update(ended=time.time(), rc=rc)
    _write(path, rec)

    where = "in the same jail" if jailed else "on the host"
    print(f"\n{DIM}— {opt['role']} ended (exit {rc}). This is a shell {where}; close the window when done. "
          f"Resume it from the board. —{RESET}", flush=True)
    shell = "/bin/bash"
    try:
        if jailed:
            os.execv(JAIL, [*wrap, shell])
        os.chdir(opt["dir"])
        user_shell = os.environ.get("SHELL") or shell
        os.execv(user_shell if os.access(user_shell, os.X_OK) else shell, [user_shell])
    except OSError as e:
        print(f"nyxus-agent-run: no shell: {e}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
