"""Git and GitHub at a glance, read-only, and never on the render thread.

    badge       ✓ synced · ↑2 ahead · ↓1 behind · * dirty · local (no upstream)
    quick peek  recent commits, divergence, open pull requests and issues

Everything here only reads. `git status` runs with optional locks off (so
it does not even refresh the index), with hooks and fsmonitor disabled (a
repository's own config cannot make a status check run a program), and it
never fetches: ahead/behind is against what was last fetched by a person.
`gh` is only ever asked to list. A private locked path is refused before
any command is built.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time

from .projects import path_locked as is_locked
from .textutil import clean

GIT_TIMEOUT = 5.0
GH_TIMEOUT = 10.0
BADGE_TTL = 45.0
PEEK_TTL = 120.0
_ENV = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GH_PROMPT_DISABLED": "1",
        "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GIT_PAGER": "cat", "PAGER": "cat"}
_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat"]
_OFFLINE = re.compile(r"error connecting|dial tcp|could not resolve|no such host|network is unreachable|"
                      r"connection refused|timeout|timed out|temporary failure|tls handshake|i/o timeout", re.I)


def _git() -> str | None:
    return os.environ.get("NYXUS_BOARD32_GIT") or shutil.which("git")


def _gh() -> str | None:
    return os.environ.get("NYXUS_BOARD32_GH") or shutil.which("gh")


# ── the badge ────────────────────────────────────────────────────────
def parse_status(text: str) -> dict:
    """`git status --porcelain=v2 --branch` → what the badge needs."""
    st = {"kind": "local", "branch": "", "upstream": "", "ahead": 0, "behind": 0, "dirty": False, "changes": 0}
    for line in text.splitlines():
        if line.startswith("# branch.head "):
            st["branch"] = line[14:].strip()
        elif line.startswith("# branch.upstream "):
            st["upstream"] = line[18:].strip()
        elif line.startswith("# branch.ab "):
            m = re.match(r"# branch\.ab \+(\d+) -(\d+)", line)
            if m:
                st["ahead"], st["behind"] = int(m.group(1)), int(m.group(2))
        elif line and line[0] in "12u?":
            st["changes"] += 1
    st["dirty"] = st["changes"] > 0
    if not st["upstream"]:
        st["kind"] = "local"
    elif st["ahead"] and st["behind"]:
        st["kind"] = "diverged"
    elif st["ahead"]:
        st["kind"] = "ahead"
    elif st["behind"]:
        st["kind"] = "behind"
    else:
        st["kind"] = "synced"
    return st


def badge(st: dict | None) -> str:
    """The compact badge for a status. Empty for "not a git repository"."""
    if not st:
        return "…"
    kind = st.get("kind")
    if kind == "none":
        return ""
    if kind == "locked":
        return ""
    if kind == "error":
        return "?"
    star = "*" if st.get("dirty") else ""
    if kind == "local":
        return "local" + star
    if kind == "synced":
        return star or "✓"
    out = ""
    if st.get("ahead"):
        out += f"↑{st['ahead']}"
    if st.get("behind"):
        out += f"↓{st['behind']}"
    return out + star


def describe(st: dict | None) -> str:
    if not st:
        return "checking…"
    kind = st.get("kind")
    if kind == "none":
        return "not a git repository"
    if kind == "locked":
        return "locked: not inspected"
    if kind == "error":
        return f"git could not read it ({st.get('error') or 'unknown error'})"
    bits = []
    if kind == "local":
        bits.append("local only: no upstream branch")
    elif kind == "synced":
        bits.append(f"in step with {st.get('upstream')}")
    else:
        if st.get("ahead"):
            bits.append(f"{st['ahead']} ahead of {st.get('upstream')}")
        if st.get("behind"):
            bits.append(f"{st['behind']} behind")
    if st.get("dirty"):
        bits.append(f"{st['changes']} uncommitted change{'s' if st['changes'] != 1 else ''}")
    return ", ".join(bits)


def _run(cmd: list[str], cwd: str | None, timeout: float) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env={**os.environ, **_ENV}, errors="replace")
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as e:
        return 127, "", str(e)
    return p.returncode, p.stdout, p.stderr


def read_status(path: str) -> dict:
    """The git state of one project folder. Never raises."""
    if is_locked(path):
        return {"kind": "locked"}
    if not os.path.exists(os.path.join(path, ".git")):
        return {"kind": "none"}
    git = _git()
    if not git:
        return {"kind": "error", "error": "git not found"}
    rc, out, err = _run([git, "-C", path, *_SAFE, "status", "--porcelain=v2", "--branch"], None, GIT_TIMEOUT)
    if rc != 0:
        return {"kind": "error", "error": clean(err or f"exit {rc}", 80)}
    return parse_status(out)


def web_url(remote: str) -> str:
    """A git remote → the https page a browser can open, or "" if it has none."""
    r = remote.strip()
    m = re.match(r"(?:ssh://)?git@([\w.-]+)[:/]([\w./-]+?)(?:\.git)?/?$", r)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    m = re.match(r"https://(?:[^@/]+@)?([\w.-]+)/([\w./-]+?)(?:\.git)?/?$", r)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    return ""


def remote_url(path: str) -> str:
    if is_locked(path) or not os.path.exists(os.path.join(path, ".git")):
        return ""
    git = _git()
    if not git:
        return ""
    rc, out, _ = _run([git, "-C", path, *_SAFE, "config", "--get", "remote.origin.url"], None, GIT_TIMEOUT)
    return web_url(out) if rc == 0 else ""


# ── the quick peek ───────────────────────────────────────────────────
def peek(path: str) -> dict:
    """Recent commits (local) and open PRs / issues (GitHub, if reachable)."""
    out = {"status": read_status(path), "commits": [], "prs": [], "issues": [], "url": "", "github": "",
           "fetched": time.time()}
    if out["status"].get("kind") in ("locked", "none", "error"):
        return out
    git = _git()
    rc, text, _ = _run([git, "-C", path, *_SAFE, "log", "-8", "--format=%h%x1f%s%x1f%an%x1f%ct"], None, GIT_TIMEOUT)
    if rc == 0:
        for line in text.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                out["commits"].append({"sha": parts[0], "subject": clean(parts[1], 200), "author": clean(parts[2], 40),
                                       "ts": float(parts[3]) if parts[3].isdigit() else None})
    out["url"] = remote_url(path)
    if "github.com/" not in out["url"]:
        out["github"] = "no GitHub remote" if not out["url"] else "the remote is not on GitHub"
        return out
    gh = _gh()
    if not gh:
        out["github"] = "gh is not installed"
        return out
    repo = out["url"].split("github.com/", 1)[1]
    for key, args in (("prs", ["pr", "list", "--json", "number,title,isDraft,updatedAt,author"]),
                      ("issues", ["issue", "list", "--json", "number,title,updatedAt"])):
        rc, text, err = _run([gh, *args, "--repo", repo, "--limit", "8"], None, GH_TIMEOUT)
        if rc != 0:
            msg = clean(err or text, 160)
            if _OFFLINE.search(msg) or rc == 124:
                out["github"] = "offline: GitHub could not be reached"
            elif "auth" in msg.lower() or "logged" in msg.lower():
                out["github"] = "gh is not signed in (run: gh auth login)"
            else:
                out["github"] = msg or f"gh exit {rc}"
            return out
        try:
            rows = json.loads(text or "[]")
        except ValueError:
            out["github"] = "gh returned something unreadable"
            return out
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict):
                out[key].append({"number": r.get("number"), "title": clean(r.get("title"), 200),
                                 "draft": bool(r.get("isDraft"))})
    out["github"] = "ok"
    return out


def gh_auth() -> dict:
    """Is the GitHub CLI signed in? Reads gh's own answer; no token is ever read here."""
    gh = _gh()
    if not gh:
        return {"state": "missing", "text": "gh missing"}
    rc, out, err = _run([gh, "auth", "status"], None, GH_TIMEOUT)
    text = out + err
    m = re.search(r"Logged in to \S+ account (\S+)", text)
    if m:
        return {"state": "ok", "text": m.group(1)}
    if _OFFLINE.search(text):
        return {"state": "offline", "text": "offline"}
    return {"state": "out", "text": "signed out"}


class GitCache(threading.Thread):
    """Keeps badges fresh in the background; the UI only reads a dict."""

    def __init__(self) -> None:
        super().__init__(name="git-cache", daemon=True)
        self.status: dict[str, dict] = {}
        self.peeks: dict[str, dict] = {}
        self.auth: dict = {"state": "checking", "text": "…"}
        self.version = 0
        self._at: dict[str, float] = {}
        self._want: list[str] = []
        self._peek_want: list[str] = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._auth_at = 0.0

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def watch(self, paths: list[str]) -> None:
        """The projects to keep fresh, most important first."""
        with self._lock:
            self._want = [p for p in paths if not is_locked(p)]
        self._wake.set()

    def want_peek(self, path: str, force: bool = False) -> None:
        if is_locked(path):
            return
        with self._lock:
            have = self.peeks.get(path)
            if force or not have or time.time() - have.get("fetched", 0) > PEEK_TTL:
                if path not in self._peek_want:
                    self._peek_want.append(path)
        self._wake.set()

    def refresh(self, path: str) -> None:
        self._at.pop(path, None)
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            did = False
            with self._lock:
                peek_path = self._peek_want.pop(0) if self._peek_want else None
                want = list(self._want)
            if peek_path:
                self.peeks[peek_path] = peek(peek_path)
                self.status[peek_path] = self.peeks[peek_path]["status"]
                self._at[peek_path] = time.monotonic()
                self.version += 1
                did = True
            else:
                now = time.monotonic()
                for path in want:
                    if now - self._at.get(path, -1e9) >= BADGE_TTL:
                        st = read_status(path)
                        self._at[path] = time.monotonic()
                        if st != self.status.get(path):
                            self.status[path] = st
                            self.version += 1
                        did = True
                        break
            if time.monotonic() - self._auth_at > 300 or not self._auth_at:
                self._auth_at = time.monotonic()
                auth = gh_auth()
                if auth != self.auth:
                    self.auth = auth
                    self.version += 1
            # One command at a time, with a breath between: 60 projects
            # must never turn into a burst.
            self._wake.wait(0.15 if did else 2.0)
            self._wake.clear()
