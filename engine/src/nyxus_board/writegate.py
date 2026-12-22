"""Write gate: decide whether one agent tool call may proceed.

Shared by the hook entrypoint (no database, only a cached map of the
registered paths) and by the engine (the full decision). Nothing in this
module opens the database or the socket, so it is cheap to import and
easy to test.

The flow for one tool call:

    touches = collect_touches(hook_input, gate_map)   # what would it change?
    needs_board(touches, gate_map)                    # anything governed?
    decide(touches, gate_map, ctx)                    # engine side, with the session
    decide_offline(touches, gate_map)                 # hook side, board unreachable

File edits are judged exactly. Shell commands are judged narrowly and on
purpose: a fixed list of recognisable commands (git, rm, mv, redirects,
sudo and friends). A shell command the list does not recognise is allowed;
the commit-time hooks remain the backstop for those.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Any

TIERS = ("free", "light", "governed")
MODES = ("off", "observe", "enforce")
_TIER_RANK = {t: i for i, t in enumerate(TIERS)}
_MODE_RANK = {m: i for i, m in enumerate(MODES)}

# Tool name -> the input field that holds the path (checked against Claude
# Code 2.1.353: Write/Edit send file_path, NotebookEdit sends notebook_path).
FILE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
# "Files" is the gate's own name for a call that names several paths: the adapters for
# other agent programs use it (a Codex patch, an Antigravity rename).
FILES_TOOL = "Files"
GATED_TOOLS = (*FILE_TOOLS, "Bash", FILES_TOOL)
HOOK_MATCHER = "Edit|Write|MultiEdit|NotebookEdit|Bash"
BRIEF_LIMIT = 1800


# ── paths ────────────────────────────────────────────────────────────
def expand_home(s: str, home: str) -> str:
    if s == "~":
        return home
    if s.startswith("~/"):
        return home + s[1:]
    for var in ("$HOME", "${HOME}"):
        if s == var:
            return home
        if s.startswith(var + "/"):
            return home + s[len(var):]
    return s


def resolve_path(raw: str, cwd: str, home: str | None = None) -> str:
    """Absolute, symlink-free form of a path that may not exist yet."""
    home = home or os.path.expanduser("~")
    s = expand_home(str(raw), home)
    if not os.path.isabs(s):
        s = os.path.join(cwd or "/", s)
    s = os.path.normpath(s)
    head, tail = s, []
    while head not in ("/", "") and not os.path.lexists(head):
        head, last = os.path.split(head)
        tail.append(last)
    try:
        real = os.path.realpath(head or "/")
    except OSError:
        real = head or "/"
    return os.path.join(real, *reversed(tail)) if tail else real


def within(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/") or root == "/"


def _in_git_dir(path: str) -> bool:
    return "/.git/" in path + "/"


# ── the map of governed paths ────────────────────────────────────────
@dataclass(frozen=True)
class Root:
    path: str
    project_id: str
    kind: str          # repo | live | state | extra | worktree
    tier: str
    mode: str
    live_subdir: str = ""


class GateMap:
    """Registered project paths, protected paths and the Owner's off-switch.

    Built by the engine from the database and cached as JSON beside it, so
    the hook can tell "nothing governed is involved" without the daemon.
    """

    def __init__(self, data: dict[str, Any] | None = None, *, home: str | None = None) -> None:
        data = data or {}
        self.data = data
        self.home = home or os.path.expanduser("~")
        self.off_until = data.get("gate_off_until") or None
        self.protected: list[tuple[str, bool]] = [
            (str(p["path"]), bool(p.get("strict"))) for p in data.get("protected", []) if p.get("path")
        ]
        self.roots: list[Root] = []
        for proj in data.get("projects", []):
            tier = proj.get("tier") if proj.get("tier") in TIERS else "governed"
            mode = proj.get("mode") if proj.get("mode") in MODES else "off"
            for r in proj.get("roots", []):
                if r.get("path"):
                    self.roots.append(Root(str(r["path"]), str(proj["id"]), str(r.get("kind") or "extra"),
                                           tier, mode, str(r.get("live_subdir") or "")))
        self._wt_cache: dict[str, Root | None] = {}

    def gate_off(self, now: datetime) -> bool:
        if not self.off_until:
            return False
        try:
            return now < datetime.fromisoformat(self.off_until)
        except ValueError:
            return False

    def strictest_mode(self) -> str:
        best = "off"
        for r in self.roots:
            if r.tier != "free" and _MODE_RANK[r.mode] > _MODE_RANK[best]:
                best = r.mode
        return best

    def protected_hit(self, path: str) -> tuple[str, bool] | None:
        for p, strict in self.protected:
            if within(path, p):
                return p, strict
        return None

    def _linked_worktree(self, path: str) -> Root | None:
        """A git worktree of a registered repo is governed wherever it lives."""
        d = path
        for _ in range(64):
            if d in self._wt_cache:
                return self._wt_cache[d]
            g = os.path.join(d, ".git")
            found: Root | None = None
            stop = False
            if os.path.isfile(g):
                stop = True
                try:
                    with open(g, encoding="utf-8", errors="replace") as f:
                        line = f.readline().strip()
                except OSError:
                    line = ""
                if line.startswith("gitdir:"):
                    gd = os.path.normpath(os.path.join(d, line[7:].strip()))
                    if "/worktrees/" in gd:
                        common = gd.split("/worktrees/")[0]
                        main = os.path.dirname(common) if os.path.basename(common) == ".git" else common
                        try:
                            main = os.path.realpath(main)
                        except OSError:
                            pass
                        for r in self.roots:
                            if r.kind in ("repo", "live") and r.path == main:
                                found = Root(d, r.project_id, "worktree", r.tier, r.mode, r.live_subdir)
                                break
            elif os.path.isdir(g):
                stop = True  # a main checkout: the registered roots decide
            if stop:
                self._wt_cache[d] = found
                return found
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
        return None

    def locate(self, path: str) -> Root | None:
        """The root that governs a path: strictest tier first, then the deepest."""
        cands = [r for r in self.roots if within(path, r.path)]
        wt = self._linked_worktree(path)
        if wt is not None:
            cands.append(wt)
        if not cands:
            return None
        return max(cands, key=lambda r: (_TIER_RANK[r.tier], len(r.path), r.kind == "worktree"))


# ── what a tool call would change ────────────────────────────────────
@dataclass
class Touch:
    kind: str            # write | delete | git | root | bypass | mention
    path: str            # the file, or the directory a command applies to
    detail: str = ""     # "Edit", "rm", "git push", "sudo" ...
    git_class: str = ""  # read | mutate | push | delete (kind == git)
    root: Root | None = None
    protected: str = ""  # the protected path it falls under, if any
    internal: bool = False  # inside a governed repo's .git directory


_SEPARATOR = re.compile(r"^[;&|()]+$")
_REDIRECT = re.compile(r"^[<>&|]*[<>][<>&|]*$")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.S)

_ROOT_CMDS = {"sudo", "doas", "pkexec", "su", "run0", "firewall-cmd", "reboot", "poweroff", "shutdown", "halt"}
_SYSTEMCTL_MUTATING = {
    "start", "stop", "restart", "reload", "try-restart", "reload-or-restart", "enable", "disable", "reenable",
    "mask", "unmask", "daemon-reload", "daemon-reexec", "kill", "isolate", "edit", "set-property", "revert",
    "reboot", "poweroff", "halt", "suspend", "hibernate", "link", "preset", "set-default",
}
_WRAPPERS = {"command", "builtin", "nohup", "time", "exec", "then", "do", "else", "elif", "if", "while", "until",
             "{", "!", "setsid", "ionice", "stdbuf"}
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "fish"}
# Commands that only read their arguments: naming a protected file is fine.
_READ_ONLY = {
    "cat", "ls", "head", "tail", "grep", "egrep", "fgrep", "rg", "ag", "stat", "wc", "file", "diff", "cmp", "less",
    "more", "bat", "jq", "readlink", "realpath", "basename", "dirname", "sha256sum", "sha1sum", "md5sum", "du",
    "tree", "test", "[", "echo", "printf", "cd", "pushd", "nl", "sort", "uniq", "cut", "column", "xxd", "strings",
    "od", "hexdump", "lsattr", "getfacl", "namei", "which", "type",
}
_GIT_MUTATING = {
    "commit", "merge", "rebase", "reset", "checkout", "switch", "restore", "clean", "cherry-pick", "revert", "am",
    "apply", "pull", "rm", "mv", "add", "filter-branch", "filter-repo", "replace", "bisect", "submodule",
}
# Commands whose write targets are picked out exactly below, so merely naming
# a protected file as a source is not held against them.
_PRECISE = {"cp", "install", "ln", "rsync", "mv", "rm", "rmdir", "unlink", "shred", "tee", "touch", "mkdir",
            "truncate", "chmod", "chown", "chgrp", "dd", "sed", "find", "git"}
_BOARD_CMDS = {"nyx-board", "nyx-board-mcp", "nyx-board-gate", "nyx-aw-merge", "nyx-board-ui"}
_GIT_VALUE_OPTS = {"--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env"}


def _unquoted_newlines(command: str) -> str:
    """Turn unquoted newlines into ';' so each line is its own command."""
    out: list[str] = []
    quote = ""
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.append(command[i:i + 2])
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < n:
            if command[i + 1] != "\n":  # backslash-newline joins two lines
                out.append(command[i:i + 2])
            i += 2
            continue
        elif ch == "\n":
            out.append(" ; ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _lex(command: str) -> list[str]:
    lx = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
    lx.whitespace_split = True
    return list(lx)


def _plain_args(args: list[str], value_opts: tuple[str, ...] = ()) -> list[str]:
    """Arguments that are not options (and not the value of one)."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i + 1:])
            break
        if a in value_opts:
            i += 2
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def _short_flag(args: list[str], ch: str) -> bool:
    return any(a.startswith("-") and not a.startswith("--") and ch in a[1:] for a in args)


def _git_class(sub: str, args: list[str]) -> str:
    flags = [a for a in args if a.startswith("-")]
    words = [a for a in args if not a.startswith("-")]
    first = words[0] if words else ""
    if sub == "branch":
        if "--delete" in flags or _short_flag(args, "d") or _short_flag(args, "D"):
            return "delete"
        if "--move" in flags or "--force" in flags or any(_short_flag(args, c) for c in "mMfC"):
            return "mutate"
        return "read"
    if sub == "worktree":
        return "delete" if first in ("remove", "prune") else "read"
    if sub == "tag":
        return "delete" if ("--delete" in flags or _short_flag(args, "d")) else "read"
    if sub == "push":
        if ("--delete" in flags or "--mirror" in flags or "--prune" in flags or _short_flag(args, "d")
                or any(w.startswith(":") for w in words[1:])):
            return "delete"
        return "push"
    if sub == "stash":
        if first in ("drop", "clear"):
            return "delete"
        return "read" if first in ("list", "show") else "mutate"
    if sub == "reflog":
        return "delete" if first in ("expire", "delete") else "read"
    if sub == "prune":
        return "delete"
    if sub == "gc":
        return "delete" if any(f.startswith("--prune") for f in flags) else "read"
    if sub == "update-ref":
        return "delete" if _short_flag(args, "d") else "mutate"
    if sub == "remote":
        return "mutate" if first in ("add", "remove", "rm", "rename", "set-url", "prune") else "read"
    return "mutate" if sub in _GIT_MUTATING else "read"


def _commit_skips_hooks(args: list[str]) -> bool:
    """`git commit -n` (also inside a cluster such as -an) skips the hooks."""
    for a in args:
        if a == "--":
            break
        if a.startswith("-") and not a.startswith("--"):
            for ch in a[1:]:
                if ch == "n":
                    return True
                if ch in "mFCcSt":  # these take the rest of the cluster as their value
                    break
    return False


class _Analysis:
    def __init__(self, gmap: GateMap, home: str) -> None:
        self.gmap = gmap
        self.home = home
        self.touches: list[Touch] = []

    def add(self, kind: str, path: str, detail: str, git_class: str = "") -> None:
        self.touches.append(Touch(kind, path, detail, git_class))

    # one shell "list": commands joined by ; && || | and newlines
    def run(self, command: str, cwd: str, depth: int = 0) -> None:
        if depth > 3:
            return
        text = _unquoted_newlines(_HEREDOC.sub(r"\3", command))
        try:
            tokens = _lex(text)
        except ValueError:
            self._fallback(command, cwd)
            return
        simple: list[str] = []
        for tok in tokens:
            if _SEPARATOR.match(tok):
                if simple:
                    cwd = self._simple(simple, cwd, depth)
                simple = []
            else:
                simple.append(tok)
        if simple:
            self._simple(simple, cwd, depth)

    def _fallback(self, command: str, cwd: str) -> None:
        """The command would not tokenise: catch only the unmistakable."""
        for name in ("sudo", "pkexec", "doas"):
            if re.search(rf"(^|[\s;&|(]){name}\s", command):
                self.add("root", cwd, name)
        if "--no-verify" in command or re.search(r"core\.hookspath", command, re.I):
            self.add("bypass", cwd, "git --no-verify")
        self._mentions(command, "(command)")

    def _mentions(self, text: str, name: str) -> None:
        for p, strict in self.gmap.protected:
            if not strict:
                continue
            forms = [p]
            if within(p, self.home) and p != self.home:
                rel = p[len(self.home):]
                forms += ["~" + rel, "$HOME" + rel, "${HOME}" + rel]
            if any(f in text for f in forms):
                self.add("mention", p, name)

    def _simple(self, toks: list[str], cwd: str, depth: int) -> str:
        """Judge one simple command; return the working directory after it."""
        # redirections: `> file`, `>> file`, `2> file`, `&> file`
        words: list[str] = []
        i = 0
        while i < len(toks):
            t = toks[i]
            if _REDIRECT.match(t):
                target = toks[i + 1] if i + 1 < len(toks) else ""
                if words and words[-1].isdigit():
                    words.pop()  # the fd number in `2> file`
                if ">" in t and target and not t.endswith("&") and not target.isdigit() and target != "-":
                    path = resolve_path(target, cwd, self.home)
                    if not path.startswith("/dev/") and not path.startswith("/proc/"):
                        self.add("write", path, "redirect")
                i += 2
                continue
            words.append(t)
            i += 1

        # leading VAR=value, env, and other wrappers
        while words:
            w = words[0]
            base = os.path.basename(w)
            if _ASSIGN.match(w) or base in _WRAPPERS:
                words = words[1:]
            elif base == "env":
                words = words[1:]
                while words and (words[0].startswith("-") or _ASSIGN.match(words[0])):
                    words = words[2:] if words[0] in ("-u", "-C", "--unset", "--chdir") else words[1:]
            elif base in ("nice", "timeout"):
                words = words[1:]
                while words and words[0].startswith("-"):
                    words = words[2:] if words[0] in ("-n", "-s", "-k", "--signal", "--kill-after") else words[1:]
                if base == "timeout" and words:
                    words = words[1:]  # the duration
            else:
                break
        if not words:
            return cwd
        name = os.path.basename(words[0])
        args = words[1:]

        if name in ("cd", "pushd"):
            plain = _plain_args(args)
            if plain and plain[0] != "-":
                return resolve_path(plain[0], cwd, self.home)
            return cwd

        # a strictly protected file named by a command that is not read-only
        if name not in _READ_ONLY and name not in _PRECISE and name not in _BOARD_CMDS:
            for a in args:
                cand = a.split("=", 1)[1] if a.startswith("-") and "=" in a else a
                if cand.startswith("-") or not cand:
                    continue
                if "/" in cand or cand.startswith("~") or os.path.lexists(os.path.join(cwd, cand)):
                    hit = self.gmap.protected_hit(resolve_path(cand, cwd, self.home))
                    if hit and hit[1]:
                        self.add("mention", hit[0], name)
            self._mentions(" ".join(args), name)

        if name in _ROOT_CMDS:
            self.add("root", cwd, name)
            return cwd
        if name == "systemctl":
            if "--user" not in args:
                verb = next((a for a in args if not a.startswith("-")), "")
                if verb in _SYSTEMCTL_MUTATING:
                    self.add("root", cwd, f"systemctl {verb}")
            return cwd
        if name == "git":
            self._git(args, cwd)
            return cwd
        if name == "claude":
            if "--bare" in args:
                self.add("bypass", cwd, "claude --bare")
            for j, a in enumerate(args):
                if a.startswith("--setting-sources"):
                    val = a.split("=", 1)[1] if "=" in a else (args[j + 1] if j + 1 < len(args) else "")
                    if "user" not in val.split(","):
                        self.add("bypass", cwd, "claude --setting-sources (without user)")
            return cwd
        if name == "codex":
            for j, a in enumerate(args):
                if a == "--disable" and j + 1 < len(args) and args[j + 1] in ("hooks", "codex_hooks"):
                    self.add("bypass", cwd, "codex --disable hooks")
                if re.fullmatch(r"(-c|--config=?)?features\.(codex_)?hooks\s*=\s*false", a.replace(" ", "")):
                    self.add("bypass", cwd, "codex -c features.hooks=false")
            return cwd
        if name in _SHELLS:
            for j, a in enumerate(args):
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:] and j + 1 < len(args):
                    self.run(args[j + 1], cwd, depth + 1)
                    break
            return cwd
        if name == "eval":
            self.run(" ".join(args), cwd, depth + 1)
            return cwd
        if name == "xargs":
            rest = _plain_args(args, ("-I", "-n", "-P", "-d", "-L", "-s", "-E"))
            if rest:
                self._simple(rest, cwd, depth + 1)
            return cwd

        def paths(items: list[str]) -> list[str]:
            return [resolve_path(p, cwd, self.home) for p in items if p]

        if name in ("rm", "rmdir", "unlink", "shred"):
            for p in paths(_plain_args(args)):
                self.add("delete", p, name)
        elif name == "mv":
            target = next((args[j + 1] for j, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")), None)
            plain = _plain_args(args, ("-t", "--target-directory", "-S", "--suffix"))
            if target is None and plain:
                target, plain = plain[-1], plain[:-1]
            for p in paths(plain):
                self.add("delete", p, "mv")
            if target:
                self.add("write", resolve_path(target, cwd, self.home), "mv")
        elif name in ("cp", "install", "ln", "rsync"):
            target = next((args[j + 1] for j, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")), None)
            plain = _plain_args(args, ("-t", "--target-directory", "-m", "-o", "-g", "-S", "--suffix", "-e"))
            if target is None and len(plain) >= 2:
                target = plain[-1]
            if target and ":" not in target.split("/")[0]:
                self.add("write", resolve_path(target, cwd, self.home), name)
        elif name in ("tee", "touch", "mkdir"):
            for p in paths(_plain_args(args, ("-d", "-t", "-r", "-m", "--date", "--reference", "--mode"))):
                self.add("write", p, name)
        elif name == "truncate":
            for p in paths(_plain_args(args, ("-s", "--size", "-r", "--reference"))):
                self.add("write", p, name)
        elif name in ("chmod", "chown", "chgrp"):
            plain = _plain_args(args, ("--reference",))
            for p in paths(plain[1:]):
                self.add("write", p, name)
        elif name == "sed":
            if any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args):
                has_script_opt = any(a in ("-e", "-f", "--expression", "--file") for a in args)
                plain = _plain_args(args, ("-e", "-f", "--expression", "--file"))
                for p in paths(plain if has_script_opt else plain[1:]):
                    self.add("write", p, "sed -i")
        elif name == "dd":
            for a in args:
                if a.startswith("of="):
                    self.add("write", resolve_path(a[3:], cwd, self.home), "dd")
        elif name == "find":
            if "-delete" in args:
                starts = []
                for a in args:
                    if a.startswith("-") or a in ("(", "!"):
                        break
                    starts.append(a)
                for p in paths(starts or ["."]):
                    self.add("delete", p, "find -delete")
        return cwd

    def _git(self, args: list[str], cwd: str) -> None:
        d = cwd
        bypass = ""
        i = 0
        while i < len(args):
            a = args[i]
            if a == "-C" and i + 1 < len(args):
                d = resolve_path(args[i + 1], d, self.home)
                i += 2
            elif a == "-c" and i + 1 < len(args):
                if args[i + 1].lower().startswith("core.hookspath"):
                    bypass = "git -c core.hooksPath"
                i += 2
            elif a.startswith("--work-tree="):
                d = resolve_path(a.split("=", 1)[1], d, self.home)
                i += 1
            elif a in _GIT_VALUE_OPTS:
                i += 2
            elif a.startswith("-"):
                i += 1
            else:
                break
        sub = args[i] if i < len(args) else ""
        rest = args[i + 1:]
        if "--no-verify" in rest or (sub == "commit" and _commit_skips_hooks(rest)):
            bypass = f"git {sub} --no-verify"
        if sub == "config" and any("hookspath" in a.lower() for a in rest):
            bypass = "git config core.hooksPath"
        if bypass:
            self.add("bypass", d, bypass)
        if sub:
            self.add("git", d, f"git {sub}" + (f" {rest[0]}" if sub in ("worktree", "stash", "branch") and rest else ""),
                     _git_class(sub, rest))


def collect_touches(hook: dict[str, Any], gmap: GateMap) -> list[Touch]:
    """Everything this tool call would change, located against the map."""
    tool = str(hook.get("tool_name") or "")
    ti = hook.get("tool_input") if isinstance(hook.get("tool_input"), dict) else {}
    cwd = str(hook.get("cwd") or os.getcwd())
    touches: list[Touch] = []
    if tool in FILE_TOOLS:
        raw = ti.get(FILE_TOOLS[tool]) or ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
        if raw:
            touches.append(Touch("write", resolve_path(str(raw), cwd, gmap.home), tool))
    elif tool == "Bash":
        an = _Analysis(gmap, gmap.home)
        an.run(str(ti.get("command") or ""), cwd)
        touches = an.touches
    if tool in (FILES_TOOL, "Bash"):
        for key, kind in (("paths", "write"), ("deleted_paths", "delete")):
            for raw in ti.get(key) if isinstance(ti.get(key), list) else []:
                if isinstance(raw, str) and raw.strip():
                    touches.append(Touch(kind, resolve_path(raw, cwd, gmap.home), "patch" if tool == "Bash" else tool))
    for t in touches:
        t.root = gmap.locate(t.path)
        if t.kind in ("write", "delete", "mention") or (t.kind == "git" and t.git_class != "read"):
            hit = gmap.protected_hit(t.path)
            # A project's own notes folder may sit inside the board's home
            # (the default state_dir does): there the project's rules apply.
            inner_state = t.root is not None and t.root.kind == "state" and hit and len(t.root.path) > len(hit[0])
            if hit and not inner_state:
                t.protected = hit[0]
        if t.kind in ("write", "delete") and t.root is not None and t.root.tier != "free" and _in_git_dir(t.path):
            t.internal = True
    return touches


def touch_mode(t: Touch, gmap: GateMap) -> str:
    """off / observe / enforce: how firmly this touch is held."""
    if t.protected:
        return gmap.strictest_mode()
    if t.root is not None and t.root.tier != "free":
        return t.root.mode
    return "off"


def needs_board(touches: list[Touch], gmap: GateMap) -> bool:
    return any(touch_mode(t, gmap) != "off" for t in touches)


# ── decisions ────────────────────────────────────────────────────────
@dataclass
class Decision:
    action: str = "allow"        # allow | deny
    rule: str = ""               # short code: PROTECTED, LOCK, NO_TICKET ...
    reason: str = ""             # what the agent is told
    path: str = ""
    project_id: str | None = None
    mode: str = "off"            # the mode that governed the deciding touch
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "rule": self.rule, "reason": self.reason, "path": self.path,
                "project_id": self.project_id, "mode": self.mode, "detail": self.detail}


def _deny(t: Touch, gmap: GateMap, rule: str, reason: str) -> Decision:
    return Decision("deny", rule, reason, t.path, t.root.project_id if t.root else None, touch_mode(t, gmap), t.detail)


def _rel(path: str, root: Root) -> str:
    rel = os.path.relpath(path, root.path)
    if root.live_subdir and root.kind in ("live", "worktree"):
        rel = f"{root.live_subdir.strip('/')}/{rel}"
    return rel


def _judge(t: Touch, gmap: GateMap, ctx: Any) -> Decision | None:
    """None means this touch is fine."""
    if touch_mode(t, gmap) == "off":
        return None
    if t.protected:
        return _deny(t, gmap, "PROTECTED",
                     f"Denied: {t.path} is part of the board's own enforcement ({t.protected}). Agents do not "
                     "change it. If it must change, ask the Owner (`nyx-board owner gate-off`).")
    r = t.root
    assert r is not None
    pid = r.project_id
    if t.internal:
        return _deny(t, gmap, "GIT_INTERNAL",
                     f"Denied: {t.path} is inside a .git directory of project {pid}. Use git commands, "
                     "not direct edits; hooks and config there belong to the board.")
    if t.kind == "root":
        return _deny(t, gmap, "ROOT",
                     f"Denied (Rule 7): `{t.detail}` changes the system as root. Agents never run it: stage a "
                     "reversible script for the Owner with board_stage_root_script.")
    if t.kind == "bypass":
        return _deny(t, gmap, "HOOK_BYPASS",
                     f"Denied: `{t.detail}` skips the board's checks. Run the command without it.")
    if t.kind == "mention":
        return None
    if t.kind == "git" and t.git_class == "read":
        return None

    sess = getattr(ctx, "session", None)
    is_head = pid in getattr(ctx, "head_projects", ())
    tickets = [tk for tk in getattr(ctx, "tickets", ()) if tk.get("project_id") == pid]
    builders = [tk for tk in tickets if tk.get("role") == "builder"]
    mine = None
    for tk in builders:
        wt = tk.get("worktree_path") or ""
        if wt and within(t.path, wt) and (mine is None or len(wt) > len(mine["worktree_path"])):
            mine = tk

    if sess is None:
        return _deny(t, gmap, "NOT_SIGNED_IN",
                     f"Denied: this session is not signed in to the board, and {t.path} belongs to project {pid}. "
                     "Run `nyx-board session start` (it prints the rules), then retry.")

    def locks(ticket_id: str | None, deleted: bool, scoped: bool = True) -> Decision | None:
        ok, msg = ctx.check_paths(r, [_rel(t.path, r)], ticket_id=ticket_id, deleted=deleted, scoped=scoped)
        if ok:
            return None
        tail = (f" Your ticket {ticket_id} does not cover it." if ticket_id and scoped else "")
        return _deny(t, gmap, "LOCK", f"Denied: {msg}{tail} Propose the change with board_propose instead.")

    if t.kind == "git":
        if r.tier == "light":
            return None
        if t.git_class == "delete":
            return _deny(t, gmap, "DELETE",
                         f"Denied (Rule 5): `{t.detail}` deletes a branch, worktree or ref in project {pid}. "
                         "Archive instead, or ask the Owner for an approve_delete token.")
        if t.git_class == "push":
            if is_head:
                return None
            return _deny(t, gmap, "PUSH",
                         "Denied: workers never push. Submit your commit with board_submit_build; "
                         "the Head lands verified work.")
        if mine is not None or is_head:
            return None
        if r.kind in ("repo", "live"):
            return _deny(t, gmap, "MAIN_CHECKOUT",
                         f"Denied: `{t.detail}` would change the main checkout of {pid} ({r.path}). "
                         "Work in your ticket's worktree; only verified work lands here.")
        return _deny(t, gmap, "NO_TICKET",
                     f"Denied: `{t.detail}` in {t.path}: no active builder ticket of yours covers this worktree. "
                     "Take your assigned ticket first (board_take_ticket).")

    # file writes and deletions
    deleted = t.kind == "delete"
    if r.kind == "state":
        # the project's notes and scratch folder: open to any signed-in
        # session, but the path locks still hold there
        return locks(builders[0]["id"] if builders else None, False, scoped=False)
    if r.tier == "light":
        return locks(None, False)
    if mine is not None:
        return locks(mine["id"], False)
    if r.kind in ("repo", "live"):
        return _deny(t, gmap, "MAIN_CHECKOUT",
                     f"Denied: {t.path} is in the main checkout of {pid}. Work in your ticket's worktree; "
                     "only verified work lands here.")
    if is_head:
        return locks(None, deleted)
    if builders:
        tk = builders[0]
        return _deny(t, gmap, "OUT_OF_SCOPE",
                     f"Denied: {t.path} is outside your ticket {tk['id']} (worktree {tk.get('worktree_path')}). "
                     "Stay in your ticket, or propose the change with board_propose.")
    if tickets:
        return _deny(t, gmap, "VERIFIER",
                     f"Denied: you hold a verifier ticket ({tickets[0]['id']}); verifiers do not change project "
                     "files. Record findings with board_submit_verdict; working files go in the scratch folder.")
    return _deny(t, gmap, "NO_TICKET",
                 f"Denied: no active builder ticket of yours covers {t.path} (project {pid}). Take your "
                 "assigned ticket first (board_take_ticket), or propose the change with board_propose.")


def decide(touches: list[Touch], gmap: GateMap, ctx: Any) -> Decision:
    """The full decision, with the session's tickets and leases in hand."""
    worst: Decision | None = None
    for t in touches:
        d = _judge(t, gmap, ctx)
        if d is not None and (worst is None or _MODE_RANK[d.mode] > _MODE_RANK[worst.mode]):
            worst = d
    return worst or Decision("allow")


def decide_offline(touches: list[Touch], gmap: GateMap, why: str = "the board is unreachable") -> Decision:
    """The board cannot be asked: hold governed projects, leave the rest open."""
    worst: Decision | None = None
    for t in touches:
        mode = touch_mode(t, gmap)
        d: Decision | None = None
        if mode == "off":
            continue
        if t.protected:
            d = _judge(t, gmap, None)
        elif t.root is not None and t.root.tier == "governed" and not (
                t.kind == "mention" or (t.kind == "git" and t.git_class == "read")):
            d = _deny(t, gmap, "BOARD_DOWN",
                      f"Denied: {why}, and {t.path} belongs to governed project {t.root.project_id}. Start the "
                      "board (`nyx-board daemon start`) or ask the Owner (`nyx-board owner gate-off`).")
        if d is not None and (worst is None or _MODE_RANK[d.mode] > _MODE_RANK[worst.mode]):
            worst = d
    return worst or Decision("allow")


# ── the sign-in brief ────────────────────────────────────────────────
def render_brief(*, session_id: str, project: dict[str, Any] | None, rules: list[tuple[int, str]],
                 head: str = "", you: str = "", counts: str = "", limit: int = BRIEF_LIMIT) -> str:
    """The text an agent sees at sign-in. Never longer than `limit`."""
    if project is None:
        text = (f"NYXUS BOARD · session {session_id} · this folder is not a registered project.\n"
                "Board tickets are not needed here. Paths inside registered projects are still checked "
                "before any write; a refusal starts with \"Denied:\" and names the rule and the next step.")
        return text[:limit]

    def build(title_len: int, with_counts: bool) -> str:
        lines = [f"NYXUS BOARD · signed in as {session_id} · project {project['id']} "
                 f"({project.get('tier', 'governed')}, write gate: {project.get('mode', 'off')})"]
        if head:
            lines.append(head)
        if you:
            lines.append(you)
        lines.append("House rules:")
        for num, title in rules:
            t = title if len(title) <= title_len else title[:title_len - 1].rstrip() + "…"
            lines.append(f" {num:>2} {t}")
        lines.append("Writes are checked before they happen. A refusal starts with \"Denied:\" and names the rule "
                     "and the next step: do not retry it and do not work around it.")
        if with_counts and counts:
            lines.append(counts)
        return "\n".join(lines)

    for title_len, with_counts in ((90, True), (60, True), (44, True), (44, False), (28, False)):
        text = build(title_len, with_counts)
        if len(text) <= limit:
            return text
    return text[:limit]


# ── which session is calling: the process tree ───────────────────────
_NOT_A_HARNESS = _SHELLS | {"python", "python3", "nyx-board", "nyx-board-gate", "nyx-board-mcp", "env", "timeout",
                            "node_modules", "uv", "npx"}


class ProcTree:
    """Reads /proc on Linux, `ps` on macOS. Replaced by a fake in tests."""

    def __init__(self, platform: str | None = None, run=None) -> None:
        self.platform = platform if platform is not None else sys.platform
        self._run = run           # macOS: argv -> stdout or None (protocol._run_tool by default)

    def stat(self, pid: int) -> tuple[int, str, str] | None:
        """(parent pid, start time, command name) of a process, or None."""
        if getattr(self, "platform", sys.platform) == "darwin":
            return self._darwin_stat(pid)
        try:
            with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except (OSError, ValueError):
            return None
        close = raw.rfind(")")
        if close < 0:
            return None
        comm = raw[raw.find("(") + 1:close]
        rest = raw[close + 2:].split()
        if len(rest) < 20:
            return None
        return int(rest[1]), rest[19], comm

    def _darwin_stat(self, pid: int) -> tuple[int, str, str] | None:
        """`ps -o ppid=,lstart=,comm= -p PID`: one line, "PPID Wkd Mon DD HH:MM:SS YYYY /path/to/comm".

        lstart is always five fields, so it is the start time that tells a
        recycled pid apart, as the /proc start time does on Linux.
        """
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return None
        if pid <= 0:
            return None
        run = getattr(self, "_run", None)
        if run is None:
            from .protocol import _run_tool
            run = _run_tool
        out = run(["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)])
        if not out:
            return None
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if len(lines) != 1:
            return None
        parts = lines[0].split(None, 6)
        if len(parts) != 7 or not parts[0].isdigit() or not re.fullmatch(r"\d{1,2}:\d{2}:\d{2}", parts[4]):
            return None
        start = " ".join(parts[1:6])
        comm = os.path.basename(parts[6].strip()).lstrip("-")   # "-zsh" is a login shell
        return int(parts[0]), start, comm

    def ancestry(self, pid: int | None) -> list[tuple[int, str, str]]:
        """[(pid, start time, command name)] from the process up to init."""
        out: list[tuple[int, str, str]] = []
        seen: set[int] = set()
        cur = int(pid) if pid else 0
        while cur > 1 and cur not in seen and len(out) < 64:
            seen.add(cur)
            st = self.stat(cur)
            if st is None:
                break
            out.append((cur, st[1], st[2]))
            cur = st[0]
        return out

    def alive(self, pid: int | None, start: str | None) -> bool:
        if not pid:
            return False
        st = self.stat(int(pid))
        return st is not None and (not start or st[1] == str(start))


def pick_harness(chain: list[tuple[int, str, str]]) -> tuple[int, str, str] | None:
    """The agent program in a process chain: the nearest ancestor that is
    not a shell, an interpreter or the board's own command; failing that,
    the outermost shell."""
    outer_shell = None
    for pid, start, comm in chain[1:]:
        name = comm.strip().lower()
        if name in _SHELLS:
            outer_shell = (pid, start, comm)
        if name in _NOT_A_HARNESS or re.fullmatch(r"python[0-9.]*", name) or name.startswith("systemd"):
            continue
        return pid, start, comm
    # Nothing but shells above the caller (a script, a cron job): the
    # outermost shell stands for the session.
    return outer_shell
