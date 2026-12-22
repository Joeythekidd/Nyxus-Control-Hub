"""Which board project to open when no --project is given.

The Cockpit (`nyxus-board-32`), Pocket (`nyxus-pocket`) and `nyxus-wake`
all ask the same question at start-up. The answer, in order:

  1. an explicit `--project <slug>`, else the NYXUS_BOARD_PROJECT environment
     variable (the engine's NYX_BOARD_PROJECT and the older
     NYXUS_BOARD32_PROJECT are read too);
  2. the registered project this folder belongs to: the repo's own board
     binding (`.git/nyxus-board.json`, written by `nyx-board install-hooks`),
     else the current directory, its git top level, or (for a linked
     worktree) the main checkout, sitting at or under a project's repo_path
     or live_repo_path. The deepest match wins, so a repo inside another
     registered folder picks itself;
  3. otherwise the board's own list: a project with an active Head first,
     then the most recently active one, then the first one listed;
  4. only when the board has no projects at all: nothing (""). The Cockpit
     and Pocket then show an onboarding note instead of an empty board.

Reading the project list is one read-only `nyx-board --json --no-autostart
project list` call (the same query the Cockpit already polls). Nothing here
writes to the board, and no project name is built in.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from typing import Callable

from .textutil import parse_ts

ENV_VARS = ("NYXUS_BOARD_PROJECT", "NYX_BOARD_PROJECT", "NYXUS_BOARD32_PROJECT")

ONBOARD_NOTE = ("No projects on the board yet. In your repo run nyx-hub-init, "
                "then nyxus-board-32 --here.")
OFFLINE_NOTE = "The board is not running (nyx-board daemon start); no project is chosen yet."


@dataclass(frozen=True)
class Choice:
    project: str          # "" when there is nothing to open
    how: str              # explicit | env | cwd | active-head | recent | first | none | unreachable
    detail: str = ""

    @property
    def note(self) -> str:
        """What to show instead of board data when nothing was chosen."""
        if self.project:
            return ""
        return OFFLINE_NOTE if self.how == "unreachable" else ONBOARD_NOTE


# ── where am I ───────────────────────────────────────────────────────────
def _git(path: str, *args: str) -> str | None:
    try:
        p = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=5,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    out = p.stdout.strip()
    return out if p.returncode == 0 and out else None


@dataclass(frozen=True)
class Here:
    paths: tuple[str, ...]     # the current directory, git top level, main checkout
    bound: str = ""            # project id from the repo's nyxus-board.json binding


def where_am_i(cwd: str | None = None) -> Here:
    """The folders that say which project we are in, most specific first:
    the current directory, its git top level and, for a linked worktree,
    the main checkout (worktrees usually live outside the repo); plus the
    project the repo is bound to, if `nyx-board install-hooks` bound it."""
    try:
        start = os.path.realpath(cwd or os.getcwd())
    except OSError:
        return Here(())
    out, bound = [start], ""
    top = _git(start, "rev-parse", "--show-toplevel")
    if top:
        top = os.path.realpath(top)
        out.append(top)
        common = _git(top, "rev-parse", "--git-common-dir")
        if common:
            if not os.path.isabs(common):
                common = os.path.join(top, common)
            common = os.path.realpath(common)
            if os.path.basename(common) == ".git":
                out.append(os.path.dirname(common))
            try:
                with open(os.path.join(common, "nyxus-board.json"), encoding="utf-8") as f:
                    data = json.load(f)
                pid = data.get("project_id") if isinstance(data, dict) else None
                bound = pid.strip() if isinstance(pid, str) else ""
            except (OSError, ValueError):
                pass
    seen: list[str] = []
    for p in out:
        if p not in seen:
            seen.append(p)
    return Here(tuple(seen), bound)


def here_paths(cwd: str | None = None) -> list[str]:
    return list(where_am_i(cwd).paths)


def _roots(project: dict) -> list[str]:
    roots = []
    for key in ("repo_path", "live_repo_path"):
        raw = project.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            r = os.path.realpath(os.path.expanduser(raw.strip()))
        except OSError:
            continue
        if r != os.sep:          # a project at / would swallow every folder
            roots.append(r)
    return roots


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def match_here(projects: list[dict], paths: list[str]) -> dict | None:
    """The registered project these folders belong to; the deepest root wins."""
    best, best_len = None, -1
    for proj in projects:
        for root in _roots(proj):
            if any(_inside(p, root) for p in paths) and len(root) > best_len:
                best, best_len = proj, len(root)
    return best


# ── the board's own list ─────────────────────────────────────────────────
def _activity(project: dict) -> float:
    head = project.get("active_head") if isinstance(project.get("active_head"), dict) else {}
    stamps = [project.get("updated_at"), project.get("last_reconciled_at"), project.get("created_at"),
              head.get("last_heartbeat_at"), head.get("claimed_at")]
    return max((t for t in (parse_ts(s) for s in stamps) if t is not None), default=0.0)


def ranked(projects: list[dict]) -> list[dict]:
    """Active Head first, then most recent activity; ties keep the board's order."""
    return sorted(projects, key=lambda p: (bool(p.get("active_head")), _activity(p)), reverse=True)


def choose(projects: list[dict], here: Here | list[str] | tuple[str, ...]) -> Choice:
    """Steps 2-4, on a project list already in hand. Pure: no I/O."""
    if not isinstance(here, Here):
        here = Here(tuple(here))
    paths = list(here.paths)
    rows = [p for p in projects if isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"].strip()]
    if not rows:
        return Choice("", "none")
    if here.bound and any(p["id"] == here.bound for p in rows):
        return Choice(here.bound, "cwd", "nyxus-board.json")
    hit = match_here(rows, paths)
    if hit is not None:
        return Choice(hit["id"], "cwd", next((r for r in _roots(hit) if any(_inside(p, r) for p in paths)), ""))
    top = ranked(rows)[0]
    if top.get("active_head"):
        return Choice(top["id"], "active-head")
    if _activity(top) > 0:
        return Choice(top["id"], "recent")
    return Choice(top["id"], "first")


def _list_projects(cli: str | None = None) -> list[dict]:
    from .board import query   # board.query refuses anything that is not read-only
    rows = query("project", "list", cli=cli)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def resolve(explicit: str | None = None, *, env: dict | None = None, cwd: str | None = None,
            lister: Callable[[], list[dict]] | None = None, cli: str | None = None) -> Choice:
    """The project to open. Never raises; an unreachable board gives Choice("", "unreachable")."""
    if explicit and explicit.strip():
        return Choice(explicit.strip(), "explicit")
    env = os.environ if env is None else env
    for var in ENV_VARS:
        val = (env.get(var) or "").strip()
        if val:
            return Choice(val, "env", var)
    try:
        projects = (lister or (lambda: _list_projects(cli)))()
    except Exception as e:      # BoardError, or anything odd from a test double
        return Choice("", "unreachable", str(e))
    return choose(projects or [], where_am_i(cwd))
