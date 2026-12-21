"""The Library: every project folder and every Claude artifact in one list.

Your project list, the way an editor keeps one: jump to any project, or
start a new one. Type to search, pick what to do with the highlighted
entry, press Enter. Pinned projects come first, then the ones opened from
here most recently; each project remembers the action last used on it.

    Projects    every folder in ~/Projects, every folder Claude Code has
                saved sessions for, and git repos sitting directly in ~
    Artifacts   the index written by  nyxus-board-32 --import-artifacts

Finding projects only ever lists and stats: nothing is opened for writing,
and a folder whose path matches a private lock word (configured in
~/.config/nyxus-board-32/locked-words.list) is listed by name alone, with
nothing inside it looked at and no agent action offered.

Whatever is launched is handed to the compositor (hyprctl dispatch exec),
so the new window belongs to the desktop, not to the board.

Optional settings, read from ~/.config/nyxus-board-32/library.json:

    {"roots": ["~/code"],                    more folders of projects
     "hide":  ["datasets", "~/Projects/x"],  names or paths to leave out
     "run":   {"helm": "npm run dev"}}       what Run means, by name or path
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

from . import panels, privlocks, theme as T
from .canvas import Canvas, View
from .term import Terminal
from .textutil import ago, clean, clock, fit, parse_ts

HOME = os.path.expanduser("~")
SEL_BG = T.mix(T.PLUM, T.OBSIDIAN, 0.30)
MIN_W, MIN_H = 100, 26    # for the picker on its own; inside the board the board's minimum applies

PROJECT_ACTIONS = ("terminal", "claude", "resume", "run", "files")
LABEL = {"terminal": "Terminal", "claude": "Claude", "resume": "Resume", "run": "Run", "files": "Files", "open": "Open"}
WHAT = {
    "terminal": "A new terminal in this folder.",
    "claude": "A new Claude Code session in this folder.",
    "resume": "Picks up the most recent Claude Code session here.",
    "run": "Runs the project, then leaves you at a prompt.",
    "files": "Opens the folder in the file manager.",
    "open": "Opens the artifact in your browser.",
}


# ── where things live ────────────────────────────────────────────────
def config_path() -> str:
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
                        "nyxus-board-32", "library.json")


def artifacts_path() -> str:
    return os.environ.get("NYXUS_BOARD32_ARTIFACTS") or os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"), "nyxus-board-32", "artifacts.json")


def state_path() -> str | None:
    """Where pins and recents are kept. A dry run keeps them in memory only."""
    over = os.environ.get("NYXUS_BOARD32_LIBRARY_STATE")
    if over:
        return over
    if os.environ.get("NYXUS_BOARD32_DRYRUN"):
        return None
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"),
                        "nyxus-board-32", "library-state.json")


def load_state() -> dict:
    """path → {"opened": epoch, "pinned": bool, "action": name}"""
    path = state_path()
    if not path:
        return {}
    try:
        with open(path) as f:
            raw = json.load(f).get("projects")
    except (OSError, ValueError, AttributeError):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(raw, dict) else {}


def save_state(state: dict) -> None:
    path = state_path()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"projects": state}, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass  # remembering is a convenience; never let it stop an open


def tilde(path: str) -> str:
    return "~" + path[len(HOME):] if path == HOME or path.startswith(HOME + os.sep) else path


def _expand(p: str) -> str:
    return os.path.normpath(os.path.expanduser(str(p)))


def _load_config() -> dict:
    cfg = {"roots": [], "hide": set(), "run": {}}
    try:
        with open(config_path()) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("roots"), list):
        cfg["roots"] = [_expand(r) for r in raw["roots"] if isinstance(r, str)]
    if isinstance(raw.get("hide"), list):
        for h in raw["hide"]:
            if isinstance(h, str):
                cfg["hide"].update((h, _expand(h)))
    if isinstance(raw.get("run"), dict):
        for k, v in raw["run"].items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                cfg["run"][k] = v.strip()
                cfg["run"][_expand(k)] = v.strip()
    return cfg


# ── projects ─────────────────────────────────────────────────────────
class Project:
    __slots__ = ("name", "path", "source", "locked", "kinds", "branch", "active", "sessions", "last_session", "run", "hay")

    def __init__(self, name: str, path: str, source: str):
        self.name = clean(name, 80) or "?"
        self.path = path
        self.source = source
        self.locked = privlocks.is_locked_path(path)
        self.kinds: list[str] = []
        self.branch = ""
        self.active = 0.0
        self.sessions = 0
        self.last_session = 0.0
        self.run: str | None = None
        self.hay = ""


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _head(path: str, limit: int = 4096) -> str:
    try:
        with open(path, errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def _session_cwd(path: str) -> str | None:
    """The folder a saved Claude Code session was started in."""
    try:
        with open(path, errors="replace") as f:
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if isinstance(o, dict) and isinstance(o.get("cwd"), str) and o["cwd"]:
                    return o["cwd"]
    except OSError:
        pass
    return None


def _claude_sessions(cache: dict) -> dict[str, tuple[int, float]]:
    """folder → (saved sessions, time of the newest), from Claude Code's own records."""
    base = os.environ.get("NYXUS_BOARD32_CLAUDE_PROJECTS") or os.path.join(HOME, ".claude", "projects")
    out: dict[str, tuple[int, float]] = {}
    try:
        dirs = [e for e in os.scandir(base) if e.is_dir()]
    except OSError:
        return out
    for d in dirs:
        n, newest, newest_m = 0, "", 0.0
        try:
            for f in os.scandir(d.path):
                if f.name.endswith(".jsonl") and f.is_file():
                    n += 1
                    m = f.stat().st_mtime
                    if m > newest_m:
                        newest, newest_m = f.path, m
        except OSError:
            continue
        if not n:
            continue
        key = (newest, newest_m)
        if key not in cache:
            cache[key] = _session_cwd(newest)
        cwd = cache[key]
        if not cwd:
            continue
        cwd = os.path.normpath(cwd)
        have = out.get(cwd, (0, 0.0))
        out[cwd] = (have[0] + n, max(have[1], newest_m))
    return out


def _probe(p: Project, run_over: dict) -> None:
    """Fill in what a project is, from a handful of stats and two small reads."""
    d = p.path
    j = os.path.join

    def has(*names: str) -> bool:
        return any(os.path.exists(j(d, n)) for n in names)

    pkg, cargo = has("package.json"), has("Cargo.toml")
    make = has("Makefile", "makefile")
    compose = has("docker-compose.yml", "docker-compose.yaml", "compose.yaml", "compose.yml")
    for flag, kind in ((pkg, "npm"), (cargo, "cargo"), (has("pyproject.toml", "setup.py"), "python"),
                       (make, "make"), (compose, "compose"), (os.path.isdir(j(d, "bin")), "bin")):
        if flag:
            p.kinds.append(kind)

    gitdir = j(d, ".git")
    if os.path.isfile(gitdir):  # a worktree: .git is a pointer to the real directory
        ref = _head(gitdir, 1024).strip()
        gitdir = os.path.normpath(j(d, ref[7:].strip())) if ref.startswith("gitdir:") else ""
    elif not os.path.isdir(gitdir):
        gitdir = ""
    stamps = [_mtime(d), p.last_session]
    if gitdir:
        head = _head(j(gitdir, "HEAD"), 256).strip()
        p.branch = clean(head[16:] if head.startswith("ref: refs/heads/") else head[:7], 60)
        stamps += [_mtime(j(gitdir, "index")), _mtime(j(gitdir, "logs", "HEAD"))]
    p.active = max(stamps)

    over = run_over.get(p.path) or run_over.get(p.name)
    own = j(d, "bin", os.path.basename(d))
    if over:
        p.run = over
    elif os.path.isfile(own) and os.access(own, os.X_OK):
        p.run = "./bin/" + shlex.quote(os.path.basename(d))
    elif pkg:
        try:
            with open(j(d, "package.json"), errors="replace") as f:
                scripts = json.loads(f.read(1 << 20)).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict):
            p.run = "npm run dev" if "dev" in scripts else "npm start" if "start" in scripts else None
    if p.run is None and not over:
        if cargo:
            p.run = "cargo run"
        elif make and any(ln.startswith("run:") for ln in _head(j(d, "Makefile"), 1 << 18).splitlines()):
            p.run = "make run"
        elif compose:
            p.run = "docker compose up"


def _roots(cfg: dict) -> tuple[list[str], bool]:
    """The folders of projects, and whether a test has replaced them."""
    env_roots = os.environ.get("NYXUS_BOARD32_LIBRARY_ROOTS")
    if env_roots:
        return [_expand(r) for r in env_roots.split(os.pathsep) if r], True
    return [os.path.join(HOME, "Projects"), *cfg["roots"]], False


def new_root() -> str:
    """Where a new project is made: the first folder of projects (~/Projects)."""
    return _roots({"roots": []})[0][0]


def scan(cache: dict | None = None) -> list[Project]:
    """Every project folder there is, most recently active first."""
    cache = {} if cache is None else cache
    cfg = _load_config()
    roots, env_roots = _roots(cfg)
    found: dict[str, Project] = {}

    def add(name: str, path: str, source: str) -> None:
        path = os.path.normpath(path)
        if path in found or name in cfg["hide"] or path in cfg["hide"]:
            return
        found[path] = Project(name, path, source)

    for root in roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
        except OSError:
            continue
        for e in entries:
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir():
                    add(e.name, e.path, tilde(root))
            except OSError:
                continue
    if not env_roots:
        try:
            for e in sorted(os.scandir(HOME), key=lambda e: e.name.lower()):
                if e.name.startswith(".") or privlocks.is_locked_text(e.name) or os.path.normpath(e.path) in roots:
                    continue
                try:
                    if e.is_dir() and os.path.exists(os.path.join(e.path, ".git")):
                        add(e.name, e.path, "~ (home folder)")
                except OSError:
                    continue
        except OSError:
            pass
    for cwd, (n, newest) in _claude_sessions(cache).items():
        if privlocks.is_locked_path(cwd):
            continue
        if cwd not in found:
            if not os.path.isdir(cwd):
                continue  # the folder is gone; nothing left to open
            add("Home folder" if cwd == HOME else os.path.basename(cwd) or cwd, cwd, "Claude sessions")
        p = found.get(cwd)
        if p is not None:
            p.sessions, p.last_session = n, newest

    for p in found.values():
        if not p.locked:
            try:
                _probe(p, cfg["run"])
            except OSError:
                pass
        p.hay = f"{p.name} {tilde(p.path)} {' '.join(p.kinds)} {p.branch}".lower()
    return sorted(found.values(), key=lambda p: (-p.active, p.name.lower()))


# ── artifacts ────────────────────────────────────────────────────────
class Artifact:
    __slots__ = ("title", "url", "updated", "kind", "hay")

    def __init__(self, title: str, url: str, updated: float, kind: str):
        self.title = title
        self.url = url
        self.updated = updated
        self.kind = kind
        self.hay = f"{title} {kind}".lower()


def import_artifacts(src: str) -> tuple[int, str]:
    """Turn the artifact list tool's raw JSON into the local index (private, 0600)."""
    with open(src) as f:
        raw = json.load(f)
    items = raw.get("artifacts") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError('expected {"artifacts": [...]} or a list')
    keep = []
    for a in items:
        if not isinstance(a, dict) or a.get("soft_deleted"):
            continue
        url = a.get("url")
        if not isinstance(url, str) or not url.startswith("https://") or any(c.isspace() for c in url):
            continue
        keep.append({
            "slug": str(a.get("slug") or ""),
            "title": clean(a.get("title"), 200) or "Untitled",
            "url": url,
            "updated_at": a.get("updated_at") if isinstance(a.get("updated_at"), str) else "",
            "kind": clean(a.get("type_title"), 20) or "Page",
        })
    dest = artifacts_path()
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    tmp = dest + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"imported": time.time(), "artifacts": keep}, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    return len(keep), dest


def load_artifacts() -> tuple[list[Artifact], float | None]:
    try:
        with open(artifacts_path()) as f:
            raw = json.load(f)
        items = raw["artifacts"]
        imported = float(raw.get("imported") or 0) or None
    except (OSError, ValueError, KeyError, TypeError):
        return [], None
    out = []
    for a in items if isinstance(items, list) else []:
        if not isinstance(a, dict):
            continue
        url = a.get("url")
        if not isinstance(url, str) or not url.startswith("https://") or any(c.isspace() for c in url):
            continue
        out.append(Artifact(clean(a.get("title"), 200) or "Untitled", url, parse_ts(a.get("updated_at")) or 0.0,
                            clean(a.get("kind"), 20) or "Page"))
    out.sort(key=lambda a: -a.updated)
    return out, imported


# ── launching ────────────────────────────────────────────────────────
def _which(name: str) -> str | None:
    path = os.pathsep.join([os.environ.get("PATH") or "", os.path.join(HOME, ".local", "bin"), "/usr/local/bin", "/usr/bin"])
    return shutil.which(name, path=path)


def _shell() -> str:
    sh = os.environ.get("SHELL") or ""
    return sh if os.path.isabs(sh) and os.access(sh, os.X_OK) else "/bin/bash"


def project_commands(p: Project) -> dict[str, str | None]:
    """The exact command line behind each action; None where it is not on offer."""
    ghostty, claude, opener, sh = _which("ghostty"), _which("claude"), _which("xdg-open"), _shell()

    def in_terminal(script: str | None = None) -> str | None:
        if not ghostty:
            return None
        cmd = [ghostty, f"--working-directory={p.path}"]
        if script:
            cmd += ["-e", sh, "-lc", f"{script}; exec {shlex.quote(sh)}"]
        return shlex.join(cmd)

    agent_ok = bool(claude) and not p.locked
    return {
        "terminal": in_terminal(),
        "claude": in_terminal(shlex.quote(claude)) if agent_ok else None,
        "resume": in_terminal(f"{shlex.quote(claude)} --continue") if agent_ok and p.sessions else None,
        "run": in_terminal(p.run) if p.run and not p.locked else None,
        "files": shlex.join([opener, p.path]) if opener else None,
    }


def why_not(p: Project, action: str) -> str:
    if p.locked and action in ("claude", "resume", "run"):
        return "locked folder"
    if action in ("claude", "resume") and not _which("claude"):
        return "claude not found"
    if action == "resume":
        return "no saved sessions here"
    if action == "run":
        return "nothing detected (set one in library.json)"
    return "not available"


def launch(cmd: str, desk: bool = False) -> str | None:
    """Hand a command line to the compositor. Returns an error message, or None."""
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    if dry:
        try:
            with open(dry, "a") as f:
                f.write(cmd + "\n")
        except OSError as e:
            return str(e)
        return None
    rule = (os.environ.get("NYXUS_BOARD32_LAUNCH_RULE") or "").strip()
    try:
        if desk:
            # The parked board is a pull-down over the real workspace: put
            # it away first, so the new window opens where the work is.
            from . import launcher
            launcher.hide_desk()
        hyprctl = _which("hyprctl")
        if hyprctl:
            p = subprocess.run([hyprctl, "dispatch", "exec", f"{rule} {cmd}".strip()],
                               capture_output=True, text=True, timeout=5)
            if p.returncode != 0 or "ok" not in p.stdout.lower():
                return clean((p.stderr or p.stdout).strip() or "hyprctl refused", 120)
        else:
            subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        return clean(str(e), 120)
    return None


# ── the picker ───────────────────────────────────────────────────────
def when(ts: float, now: float) -> str:
    if not ts:
        return "—"
    d = now - ts
    if 0 <= d < 86400:
        return ago(d) + " ago"
    lt = time.localtime(ts)
    s = time.strftime("%b ", lt) + str(lt.tm_mday)
    return s if lt.tm_year == time.localtime(now).tm_year else f"{s} {lt.tm_year}"


def wrap(s: str, w: int, max_lines: int) -> list[str]:
    """Greedy wrap on spaces; a word longer than the line is cut to fit."""
    if w <= 0 or max_lines <= 0:
        return []
    lines, cur = [], ""
    for word in s.split(" "):
        while len(word) > w:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(word[:w])
            word = word[w:]
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= w:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = fit(lines[-1] + "…", w) if len(lines[-1]) < w else lines[-1][:w - 1] + "…"
    return lines


def _typed(k: str) -> bool:
    """A key that belongs in the search box: one column wide, printable."""
    return len(k) == 1 and (k == " " or (k.isprintable() and (ord(k) < 127 or clean(k) == k)))


class _New:
    """The "+ New project" row at the top of the project list."""
    hay = ""


NEW = _New()
_NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def name_problem(name: str, root: str) -> str | None:
    """Why this cannot be the name of a new project, or None if it can."""
    if not name:
        return "Type a name for the new project."
    if not _NAME_OK.match(name):
        return "Start with a letter or digit. Letters, digits, dash, underscore and dot only."
    if privlocks.is_locked_text(name):
        return "Names matching a private lock are reserved."
    try:
        names = os.listdir(root)
    except OSError:
        return f"{tilde(root)} is not there to create it in."
    for n in names:
        if n.lower() == name.lower():
            return f"That name is taken: {tilde(os.path.join(root, n))}"
    return None


def create_project(path: str) -> str | None:
    """One empty folder: mkdir and nothing else. Returns an error message, or None."""
    dry = os.environ.get("NYXUS_BOARD32_DRYRUN")
    try:
        if dry:
            with open(dry, "a") as f:
                f.write(f"mkdir {shlex.quote(path)}\n")
        else:
            os.mkdir(path)   # fails rather than touch anything that is already there
    except OSError as e:
        return clean(str(e), 120)
    return None


class Library:
    TABS = ("projects", "artifacts")

    def __init__(self, desk: bool = False):
        self.desk = desk
        self.tab = 0
        self.state = [{"filter": "", "sel": 0, "top": 0}, {"filter": "", "sel": 0, "top": 0}]
        self.projects: list[Project] = []
        self.artifacts: list[Artifact] = []
        self.imported: float | None = None
        self.memory: dict = load_state()   # per project: opened, pinned, action
        self.choice: tuple[str, str] | None = None   # (entry, action) picked with ← → but not yet used
        self.naming: str | None = None     # the name being typed for a new project
        self.scanned = 0.0
        self.scan_ms = 0.0
        self.note = ""
        self.note_bad = False
        self.note_until = 0.0
        self.dirty = True
        self._rows = 10
        self._cache: dict = {}
        self._cmds: tuple[str, dict] | None = None

    # ── data ─────────────────────────────────────────────────────────
    def _order(self) -> None:
        """Pinned first, then what was opened from here most recently, then by activity."""
        mem = self.memory

        def key(p: Project):
            m = mem.get(p.path) or {}
            return (not m.get("pinned"), -float(m.get("opened") or 0), -p.active, p.name.lower())

        self.projects.sort(key=key)

    def _home(self, tab: int) -> None:
        """Top of a list. In an unfiltered project list that is the first project, under the New row."""
        st = self.state[tab]
        st["top"] = 0
        st["sel"] = 1 if tab == 0 and not st["filter"] and self.projects else 0

    def rescan(self) -> None:
        t0 = time.perf_counter()
        if state_path():
            self.memory = load_state()
        self.projects = scan(self._cache)
        self._order()
        self.artifacts, self.imported = load_artifacts()
        self.scan_ms = (time.perf_counter() - t0) * 1000
        self.scanned = time.monotonic()
        self._cmds = None
        self._home(0)
        self._home(1)
        self.dirty = True

    def open(self) -> None:
        """Every opening starts clean: no half-typed search or name left from last time."""
        self.naming = None
        self.choice = None
        self.note = ""
        for tab in (0, 1):
            self.state[tab]["filter"] = ""
            self._home(tab)
        if not self.scanned or time.monotonic() - self.scanned > 20:
            self.rescan()
        self.dirty = True

    def _say(self, msg: str, bad: bool = False) -> None:
        self.note, self.note_bad, self.note_until = msg, bad, time.monotonic() + 8
        self.dirty = True

    def items(self) -> list:
        words = self.state[self.tab]["filter"].lower().split()
        if self.tab == 1:
            return [a for a in self.artifacts if all(w in a.hay for w in words)] if words else self.artifacts
        if words:
            return [p for p in self.projects if all(w in p.hay for w in words)]
        return [NEW, *self.projects]

    def current(self):
        items = self.items()
        st = self.state[self.tab]
        st["sel"] = max(0, min(st["sel"], len(items) - 1))
        return items[st["sel"]] if items else None

    def _select(self, item) -> None:
        items = self.items()
        if item in items:
            self.state[self.tab]["sel"] = items.index(item)

    @staticmethod
    def _key(item) -> str:
        return "new" if item is NEW else item.url if isinstance(item, Artifact) else item.path

    def _draft(self) -> Project:
        """The project a typed name would create."""
        root = new_root()
        name = self.naming or "name"
        return Project(name, os.path.join(root, name), tilde(root))

    def commands(self, item) -> dict[str, str | None]:
        if isinstance(item, Artifact):
            opener = _which("xdg-open")
            return {"open": shlex.join([opener, item.url]) if opener else None}
        if item is NEW:
            cmds = project_commands(self._draft())
            return {"terminal": cmds["terminal"], "claude": cmds["claude"]}
        if self._cmds is None or self._cmds[0] != item.path:
            self._cmds = (item.path, project_commands(item))
        return self._cmds[1]

    def action(self, item) -> str | None:
        """The highlighted action: just picked, else last used on this entry, else the first on offer."""
        cmds = self.commands(item)
        key = self._key(item)
        if self.choice and self.choice[0] == key and cmds.get(self.choice[1]):
            return self.choice[1]
        used = (self.memory.get(key) or {}).get("action")
        if used and cmds.get(used):
            return used
        return next((a for a, c in cmds.items() if c), None)

    def _remember(self, path: str, **fields) -> None:
        self.memory.setdefault(path, {}).update(fields)
        save_state(self.memory)

    # ── keys ─────────────────────────────────────────────────────────
    def _set_filter(self, text: str) -> None:
        st = self.state[self.tab]
        st["filter"] = text
        self._home(self.tab)

    def handle(self, keys: list[str]) -> str:
        """Feed it the keys of one read. Returns "close", "launched" or ""."""
        # Text arriving in one burst with a newline in it is a paste, not
        # a person pressing Enter: it may fill the box, never launch.
        pasted = len(keys) > 1 and any(_typed(k) for k in keys)
        self.dirty = True
        self.note = ""   # whatever was said belonged to the previous key
        event = ""
        for k in keys:
            if self.naming is not None:
                if self._naming_key(k, pasted):
                    event = "launched"
                continue
            st = self.state[self.tab]
            n = len(self.items())
            if k in ("\r", "\n"):
                if not pasted and self._activate():
                    event = "launched"
            elif k == "\x1b":
                if st["filter"]:
                    self._set_filter("")
                else:
                    return "close"
            elif k == "up":
                st["sel"] = max(0, st["sel"] - 1)
            elif k == "down":
                st["sel"] = min(max(0, n - 1), st["sel"] + 1)
            elif k == "pgup":
                st["sel"] = max(0, st["sel"] - max(1, self._rows - 1))
            elif k == "pgdn":
                st["sel"] = min(max(0, n - 1), st["sel"] + max(1, self._rows - 1))
            elif k == "home":
                st["sel"] = 0
            elif k == "end":
                st["sel"] = max(0, n - 1)
            elif k in ("left", "right"):
                self._step_action(-1 if k == "left" else 1)
            elif k == "\t":
                self.tab = 1 - self.tab
            elif k in ("\x7f", "\x08"):
                if st["filter"]:
                    self._set_filter(st["filter"][:-1])
            elif k == "\x15":
                self._set_filter("")
            elif k in ("f5", "\x12"):
                self.rescan()
                self._say(f"Rescanned: {len(self.projects)} projects, {len(self.artifacts)} artifacts.")
            elif k == "\x10":
                self._toggle_pin()
            elif k == "\x0e":
                self._start_new()
            elif _typed(k) and len(st["filter"]) < 48:
                self._set_filter(st["filter"] + k)
        return event

    def _naming_key(self, k: str, pasted: bool) -> bool:
        """One key while a new project is being named. True once it has been created and opened."""
        if k in ("\r", "\n"):
            return (not pasted) and self._create()
        if k == "\x1b":
            self.naming = None
        elif k in ("\x7f", "\x08"):
            self.naming = self.naming[:-1]
        elif k == "\x15":
            self.naming = ""
        elif k in ("left", "right"):
            self._step_action(-1 if k == "left" else 1)
        elif len(k) == 1 and k.isascii() and (k.isalnum() or k in "._-") and len(self.naming) < 64:
            self.naming += k
        return False

    def _step_action(self, step: int) -> None:
        item = self.current()
        if item is None:
            return
        avail = [a for a, c in self.commands(item).items() if c]
        cur = self.action(item)
        if cur in avail and len(avail) > 1:
            self.choice = (self._key(item), avail[(avail.index(cur) + step) % len(avail)])

    def _toggle_pin(self) -> None:
        item = self.current()
        if not isinstance(item, Project):
            return
        pinned = not (self.memory.get(item.path) or {}).get("pinned")
        self._remember(item.path, pinned=pinned)
        self._order()
        self._select(item)
        self._say(f"{'Pinned' if pinned else 'Unpinned'}  {item.name}")

    def _start_new(self) -> None:
        self.tab = 0
        self.state[0].update(filter="", sel=0, top=0)
        self.naming = ""

    def _activate(self) -> bool:
        item = self.current()
        if item is None:
            return False
        if item is NEW:
            self._start_new()
            return False
        act = self.action(item)
        cmd = self.commands(item).get(act) if act else None
        if not cmd:
            self._say("Nothing to open here.", bad=True)
            return False
        err = launch(cmd, self.desk)
        name = item.title if isinstance(item, Artifact) else item.name
        if err:
            self._say(f"Could not open {name}: {err}", bad=True)
            return False
        if isinstance(item, Project):
            self._remember(item.path, opened=time.time(), action=act)
            self._order()
            self._select(item)
        self._say(f"Opened  {LABEL[act]} · {name}")
        return True

    def _create(self) -> bool:
        root = new_root()
        name = self.naming or ""
        problem = name_problem(name, root)
        if problem:
            self._say(problem, bad=True)
            return False
        draft = self._draft()
        cmds = self.commands(NEW)
        act = self.action(NEW)
        cmd = cmds.get(act) if act else None
        if not cmd:
            self._say("No terminal found to open it in.", bad=True)
            return False
        err = create_project(draft.path)
        if err:
            self._say(f"Could not create {tilde(draft.path)}: {err}", bad=True)
            return False
        err = launch(cmd, self.desk)
        self._remember(draft.path, opened=time.time(), action=act)
        self.naming = None
        self.choice = None
        self.rescan()
        made = next((p for p in self.projects if p.path == draft.path), None)
        if made is not None:
            self._select(made)
        if err:
            self._say(f"Created {tilde(draft.path)}, but could not open it: {err}", bad=True)
            return False
        self._say(f"Created {tilde(draft.path)} · opened {LABEL[act]}")
        return True

    # ── drawing ──────────────────────────────────────────────────────
    def draw(self, c: View, x: int, y: int, w: int, h: int, now: float) -> None:
        self.dirty = False
        c.fill(x, y, w, h, T.OBSIDIAN)
        right_w = max(48, min(64, int(w * 0.38)))
        left_w = w - 3 - right_w
        items = self.items()
        st = self.state[self.tab]
        st["sel"] = max(0, min(st["sel"], len(items) - 1))
        item = items[st["sel"]] if items else None
        total = len(self.projects if self.tab == 0 else self.artifacts)
        if not items:
            pos = "no matches" if st["filter"] else ""
        elif item is NEW:
            pos = "new"
        elif st["filter"]:
            pos = f"{st['sel'] + 1} / {len(items)} of {total}"
        else:
            pos = f"{st['sel'] + (0 if self.tab == 0 else 1)} / {total}"
        v = panels.panel(c, x + 1, y, left_w, h, "LIBRARY", pos, T.MUTED)
        self._draw_list(v, items, st, now)
        title = "ARTIFACT" if self.tab else "NEW PROJECT" if item is NEW else "PROJECT"
        d = panels.panel(c, x + 2 + left_w, y, right_w, h, title)
        if isinstance(item, Artifact):
            self._draw_artifact(d, item, now)
        elif item is NEW:
            self._draw_new(d)
        elif item is not None:
            self._draw_project(d, item, now)
        else:
            d.text(0, 1, "Nothing selected.", T.FAINT)
        if self.note and time.monotonic() < self.note_until and d.h >= 3:
            for i, ln in enumerate(wrap(self.note, d.w, 2)[::-1]):
                d.text(0, d.h - 1 - i, ln, T.ROSE if self.note_bad else T.WHITE)

    def _draw_list(self, v: View, items: list, st: dict, now: float) -> None:
        if v.w < 20 or v.h < 5:
            return
        # Tabs.
        x = 0
        for i, (name, n) in enumerate((("PROJECTS", len(self.projects)), ("ARTIFACTS", len(self.artifacts)))):
            label = f" {name} {n} "
            if i == self.tab:
                v.text(x, 0, label, T.WHITE, T.PLUM, bold=True)
            else:
                v.text(x, 0, label, T.MUTED)
            x += len(label) + 1
        if self.tab == 1 and self.imported:
            lt = time.localtime(self.imported)
            stamp = f"as of {time.strftime('%b ', lt)}{lt.tm_mday}, {clock(self.imported)}"
            if x + len(stamp) + 2 <= v.w:
                v.rtext(v.w - 1, 0, stamp, T.FAINT)
        # The search box; while a new project is being named, its name.
        naming = self.naming is not None
        typed = self.naming if naming else st["filter"]
        v.text(0, 1, "Name" if naming else "Search", T.WHITE if naming else T.MUTED, bold=naming)
        v.fill(8, 1, v.w - 8, 1, T.TRACK)
        if typed:
            end = v.text(9, 1, typed[-(v.w - 12):], T.WHITE, T.TRACK)
            v.put(end, 1, "▏", T.WHITE, T.TRACK)
        else:
            v.put(9, 1, "▏", T.WHITE, T.TRACK)
            v.text(11, 1, fit("name for the new project" if naming else "type to filter", v.w - 12), T.FAINT, T.TRACK)

        rows = v.h - 3
        self._rows = rows
        usable = v.w - 3   # marker and gap on the left, scrollbar on the right
        if self.tab == 0:
            c_act, c_sess = 12, 4
            c_kind = 12 if usable >= 50 else 0
            c_branch = 18 if usable >= 84 else 0
            c_name = usable - c_act - c_sess - 2 - (c_kind + 1 if c_kind else 0) - (c_branch + 1 if c_branch else 0)
            xs_kind = 2 + c_name + 1
            xs_branch = xs_kind + (c_kind + 1 if c_kind else 0)
            xs_sess = xs_branch + (c_branch + 1 if c_branch else 0)
            x_end = 2 + usable - 1
            v.text(2, 2, "NAME", T.FAINT)
            if c_kind:
                v.text(xs_kind, 2, "KIND", T.FAINT)
            if c_branch:
                v.text(xs_branch, 2, "BRANCH", T.FAINT)
            v.rtext(xs_sess + c_sess - 1, 2, "SESS", T.FAINT)
            v.rtext(x_end, 2, "ACTIVE", T.FAINT)
        else:
            c_kind, c_upd = 7, 11
            c_name = usable - c_kind - c_upd - 2
            xs_kind = 2 + c_name + 1
            x_end = 2 + usable - 1
            v.text(2, 2, "TITLE", T.FAINT)
            v.text(xs_kind, 2, "KIND", T.FAINT)
            v.rtext(x_end, 2, "UPDATED", T.FAINT)

        if not items:
            if st["filter"]:
                msg = f"Nothing matches “{fit(st['filter'], 30)}”. Esc clears the search."
            else:
                msg = "No artifact list yet. Ask Claude to refresh the artifact list."
            for i, ln in enumerate(wrap(msg, v.w - 4, 3)):
                v.text(2, 4 + i, ln, T.MUTED)
            return

        if st["sel"] < st["top"]:
            st["top"] = st["sel"]
        elif st["sel"] >= st["top"] + rows:
            st["top"] = st["sel"] - rows + 1
        st["top"] = max(0, min(st["top"], max(0, len(items) - rows)))
        for r in range(min(rows, len(items) - st["top"])):
            it = items[st["top"] + r]
            yy = 3 + r
            on = st["top"] + r == st["sel"]
            if on:
                v.fill(0, yy, v.w - 1, 1, SEL_BG)
                v.put(0, yy, "▸", T.WHITE, bold=True)
            dim = T.INK if on else T.MUTED
            if it is NEW:
                v.text(2, yy, "+ New project", T.WHITE if on else T.INK, bold=on)
            elif self.tab == 0:
                if (self.memory.get(it.path) or {}).get("pinned"):
                    v.put(0, yy, "★", T.WHITE if on else T.BRIGHT, bold=on)
                v.text(2, yy, fit(it.name, c_name), T.WHITE if on else T.INK, bold=on)
                if it.locked:
                    if c_kind:
                        v.text(xs_kind, yy, fit("locked", c_kind), T.ROSE)
                    continue
                if c_kind:
                    v.text(xs_kind, yy, fit("·".join(it.kinds[:2]) or "—", c_kind), dim if it.kinds else T.FAINT)
                if c_branch:
                    v.text(xs_branch, yy, fit(it.branch or "—", c_branch), dim if it.branch else T.FAINT)
                v.rtext(xs_sess + c_sess - 1, yy, str(it.sessions) if it.sessions else "·", dim if it.sessions else T.FAINT)
                v.rtext(x_end, yy, when(it.active, now), dim)
            else:
                v.text(2, yy, fit(it.title, c_name), T.WHITE if on else T.INK, bold=on)
                v.text(xs_kind, yy, fit(it.kind, c_kind), dim)
                v.rtext(x_end, yy, when(it.updated, now), dim)
        # Scrollbar, only when there is more than fits.
        if len(items) > rows:
            size = max(1, rows * rows // len(items))
            at = (rows - size) * st["top"] // max(1, len(items) - rows)
            for r in range(rows):
                thumb = at <= r < at + size
                v.put(v.w - 1, 3 + r, "┃" if thumb else "│", T.BRIGHT if thumb else T.FAINT)

    def _chips(self, d: View, y: int, cmds: dict, act: str | None, before: tuple = (), runs: bool = True) -> int:
        """The action row and what it will run. Returns the first free row below."""
        d.text(0, y, "ACTION", T.MUTED)
        hint = "← → choose · Enter go"
        if d.w >= len(hint) + 10:
            d.rtext(d.w - 1, y, hint, T.FAINT)
        x = 0
        for a, cmd in cmds.items():
            label = LABEL[a]
            if a == act:
                d.text(x, y + 1, f" {label} ", T.WHITE, T.PLUM, bold=True)
            else:
                d.text(x + 1, y + 1, label, T.INK if cmd else T.FAINT)
            x += len(label) + 3
        if not act:
            return y + 3
        d.text(0, y + 3, fit(WHAT[act], d.w), T.INK)
        if not runs:
            return y + 5
        d.text(0, y + 5, "RUNS", T.MUTED)
        room = max(1, min(6, d.h - (y + 6) - 3))
        lines = [ln for cmd in (*before, cmds[act]) for ln in wrap(cmd, d.w, room)][:room]
        for i, ln in enumerate(lines):
            d.text(0, y + 6 + i, ln, T.INK)
        return y + 6 + len(lines) + 1

    def _draw_project(self, d: View, p: Project, now: float) -> None:
        d.text(0, 0, fit(p.name, d.w), T.WHITE, bold=True)
        d.text(0, 1, fit(tilde(p.path), d.w), T.MUTED)
        cmds = self.commands(p)
        act = self.action(p)
        mem = self.memory.get(p.path) or {}
        if p.locked:
            for i, ln in enumerate(wrap("Locked. Agents are kept out of this folder, so nothing inside it is read "
                                        "and only Terminal and Files are offered.", d.w, 4)):
                d.text(0, 3 + i, ln, T.ROSE)
            self._chips(d, 10, cmds, act)
            return
        sess = "none"
        if p.sessions:
            sess = f"{p.sessions} saved · last {when(p.last_session, now)}"
        opened = when(float(mem.get("opened") or 0), now) if mem.get("opened") else "not yet"
        if mem.get("pinned"):
            opened += " · pinned"
        rows = (("Kind", " · ".join(p.kinds) or "—"), ("Branch", p.branch or "—"), ("Active", when(p.active, now)),
                ("Claude", sess), ("Opened", opened), ("Found in", p.source))
        for i, (label, val) in enumerate(rows):
            d.text(0, 3 + i, label, T.MUTED)
            d.text(10, 3 + i, fit(val, d.w - 10), T.INK)
        y = self._chips(d, 10, cmds, act)
        for a, cmd in cmds.items():
            if not cmd and y < d.h - 3:
                d.text(0, y, fit(f"{LABEL[a]}: {why_not(p, a)}", d.w), T.FAINT)
                y += 1

    def _draw_new(self, d: View) -> None:
        root = new_root()
        d.text(0, 0, "New project", T.WHITE, bold=True)
        cmds = self.commands(NEW)
        act = self.action(NEW)
        if self.naming is None:
            d.text(0, 1, fit(f"in {tilde(root)}", d.w), T.MUTED)
            for i, ln in enumerate(wrap("Press Enter, then type a name. One empty folder is made and opened; "
                                        "nothing else is put in it.", d.w, 4)):
                d.text(0, 3 + i, ln, T.INK)
            self._chips(d, 10, cmds, act, runs=False)
            return
        draft = self._draft()
        d.text(0, 1, "Will create", T.MUTED)
        for i, ln in enumerate(wrap(tilde(draft.path) if self.naming else tilde(root) + os.sep + "…", d.w, 2)):
            d.text(0, 2 + i, ln, T.WHITE if self.naming else T.FAINT)
        problem = name_problem(self.naming, root)
        if problem and self.naming:
            for i, ln in enumerate(wrap(problem, d.w, 3)):
                d.text(0, 5 + i, ln, T.ROSE)
        elif problem:
            d.text(0, 5, fit("Letters, digits, dash, underscore, dot.", d.w), T.FAINT)
        else:
            for i, ln in enumerate(wrap("Enter makes this one empty folder, then opens it. Esc cancels.", d.w, 3)):
                d.text(0, 5 + i, ln, T.INK)
        self._chips(d, 10, cmds, act, before=(shlex.join(["mkdir", draft.path]),), runs=not problem)

    def _draw_artifact(self, d: View, a: Artifact, now: float) -> None:
        lines = wrap(a.title, d.w, 2)
        for i, ln in enumerate(lines):
            d.text(0, i, ln, T.WHITE, bold=True)
        y = len(lines) + 1
        for i, (label, val) in enumerate((("Kind", a.kind), ("Updated", when(a.updated, now)),
                                          ("Link", a.url.split("://", 1)[-1]))):
            d.text(0, y + i, label, T.MUTED)
            d.text(10, y + i, fit(val, d.w - 10), T.INK)
        self._chips(d, y + 4, self.commands(a), self.action(a))

    def draw_footer(self, c: View, y: int) -> None:
        w = c.w
        c.fill(0, y, w, 1, T.OBSIDIAN)
        if self.naming is not None:
            keys = (("Enter", "create and open"), ("←→", "action"), ("Esc", "cancel"))
        elif self.tab == 0:
            keys = (("↑↓", "move"), ("←→", "action"), ("Enter", "open"), ("Esc", "close"), ("Tab", "artifacts"),
                    ("type", "to search"), ("^N", "new project"), ("^P", "pin"), ("F5", "rescan"))
        else:
            keys = (("↑↓", "move"), ("Enter", "open"), ("Esc", "close"), ("Tab", "projects"),
                    ("type", "to search"), ("F5", "rescan"))
        x = 2
        for key, what_ in keys:
            if x + len(key) + 1 + len(what_) > w - 2:
                break
            x = c.text(x, y, key, T.MUTED)
            x = c.text(x + 1, y, what_, T.FAINT) + 3


# ── the picker on its own (nyxus-board-32 --library) ─────────────────
def _draw_header(c: View, now: float) -> None:
    w = c.w
    c.fill(0, 0, w, 2, T.OBSIDIAN)
    x = c.text(2, 0, "N Y X U S", T.WHITE, bold=True)
    c.text(x + 3, 0, "L I B R A R Y", T.INK)
    c.rtext(w - 3, 0, clock(now, seconds=True), T.WHITE, bold=True)
    for i in range(w):
        dist = abs(i - (w - 1) / 2) / (w / 2)
        c.put(i, 1, "─", T.mix(T.PLUM, T.OBSIDIAN, dist ** 1.6))


def main(argv: list[str] | None = None) -> int:
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        print("nyxus-board-32: the library is a full-screen picker; run it in a terminal.", file=sys.stderr)
        return 2
    lib = Library()
    lib.open()
    with Terminal() as term:
        canvas = None
        size = (0, 0)
        last_second = -1
        while not term.stop:
            keys = term.keys(0.25)
            if "\x03" in keys or "\x04" in keys:
                return 0
            if keys and lib.handle(keys) == "close":
                return 0
            if term.resized:
                term.resized = False
                size = term.size()
                canvas = Canvas(size[0], size[1], T.OBSIDIAN)
                lib.dirty = True
            now = time.time()
            if not (lib.dirty or int(now) != last_second):
                continue
            last_second = int(now)
            w, h = size
            root = canvas.view()
            if w < MIN_W or h < MIN_H:
                lib.dirty = False
                root.fill(0, 0, w, h, T.OBSIDIAN)
                msg = f"The library needs at least {MIN_W} × {MIN_H} cells; this terminal is {w} × {h}."
                root.text(max(0, (w - len(msg)) // 2), h // 2, fit(msg, w), T.MUTED)
            else:
                _draw_header(root, now)
                lib.draw(root, 0, 2, w, h - 3, now)
                lib.draw_footer(root, h - 1)
            try:
                term.frame(canvas.render())
            except OSError:
                return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
