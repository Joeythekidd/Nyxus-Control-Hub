"""The Projects Vault: what is in ~/Projects, and how each project is run.

A project is a folder directly inside the vault, or a project registered on
the nyxus-board that lives somewhere else (the OS itself, badged OS / HOST).

Three things are known about each one:

    governance   GOV / LIGHT / FREE if the board has it registered, LOCAL if not
    sandbox      jail (the default for everything in the vault) or host
    activity     pinned, last opened from here, last changed on disk

Scanning only ever lists the vault folder itself and stats its entries. A
folder whose path matches a configured private lock word (see
~/.config/nyxus-board-32/locked-words.list) is listed by name and nothing else:
it is never stat-ed, never entered, never given to git or gh, and no agent
can be launched in it.

The sandbox policy lives in ~/.config/nyxus-board-32/projects.json (0600):

    {"version": 1,
     "projects": {"~/Projects/some-tool": {"sandbox": "host",
                                           "run": "make dev"}}}

Only the Owner changes it (the S key on the board asks first, or by hand).
"""

from __future__ import annotations

import json
import os
import time

from . import privlocks

HOME = os.path.expanduser("~")
TIER_LABEL = {"governed": "GOV", "light": "LIGHT", "free": "FREE"}


def is_locked(path: str) -> bool:
    return privlocks.is_locked_text(str(path))


def resolve(path: str, limit: int = 40) -> tuple[str, bool]:
    """Where a path really leads, and whether that is locked.

    Like realpath, but it stops before it touches anything locked: every
    step is checked by name first, and a link is read (never followed) to
    learn where it points. A locked answer returns the path as given.
    """
    if is_locked(path):
        return path, True
    todo = [c for c in os.path.abspath(path).split(os.sep) if c][::-1]
    cur, hops = os.sep, 0
    while todo:
        c = todo.pop()
        if c == ".":
            continue
        if c == "..":
            cur = os.path.dirname(cur)
            continue
        nxt = os.path.join(cur, c)
        if is_locked(nxt):
            return path, True
        try:
            target = os.readlink(nxt)
        except OSError:              # not a link, or not there: either way nothing to follow
            cur = nxt
            continue
        hops += 1
        if hops > limit or is_locked(target):      # a loop is as unusable as a locked folder
            return path, True
        if target.startswith(os.sep):
            cur = os.sep
        todo.extend([x for x in target.split(os.sep) if x][::-1])
    return cur, False


def path_locked(path: str) -> bool:
    """is_locked, plus: does this path lead into a locked folder through a link?"""
    return resolve(str(path))[1] if path else False


def vault_root() -> str:
    return os.path.normpath(os.path.expanduser(os.environ.get("NYXUS_BOARD32_VAULT") or os.path.join(HOME, "Projects")))


def config_dir() -> str:
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "nyxus-board-32")


def state_dir() -> str:
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state"), "nyxus-board-32")


def runtime_dir() -> str:
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/nyxus-board-32-{os.getuid()}", "nyxus-board-32")


def policy_path() -> str:
    return os.environ.get("NYXUS_BOARD32_POLICY") or os.path.join(config_dir(), "projects.json")


def tilde(path: str) -> str:
    return "~" + path[len(HOME):] if path == HOME or path.startswith(HOME + os.sep) else path


def write_private(path: str, data: dict) -> None:
    """Write JSON so nobody else can read it, and never leave half a file."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class Policy:
    """Per-project sandbox policy. Missing means the default: jail."""

    def __init__(self, path: str | None = None):
        self.path = path or policy_path()
        self.data: dict = {}
        self._mtime = -1
        self.load()

    def load(self) -> bool:
        """Re-read if the file changed. Returns True if it did."""
        try:
            m = os.stat(self.path).st_mtime_ns
        except OSError:
            m = 0
        if m == self._mtime:
            return False
        self._mtime = m
        try:
            with open(self.path) as f:
                raw = json.load(f)
            projects = raw.get("projects") if isinstance(raw, dict) else None
        except (OSError, ValueError):
            projects = None
        self.data = {k: v for k, v in projects.items() if isinstance(k, str) and isinstance(v, dict)} \
            if isinstance(projects, dict) else {}
        return True

    def get(self, path: str) -> dict:
        return self.data.get(path) or {}

    def sandbox(self, path: str, in_vault: bool) -> str:
        """jail or host. Outside the vault there is nothing to jail to."""
        if not in_vault:
            return "host"
        return "host" if self.get(path).get("sandbox") == "host" else "jail"

    def set(self, path: str, **fields) -> None:
        self.load()
        entry = dict(self.get(path))
        for k, v in fields.items():
            if v is None:
                entry.pop(k, None)
            else:
                entry[k] = v
        if entry:
            self.data[path] = entry
        else:
            self.data.pop(path, None)
        write_private(self.path, {"version": 1, "projects": self.data})
        try:
            self._mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            self._mtime = -1


class Project:
    __slots__ = ("name", "path", "real", "in_vault", "locked", "board_id", "board_name", "tier", "gate",
                 "sandbox", "pinned", "opened", "active", "notes_dir", "run", "is_link")

    def __init__(self, name: str, path: str):
        self.name = name
        self.path = path
        self.real = path
        self.in_vault = True
        self.locked = is_locked(path)
        self.board_id: str | None = None
        self.board_name = ""
        self.tier = "LOCAL"
        self.gate = ""
        self.sandbox = "jail"
        self.pinned = False
        self.opened = 0.0
        self.active = 0.0
        self.notes_dir = ""
        self.run: str | None = None
        self.is_link = False

    @property
    def key(self) -> str:
        return self.path

    @property
    def os_host(self) -> bool:
        return not self.in_vault


def list_vault(root: str | None = None) -> list[Project]:
    """Every project folder in the vault, by name. Reads one folder: the vault."""
    root = root or vault_root()
    out: list[Project] = []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        return out
    for e in entries:
        if e.name.startswith("."):
            continue
        p = Project(e.name, os.path.join(root, e.name))
        if p.locked:
            # By name only. The entry type comes from the directory listing
            # itself; the folder is never stat-ed or resolved.
            try:
                if not (e.is_dir(follow_symlinks=False) or e.is_symlink()):
                    continue
            except OSError:
                continue
            out.append(p)
            continue
        try:
            p.is_link = e.is_symlink()
            if p.is_link:
                # Read the link before following it: an innocent name that
                # points into a locked folder is locked too, and stays untouched.
                p.real, locked = resolve(p.path)
                if locked:
                    p.locked, p.real = True, p.path
                    out.append(p)
                    continue
            if not e.is_dir():
                continue
            p.active = e.stat().st_mtime
        except OSError:
            continue
        out.append(p)
    return out


def merge(vault: list[Project], board_projects: list[dict], policy: Policy, memory: dict) -> list[Project]:
    """Vault folders + the board's registered projects + policy + pins, as one list."""
    by_real = {p.real: p for p in vault if not p.locked}
    out = list(vault)
    for b in board_projects or []:
        if not isinstance(b, dict) or not b.get("id"):
            continue
        repo = os.path.normpath(str(b.get("repo_path") or ""))
        if is_locked(repo):
            continue
        p = by_real.get(repo)
        if p is None and repo:
            try:
                p = by_real.get(os.path.realpath(repo))
            except OSError:
                p = None
        if p is None:
            # Registered, but not in the vault: an OS-level project.
            p = Project(str(b["id"]), repo or str(b["id"]))
            p.in_vault = False
            try:
                p.active = os.stat(repo).st_mtime if repo else 0.0
            except OSError:
                p.active = 0.0
            out.append(p)
            by_real[repo] = p
        p.board_id = str(b["id"])
        p.board_name = str(b.get("name") or "")
        p.tier = TIER_LABEL.get(str(b.get("tier") or "governed"), "GOV")
        p.gate = str(b.get("write_gate") or "")
        notes = str(b.get("state_dir") or "")
        p.notes_dir = "" if is_locked(notes) else notes
    for p in out:
        pol = policy.get(p.path)
        p.sandbox = policy.sandbox(p.path, p.in_vault)
        p.run = pol.get("run") if isinstance(pol.get("run"), str) else None
        m = memory.get(p.path) or {}
        p.pinned = bool(m.get("pinned"))
        try:
            p.opened = float(m.get("opened") or 0)
        except (TypeError, ValueError):
            p.opened = 0.0
    return out


def order(projects: list[Project], busy: dict[str, int] | None = None) -> list[Project]:
    """Pinned, then board-governed projects with work in flight, then most recent."""
    busy = busy or {}

    def key(p: Project):
        governed_active = bool(p.board_id) and busy.get(p.path, 0) > 0
        return (not p.pinned, not governed_active, not bool(p.board_id) if governed_active else False,
                -max(p.opened, 0.0), -p.active, p.name.lower())

    return sorted(projects, key=key)


def free_space(path: str) -> tuple[int, int] | None:
    """(free bytes, total bytes) of the filesystem a folder is on."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


def human_bytes(n: float) -> str:
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if n >= 10 or unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.0f}T"


def touch_opened(memory: dict, path: str) -> None:
    memory.setdefault(path, {})["opened"] = time.time()
