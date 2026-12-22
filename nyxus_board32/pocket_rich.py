"""Nyxus Pocket v2, the rich views: commit diffs, proposal cards, sparklines.

pocket.py owns the server, the PIN and the page. This module owns three
read-only views and nothing else, behind one function:

    handle_rich_route(path, query, ctx)  →  (status, body, content type), or None if not ours

    /api/diff?project=&sha=              one commit, as data
    /api/proposals?project=              agent proposals, grouped, as data
    /api/sparklines                      machine vitals and landing velocity, as data
    /fragment/diff, /fragment/proposals, /fragment/sparklines    the same three, as HTML

docs/POCKET-V2.md has the wire-in for pocket.py. The caller must have checked
the host and the signed-in session first: nothing here does.

What it keeps to

  * Read-only. Git is only ever asked to `show` one commit, whose name must be
    7 to 40 hex digits. No shell is involved, and a repository's own config
    cannot make the read start another program or reach the network.
  * Bounded. A diff stops at 128 KB or 2,000 lines and says so; git is not
    left running, and the rest is never held in memory.
  * Everything that came from a commit, a file or an agent is HTML-escaped.
    Invisible and text-reordering characters are shown as what they are.
  * No inline style and no inline script: Pocket's Content-Security-Policy
    forbids both. Colours live in POCKET_RICH_CSS or in SVG attributes.
  * Private locked folders and files are never read out. Unlock-token strings
    are never sent.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import weakref
from collections import deque
from datetime import datetime
from typing import Callable
from urllib.parse import parse_qs, urlencode

from . import gitstat, privlocks
from .board import cli_path
from .projects import path_locked
from .textutil import ago, clean, parse_ts

MAX_DIFF_BYTES = 128 * 1024
MAX_DIFF_LINES = 2000
MAX_LINE_CHARS = 1000
GIT_TIMEOUT = 10.0
CARDS_PER_GROUP = 40

JSON_TYPE = "application/json"
HTML_TYPE = "text/html; charset=utf-8"

_SHA = re.compile(r"[0-9a-fA-F]{7,40}")
_TOKEN = re.compile(r"\bunlk_[A-Za-z0-9_-]+")
# Controls (not tab or newline), zero-width and direction marks: a reviewer must be able to see them.
_UNSEEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff]")


class RichError(Exception):
    """Something to tell the phone, with the HTTP status that goes with it."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ── text ─────────────────────────────────────────────────────────────
def safe_text(s: object) -> str:
    """Text as it may leave this machine: no token strings, and nothing invisible left invisible."""
    if s is None:
        return ""
    s = _TOKEN.sub("unlk_[hidden]", str(s))
    return _UNSEEN.sub(lambda m: "␍" if m.group() == "\r" else f"‹U+{ord(m.group()):04X}›", s)


def esc(s: object) -> str:
    """safe_text, escaped for an HTML element or a quoted attribute."""
    return html.escape(safe_text(s), quote=True)


def _when(epoch: float | None) -> str:
    return f"{ago(time.time() - epoch)} ago" if epoch else ""


# ── 1. commit diffs ──────────────────────────────────────────────────
def valid_sha(sha: object) -> str | None:
    """The SHA in lower case, or None for anything that is not 7 to 40 hex digits and nothing else."""
    return sha.lower() if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def _git(repo: str, args: list[str], cap: int) -> tuple[int, bytes, bool]:
    """Run one git command and read at most `cap` bytes of it: (exit code, output, was it cut short)."""
    exe = gitstat._git()
    if not exe:
        raise RichError(503, "git is not installed on this computer")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}     # GIT_DIR and friends must not redirect this
    env.update(gitstat._ENV, GIT_NO_LAZY_FETCH="1", GIT_CEILING_DIRECTORIES=os.path.dirname(os.path.abspath(repo)))
    cmd = [exe, "-C", repo, "--no-pager", "--no-replace-objects", *gitstat._SAFE, "-c", "core.quotePath=false",
           "-c", "log.showRoot=true", "-c", "protocol.allow=never", *args]
    late = threading.Event()
    with tempfile.TemporaryFile() as err:
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, env=env, shell=False)
        except OSError as e:
            raise RichError(503, "git could not be started") from e

        def expire() -> None:
            late.set()
            p.kill()
        timer = threading.Timer(GIT_TIMEOUT, expire)
        timer.start()
        try:
            out = p.stdout.read(cap + 1)
            cut = len(out) > cap
            if cut:
                p.kill()            # our own child: enough has been read
            p.stdout.close()
            rc = p.wait()
        finally:
            timer.cancel()
    if late.is_set():
        raise RichError(504, "git took too long to read that commit")
    return (0 if cut else rc), out[:cap], cut


# Every option a repository's config could otherwise change, said out loud.
_SHOW = ["show", "--no-color", "--no-ext-diff", "--no-textconv", "--no-show-signature", "--no-notes",
         "--encoding=UTF-8", "--diff-merges=first-parent"]
_DIFF = ["--find-renames", "--no-relative", "--submodule=short", "-O/dev/null"]


def _check_repo(repo: str) -> None:
    if path_locked(repo):
        raise RichError(403, "that folder is locked")
    dot = os.path.join(repo, ".git")
    if path_locked(dot):
        raise RichError(403, "that folder is locked")
    if not os.path.exists(dot):
        raise RichError(404, "that project is not a git repository")
    if os.path.isfile(dot):             # a worktree: the real repository is wherever this points
        try:
            with open(dot, encoding="utf-8", errors="replace") as f:
                target = f.readline(4096).partition("gitdir:")[2].strip()
        except OSError as e:
            raise RichError(404, "that project's git folder cannot be read") from e
        if path_locked(os.path.join(repo, target)):
            raise RichError(403, "that folder is locked")


def _numstat(raw: bytes) -> list[dict]:
    """`git show --numstat -z` → every changed file with its line counts (None for a binary file)."""
    fields = raw.decode("utf-8", "replace").split("\0")
    out, i = [], 0
    while i < len(fields):
        parts = fields[i].lstrip("\n").split("\t", 2)
        i += 1
        if len(parts) != 3:
            continue
        ins, dele, path = parts
        old = ""
        if not path:                    # a rename: the two names follow
            if i + 1 >= len(fields):
                break
            old, path = fields[i], fields[i + 1]
            i += 2
        out.append({"path": path, "old_path": old, "ins": int(ins) if ins.isdigit() else None,
                    "del": int(dele) if dele.isdigit() else None})
    return out


_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(name: str) -> str:
    """A path as git prints it: plain, or "quoted\\twith\\303\\251scapes"."""
    if len(name) < 2 or name[0] != '"' or name[-1] != '"':
        return name

    def one(m: re.Match) -> bytes:
        c = m.group(1).decode()
        return bytes([int(c, 8) & 255 if c.isdigit() else _ESCAPES[c]])
    return re.sub(rb'\\([0-7]{3}|[abtnvfr"\\])', one, name[1:-1].encode()).decode("utf-8", "replace")


def _side(name: str, prefix: str) -> str:
    name = _unquote(name[:-1] if name.endswith("\t") else name)
    return "" if name == "/dev/null" else name[len(prefix):] if name.startswith(prefix) else name


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)", re.S)


def parse_unified_diff(text: str) -> list[dict]:
    """`git show --patch` output → files, each with its hunks and numbered lines.

    Hunk bodies are read by the counts in their @@ line, so a removed line that
    itself starts with "-- " is never mistaken for a file header.
    """
    files: list[dict] = []
    f: dict | None = None
    hunk: dict | None = None
    old = new = old_left = new_left = 0
    for line in text.split("\n"):
        if hunk is not None and (old_left > 0 or new_left > 0):
            mark, body = (line[0], line[1:]) if line else (" ", "")
            if mark == "+":
                hunk["lines"].append({"t": "+", "old": None, "new": new, "text": body})
                new, new_left = new + 1, new_left - 1
                f["ins"] += 1
            elif mark == "-":
                hunk["lines"].append({"t": "-", "old": old, "new": None, "text": body})
                old, old_left = old + 1, old_left - 1
                f["del"] += 1
            elif mark == " ":
                hunk["lines"].append({"t": " ", "old": old, "new": new, "text": body})
                old, new, old_left, new_left = old + 1, new + 1, old_left - 1, new_left - 1
            elif mark == "\\":
                hunk["lines"].append({"t": "\\", "old": None, "new": None, "text": body.strip()})
            continue
        if line.startswith("diff --git "):
            names = line[11:]           # "a/NAME b/NAME": both halves the same unless renamed, and then other lines say so
            f = {"path": _side(names[(len(names) - 1) // 2 + 1:], "b/"), "old_path": "", "status": "modified",
                 "ins": 0, "del": 0, "binary": False, "partial": False, "locked": False, "hunks": []}
            files.append(f)
            hunk = None
        elif f is None:
            continue
        elif m := _HUNK.fullmatch(line):
            old, new = int(m[1]), int(m[3])
            old_left = int(m[2]) if m[2] is not None else 1
            new_left = int(m[4]) if m[4] is not None else 1
            hunk = {"old": old, "new": new, "section": m[5].strip(), "lines": []}
            f["hunks"].append(hunk)
        elif hunk is not None:
            if line.startswith("\\"):
                hunk["lines"].append({"t": "\\", "old": None, "new": None, "text": line[1:].strip()})
        elif line.startswith("--- "):
            f["path"] = _side(line[4:], "a/") or f["path"]
        elif line.startswith("+++ "):
            f["path"] = _side(line[4:], "b/") or f["path"]
        elif line.startswith("new file mode"):
            f["status"] = "added"
        elif line.startswith("deleted file mode"):
            f["status"] = "deleted"
        elif line.startswith(("rename from ", "copy from ")):
            f["old_path"] = _unquote(line.split(" from ", 1)[1])
            f["status"] = "renamed" if line.startswith("rename") else "copied"
        elif line.startswith(("rename to ", "copy to ")):
            f["path"] = _unquote(line.split(" to ", 1)[1])
        elif line.startswith("new mode") and f["status"] == "modified":
            f["status"] = "mode"
        elif line.startswith(("Binary files ", "GIT binary patch")):
            f["binary"] = True
    for f in files:
        if f["status"] == "mode" and (f["hunks"] or f["binary"]):
            f["status"] = "modified"
    return files


def get_commit_diff(repo: str, sha: str, *, max_bytes: int = MAX_DIFF_BYTES, max_lines: int = MAX_DIFF_LINES) -> dict:
    """One commit of a repository, as data. Raises RichError.

    The totals and the file list always cover the whole commit. Only the
    patch text is cut at the caps, and `truncated` says so.
    """
    want = valid_sha(sha)
    if not want:
        raise RichError(400, "a commit is named by 7 to 40 hex digits")
    _check_repo(repo)
    rc, raw, _ = _git(repo, [*_SHOW, "--no-patch", "--format=%H%x00%h%x00%an%x00%aI%x00%P%x00%s%x00%b", want + "^{commit}", "--"],
                      64 * 1024)
    head = raw.decode("utf-8", "replace").split("\0", 6)
    # git would also accept a branch that happens to be called "deadbee": only the commit itself will do.
    if rc != 0 or len(head) != 7 or not head[0].startswith(want):
        raise RichError(404, "no such commit in this project (or that short SHA fits more than one)")
    full, short, author, date, parents, subject, body = head

    rc, raw, capped = _git(repo, [*_SHOW, *_DIFF, "--format=", "--numstat", "-z", full, "--"], 512 * 1024)
    if rc != 0:
        raise RichError(502, "git could not list that commit's files")
    stats = _numstat(raw[:raw.rfind(b"\0") + 1] if capped else raw)
    rc, raw, cut = _git(repo, [*_SHOW, *_DIFF, "--format=", "--patch", "--unified=3", "--inter-hunk-context=0",
                               "--src-prefix=a/", "--dst-prefix=b/", full, "--"], max_bytes)
    if rc != 0:
        raise RichError(502, "git could not read that commit's changes")
    if cut:
        raw = raw[:raw.rfind(b"\n") + 1]        # never half a line, nor half a character
    lines = raw.decode("utf-8", "replace").removesuffix("\n").split("\n")
    if len(lines) > max_lines:
        lines, cut = lines[:max_lines], True

    files = parse_unified_diff("\n".join(lines))
    counts = {s["path"]: s for s in stats}
    if cut and files:                   # cut inside the last file, or cleanly between two?
        last, s = files[-1], counts.get(files[-1]["path"])
        last["partial"] = s is None or (last["ins"], last["del"]) != (s["ins"] or 0, s["del"] or 0)
    for f in files:
        s = counts.get(f["path"])
        if f["partial"] and s:
            f["ins"], f["del"] = s["ins"] or 0, s["del"] or 0
        if privlocks.is_locked_text(f["path"]) or privlocks.is_locked_text(f["old_path"]):
            f["locked"], f["hunks"] = True, []
        for h in f["hunks"]:
            h["section"] = safe_text(h["section"])
            for ln in h["lines"]:
                t = safe_text(ln["text"])
                ln["text"] = t if len(t) <= MAX_LINE_CHARS else f"{t[:MAX_LINE_CHARS]} … (+{len(t) - MAX_LINE_CHARS} characters)"
    shown = {f["path"] for f in files}
    return {
        "sha": full, "short": short, "author": safe_text(author), "date": date, "parents": parents.split(),
        "subject": safe_text(subject), "body": safe_text(body.strip()[:8000]),
        "stats": {"files": len(stats), "ins": sum(s["ins"] or 0 for s in stats), "del": sum(s["del"] or 0 for s in stats),
                  "capped": capped},
        "files": files,
        "omitted": [{"path": s["path"], "ins": s["ins"], "del": s["del"]} for s in stats if s["path"] not in shown] if cut else [],
        "truncated": cut, "max_bytes": max_bytes, "max_lines": max_lines,
    }


# Syntax colours: one line at a time, from a small lexer per family of languages.
_KW = {
    "py": "and as assert async await break case class continue def del elif else except finally for from global if import in "
          "is lambda match nonlocal not or pass raise return try while with yield None True False self",
    "js": "async await break case catch class const continue default delete do else export extends finally for from function "
          "if import in instanceof interface let new of property readonly return signal static super switch this throw try "
          "type typeof var void while yield null undefined true false",
    "c": "alignas auto bool break case catch char class const constexpr continue default defer do double else enum extern "
         "false final float fn for func go goto if impl import int interface let long loop match mod move mut namespace new "
         "nil null nullptr package private protected pub public return self short signed sizeof static struct super switch "
         "template this throw trait true try type typedef typename union unsafe unsigned use using var virtual void while",
    "sh": "if then else elif fi for while until do done case esac in function return local export readonly set unset exit "
          "trap shift source exec eval break continue",
    "conf": "true false null yes no on off",
}
_KEYWORDS = {k: frozenset(v.split()) for k, v in _KW.items()}
_EXT = {"py": "py", "pyi": "py", "js": "js", "mjs": "js", "ts": "js", "tsx": "js", "jsx": "js", "qml": "js",
        "c": "c", "h": "c", "cc": "c", "cpp": "c", "hpp": "c", "rs": "c", "go": "c", "java": "c", "kt": "c", "swift": "c",
        "sh": "sh", "bash": "sh", "zsh": "sh", "fish": "sh", "json": "conf", "toml": "conf", "yaml": "conf", "yml": "conf",
        "ini": "conf", "conf": "conf", "service": "conf"}
_QUOTED = r'"(?:\\.|[^"\\])*"?|' + r"'(?:\\.|[^'\\])*'?"
_REST = r"|(?P<n>\b\d[\w.]*)|(?P<w>[A-Za-z_]\w*)"
_HASHED = re.compile(rf"(?P<c>(?<!\S)\#.*)|(?P<s>{_QUOTED}){_REST}", re.S)
_SLASHED = re.compile(rf"(?P<c>//.*|/\*.*?(?:\*/|$))|(?P<s>{_QUOTED}|`(?:\\.|[^`\\])*`?){_REST}", re.S)


def language(path: str) -> str:
    return _EXT.get(os.path.splitext(path)[1][1:].lower(), "")


def highlight(text: str, lang: str) -> str:
    """One line of code as escaped HTML with <b class="rx-…"> around comments, strings, numbers and keywords."""
    if lang not in _KEYWORDS:
        return esc(text)
    out, at = [], 0
    for m in (_SLASHED if lang in ("js", "c") else _HASHED).finditer(text):
        kind = m.lastgroup
        if kind == "w":
            if m.group() not in _KEYWORDS[lang]:
                continue
            kind = "k"
        out.append(f'{esc(text[at:m.start()])}<b class="rx-{kind}">{esc(m.group())}</b>')
        at = m.end()
    return "".join(out) + esc(text[at:])


def _ratio_svg(ins: int, dele: int) -> str:
    """How much of a change is additions, as a small two-colour bar."""
    total = ins + dele
    if not total:
        return ""
    w = max(2, min(46, round(48 * ins / total))) if ins and dele else 48 if ins else 0
    return (f'<svg class="rx-ratio" width="48" height="6" viewBox="0 0 48 6" aria-hidden="true">'
            f'<rect width="{w}" height="6" rx="2" fill="{COLORS["emerald"]}"/>'
            f'<rect x="{w and w + 1}" width="{max(0, 48 - (w and w + 1))}" height="6" rx="2" fill="#ff7eb6"/></svg>')


def _plus_minus(ins: int | None, dele: int | None) -> str:
    if ins is None and dele is None:
        return '<span class="f">binary</span>'
    return f'<span class="rx-ins">+{ins or 0}</span> <span class="rx-del">−{dele or 0}</span>'


def _file_html(f: dict, is_open: bool) -> str:
    lang = language(f["path"])
    was = f'<span class="f rx-was">was {esc(f["old_path"])}</span>' if f["old_path"] else ""
    badge = "" if f["status"] == "modified" else f'<span class="badge rx-st-{f["status"]}">{f["status"]}</span>'
    out = [f'<details class="rx-file" data-rx-key="{esc(f["path"])}"{" open" if is_open else ""}><summary>'
           f'<span class="rx-path">{esc(f["path"])}{was}</span>{badge}'
           f'<span class="rx-count">{_plus_minus(*((None, None) if f["binary"] else (f["ins"], f["del"])))}</span></summary>']
    if f["locked"]:
        out.append('<p class="s rx-note">A private locked path: its contents are not shown.</p>')
    elif f["binary"]:
        out.append('<p class="s rx-note">A binary file: nothing to show line by line.</p>')
    elif not f["hunks"]:
        out.append('<p class="s rx-note">' + ("Cut off here by the size limit." if f["partial"] else "No lines changed.") + "</p>")
    for h in f["hunks"]:
        out.append(f'<div class="rx-hunk">line {h["new"]}{" · " + esc(h["section"]) if h["section"] else ""}</div><div class="rx-code">')
        for ln in h["lines"]:
            if ln["t"] == "\\":
                out.append(f'<div class="rx-l rx-eof"><i></i><i></i><code>{esc(ln["text"])}</code></div>')
                continue
            kind = {"+": " rx-add", "-": " rx-rem"}.get(ln["t"], "")
            out.append(f'<div class="rx-l{kind}"><i>{ln["old"] or ""}</i><i>{ln["new"] or ""}</i>'
                       f'<code>{highlight(ln["text"], lang)}</code></div>')
        out.append("</div>")
    if f["partial"] and f["hunks"]:
        out.append('<p class="s rx-note">This file is cut off here by the size limit.</p>')
    return "".join(out) + "</details>"


def render_diff_html(diff: dict) -> str:
    """The commit as a header card and one collapsible card per file."""
    st = diff["stats"]
    try:
        d = datetime.fromisoformat(diff["date"])
        when = f"{d:%b} {d.day}, {d.year} {d.hour % 12 or 12}:{d:%M %p}"
    except ValueError:
        when = diff["date"]
    out = [f'<section class="rx-diff"><div class="card"><h2>COMMIT<span class="rx-mono">{esc(diff["short"])}</span></h2>'
           f'<div class="t">{esc(diff["subject"])}</div>'
           f'<div class="s">{esc(diff["author"])} · <time datetime="{esc(diff["date"])}">{esc(when)}</time></div>'
           f'<div class="rx-stat"><span>{"at least " if st["capped"] else ""}{st["files"]} file{"" if st["files"] == 1 else "s"}</span>'
           f'{_plus_minus(st["ins"], st["del"])}{_ratio_svg(st["ins"], st["del"])}</div>']
    if len(diff["parents"]) > 1:
        out.append('<div class="f">A merge: shown against its first parent.</div>')
    if diff["body"]:
        out.append(f'<details class="rx-more" data-rx-key=":message"><summary>Full message</summary><p>{esc(diff["body"])}</p></details>')
    out.append("</div>")
    if diff["truncated"]:
        out.append(f'<div class="card rx-cut" role="note"><div class="t">This diff is cut short</div><div class="s">Only the first '
                   f'{diff["max_bytes"] // 1024} KB or {diff["max_lines"]:,} lines are sent to the phone. The counts above cover the '
                   f'whole commit. To read all of it, on the computer: <code>git show {esc(diff["short"])}</code></div></div>')
    if not diff["files"] and not diff["omitted"]:
        out.append('<div class="card s">This commit changes no files.</div>')
    for i, f in enumerate(diff["files"]):
        size = sum(len(h["lines"]) for h in f["hunks"])
        out.append(_file_html(f, len(diff["files"]) == 1 or (i < 3 and size <= 200)))
    if diff["omitted"]:
        rows = "".join(f'<div class="row"><div class="grow s">{esc(o["path"])}</div><span class="rx-count">'
                       f'{_plus_minus(o["ins"], o["del"])}</span></div>' for o in diff["omitted"][:200])
        more = len(diff["omitted"]) - 200
        out.append(f'<div class="card"><h2>NOT SHOWN<span>{len(diff["omitted"])}</span></h2>{rows}'
                   + (f'<div class="f">and {more} more</div>' if more > 0 else "") + "</div>")
    return "".join(out) + "</section>"


# ── 2. proposals ─────────────────────────────────────────────────────
# The board's own five states, in the words the phone uses.
STATUSES = {"OPEN": "Reviewed by Head, waiting for you", "NEW": "New, not reviewed yet", "DEFERRED": "Deferred",
            "ACCEPTED": "Accepted", "REJECTED": "Rejected"}
_BOARD_STATUS = {"NEW": "NEW", "HEAD_REVIEWED": "OPEN", "DEFERRED": "DEFERRED", "OWNER_APPROVED": "ACCEPTED", "DISMISSED": "REJECTED"}
SEVERITIES = ("high", "med", "low")
_SEVERITY = {"critical": "high", "high": "high", "medium": "med", "med": "med", "low": "low"}
_PROPOSAL_ID = re.compile(r"PRP-[0-9]{1,12}")
_ADVICE = {"bring_to_owner": "bring to you", "defer": "defer", "dismiss": "dismiss"}


def decision_commands(proposal_id: str, status: str) -> list[dict]:
    """The commands that decide a proposal. They are for the computer: the board only takes them at a real terminal.

    Nothing is offered for an id that is not exactly PRP-<digits>, since this text is made to be pasted into a shell.
    """
    if status in ("ACCEPTED", "REJECTED") or not _PROPOSAL_ID.fullmatch(proposal_id):
        return []
    verbs = [("Approve", "approve"), ("Defer", "defer"), ("Dismiss", "dismiss")]
    return [{"label": label, "command": f"nyx-board decide-proposal {proposal_id} --decision {verb}"}
            for label, verb in verbs if not (verb == "defer" and status == "DEFERRED")]


def _proposal(p: dict) -> dict:
    raw = str(p.get("status") or "NEW").upper()
    status = _BOARD_STATUS.get(raw) or (raw if raw in STATUSES else "OPEN")      # an unknown state is shown, not hidden
    pid = str(p.get("id") or "?")
    text = lambda k: safe_text(p.get(k)).strip()          # noqa: E731
    return {
        "id": safe_text(pid), "status": status, "board_status": safe_text(raw),
        "severity": _SEVERITY.get(str(p.get("impact") or p.get("severity") or "").lower(), "med"),
        "title": text("title"), "summary": text("rationale") or text("summary"), "area": text("area"),
        "author": text("author_agent"), "model": text("author_model"), "task": text("related_task_id"),
        "promoted_task": text("promoted_task_id"), "head_advice": text("head_recommendation"),
        "head": text("head_reviewed_by"), "head_note": text("head_note"), "owner_note": text("owner_note"),
        "created": parse_ts(p.get("created_at")), "updated": parse_ts(p.get("updated_at")),
        "commands": decision_commands(pid, status),
    }


def _choices(value: object, known, what: str) -> set[str]:
    """A comma separated filter → the known values it names. Empty means no filter."""
    names = {x.strip().lower() for x in str(value or "").split(",") if x.strip()}
    by_low = {k.lower(): k for k in known}
    if names - set(by_low):
        raise RichError(400, f"{what} is one or more of: {', '.join(known)}")
    return {by_low[n] for n in names}


def normalize_proposals(raw: object, status: str = "", severity: str = "") -> dict:
    """`nyx-board --json proposals` → groups by status, the worst and newest first in each.

    `counts` covers everything, whatever the filters, so the filter chips can show it.
    """
    want_st, want_sev = _choices(status, STATUSES, "status"), _choices(severity, SEVERITIES, "severity")
    rows = raw.get("proposals") if isinstance(raw, dict) else raw
    items = [_proposal(p) for p in rows if isinstance(p, dict)] if isinstance(rows, list) else []
    items.sort(key=lambda p: (SEVERITIES.index(p["severity"]), -(p["created"] or 0)))
    kept = [p for p in items if (not want_st or p["status"] in want_st) and (not want_sev or p["severity"] in want_sev)]
    groups = [{"status": s, "label": label, "items": [p for p in kept if p["status"] == s]} for s, label in STATUSES.items()]
    return {"total": len(items), "matching": len(kept),
            "counts": {"status": {s: sum(p["status"] == s for p in items) for s in STATUSES},
                       "severity": {s: sum(p["severity"] == s for p in items) for s in SEVERITIES}},
            "filter": {"status": sorted(want_st), "severity": sorted(want_sev)},
            "groups": [g for g in groups if g["items"]]}


def _proposal_html(p: dict) -> str:
    meta = " · ".join(x for x in (esc(p["author"]), esc(p["model"]), esc(p["task"]), _when(p["created"])) if x)
    out = [f'<article class="card rx-prp rx-sev-{p["severity"]}"><div class="rx-top"><span class="rx-mono">{esc(p["id"])}</span>'
           f'<span class="badge rx-b-{p["severity"]}">{p["severity"]}</span></div>'
           f'<div class="t">{esc(p["title"])}</div><div class="f">{meta}</div>']
    if p["area"]:
        out.append(f'<div class="s rx-area">{esc(p["area"])}</div>')
    if len(p["summary"]) > 260:
        out.append(f'<details class="rx-more" data-rx-key="{esc(p["id"])}"><summary><span>{esc(p["summary"][:220].rsplit(" ", 1)[0])}… '
                   f'<b>Read all</b></span></summary><p>{esc(p["summary"])}</p></details>')
    elif p["summary"]:
        out.append(f'<p class="rx-text">{esc(p["summary"])}</p>')
    if p["head_note"] or p["head_advice"]:
        advice = esc(_ADVICE.get(p["head_advice"], p["head_advice"]))
        out.append(f'<div class="rx-say"><span class="f">Head{" says: " + advice if advice else ""}</span><p>{esc(p["head_note"])}</p></div>')
    if p["owner_note"]:
        out.append(f'<div class="rx-say"><span class="f">Your note</span><p>{esc(p["owner_note"])}</p></div>')
    if p["promoted_task"]:
        out.append(f'<div class="s">Became task {esc(p["promoted_task"])}</div>')
    if p["commands"]:
        rows = "".join(f'<div class="rx-cmd"><code>{esc(c["command"])}</code><button class="small" type="button" '
                       f'data-rx-copy="{esc(c["command"])}" aria-label="Copy the {c["label"].lower()} command">Copy</button></div>'
                       for c in p["commands"])
        out.append(f'<details class="rx-more" data-rx-key="{esc(p["id"])}:cmd"><summary>Decide it on the computer</summary>{rows}</details>')
    return "".join(out) + "</article>"


def render_proposals_html(data: dict, project: str = "") -> str:
    """Filter chips, then one group per status. What is already decided starts folded."""
    on_st, on_sev = data["filter"]["status"], data["filter"]["severity"]

    def chip(label: str, st: str, sev: str, on: bool) -> str:
        q = urlencode([(k, v) for k, v in (("project", project), ("status", st), ("severity", sev)) if v])
        href = esc("/fragment/proposals" + ("?" + q if q else ""))
        return f'<a class="chip{" rx-on" if on else ""}" href="{href}" data-rx-load{" aria-current=true" if on else ""}>{esc(label)}</a>'
    st_now, sev_now = ",".join(on_st), ",".join(on_sev)
    out = ['<section class="rx-prps"><div class="rx-chips">', chip(f"All {data['total']}", "", sev_now, not on_st)]
    out += [chip(f"{s.capitalize()} {n}", s, sev_now, s in on_st) for s, n in data["counts"]["status"].items() if n or s in on_st]
    out += ['</div><div class="rx-chips">', chip("Any severity", st_now, "", not on_sev)]
    out += [chip(f"{s} {n}", st_now, s, s in on_sev) for s, n in data["counts"]["severity"].items() if n or s in on_sev]
    out.append("</div>")
    if not data["groups"]:
        out.append(f'<div class="card s">{"No proposal matches this filter." if data["total"] else "No proposals on this project."}</div>')
    for g in data["groups"]:
        is_open = g["status"] in ("OPEN", "NEW") or bool(on_st)
        more = len(g["items"]) - CARDS_PER_GROUP
        out.append(f'<details class="rx-group" data-rx-key="group:{g["status"]}"{" open" if is_open else ""}><summary>{esc(g["label"])}'
                   f'<span>{len(g["items"])}</span></summary>' + "".join(_proposal_html(p) for p in g["items"][:CARDS_PER_GROUP])
                   + (f'<div class="card s">and {more} more: filter by severity, or see them all on the computer.</div>' if more > 0 else "")
                   + "</details>")
    return "".join(out) + "</section>"


# ── 3. sparklines ────────────────────────────────────────────────────
# Checked against the card colour #150613: 3:1 contrast, and told apart with colour-blind vision.
COLORS = {"plum": "#c93b84", "cyan": "#1c9ad6", "emerald": "#35b862"}
MAX_POINTS = 180


def _finite(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        v = float(v)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def series_stats(values) -> dict:
    """{"min", "max", "current"} of the real numbers in a series; all None when there are none."""
    nums = [n for n in map(_finite, values or []) if n is not None]
    return {"min": min(nums), "max": max(nums), "current": nums[-1]} if nums else {"min": None, "max": None, "current": None}


def _thin(nums: list[float], limit: int) -> list[float]:
    """At most `limit` points. Each slice keeps its extreme, so a spike is never averaged away; the last point is kept as is."""
    if len(nums) <= limit:
        return nums
    mid = sum(nums) / len(nums)
    n, body = limit - 1, nums[:-1]
    return [max(body[i * len(body) // n:(i + 1) * len(body) // n], key=lambda v: abs(v - mid)) for i in range(n)] + [nums[-1]]


def _smooth(pts: list[tuple[float, float]]) -> str:
    """A curve through every point that never swings above or below its neighbours (monotone cubic)."""
    n = len(pts)
    step = pts[1][0] - pts[0][0]
    d = [(pts[i + 1][1] - pts[i][1]) / step for i in range(n - 1)]
    m = [d[0], *(0.0 if d[i - 1] * d[i] <= 0 else 2 * d[i - 1] * d[i] / (d[i - 1] + d[i]) for i in range(1, n - 1)), d[-1]]
    out = [f"M{pts[0][0]:.1f} {pts[0][1]:.1f}"]
    for i in range(n - 1):
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        out.append(f"C{x0 + step / 3:.1f} {y0 + m[i] * step / 3:.1f} {x1 - step / 3:.1f} {y1 - m[i + 1] * step / 3:.1f} {x1:.1f} {y1:.1f}")
    return "".join(out)


def render_sparkline_svg(values, *, color: str = "plum", label: str = "", lo: float | None = None, hi: float | None = None,
                         width: int = 240, height: int = 48) -> str:
    """A series as one self-contained inline SVG. It stretches to its container and needs no script or style.

    lo and hi fix the scale (0 and 100 for a percentage). Without them it runs from the lowest to the highest value.
    """
    ink = COLORS.get(color, COLORS["plum"])
    nums = [n for n in map(_finite, values or []) if n is not None]
    st, nums = series_stats(nums), _thin(nums, MAX_POINTS)
    says = f"{label or 'trend'}: " + (f"now {st['current']:.4g}, lowest {st['min']:.4g}, highest {st['max']:.4g}" if nums else "no readings yet")
    pad, base = 5.0, height - 5.0
    line = 'fill="none" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke"'
    out = [f'<svg class="rx-spark" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{esc(says)}" width="100%" height="{height}" '
           f'viewBox="0 0 {width} {height}" preserveAspectRatio="none"><title>{esc(says)}</title>'
           f'<path d="M0 {base:.1f}H{width}" stroke="#3a0c27" stroke-width="1" {line}/>']
    if nums:
        low = st["min"] if lo is None else lo
        high = st["max"] if hi is None else hi
        # A flat series with no fixed scale runs through the middle: it has no low or high to sit at.
        ys = [base - (min(max((v - low) / (high - low), 0.0), 1.0) if high > low else 0.5) * (base - pad) for v in nums]
        x0, x1 = pad, width - pad
        if len(nums) > 1:
            curve = _smooth([(x0 + (x1 - x0) * i / (len(ys) - 1), y) for i, y in enumerate(ys)])
            out.append(f'<path d="{curve}V{base:.1f}H{x0:.1f}Z" fill="{ink}" fill-opacity=".12"/>'
                       f'<path d="{curve}" stroke="{ink}" stroke-opacity=".28" stroke-width="7" {line}/>'
                       f'<path d="{curve}" stroke="{ink}" stroke-width="2" {line}/>')
        # A line of no length with round ends stays a round dot however far the picture is stretched.
        dot = f"M{x1:.1f} {ys[-1]:.1f}h0"
        out.append(f'<path d="{dot}" stroke="#150613" stroke-width="12" {line}/><path d="{dot}" stroke="{ink}" stroke-width="8" {line}/>')
    return "".join(out) + "</svg>"


def landing_velocity(tasks, now: float, days: int = 14) -> list[int]:
    """Tasks landed in each of the last `days` 24-hour spells, the current one last."""
    out = [0] * days
    for t in tasks or []:
        if not isinstance(t, dict) or t.get("state") != "LANDED":
            continue
        at = _finite(t.get("landed") or t.get("updated"))
        back = max(0, int((now - at) // 86400)) if at else days
        if back < days:
            out[days - 1 - back] += 1
    return out


class VitalsHistory:
    """The last few minutes of CPU, GPU, RAM and VRAM, all as percentages. Vitals itself keeps no memory history."""

    KEYS = ("cpu", "gpu", "ram", "vram")

    def __init__(self, keep: int = MAX_POINTS):
        self.lock = threading.Lock()
        self.points: deque = deque(maxlen=keep)

    @staticmethod
    def read(vit: dict) -> dict:
        def share(d: dict) -> float | None:
            used, total = _finite(d.get("mem_used")), _finite(d.get("mem_total"))
            return 100.0 * used / total if used is not None and total else None
        gpu = vit.get("gpu") if isinstance(vit.get("gpu"), dict) else {}
        return {"cpu": _finite(vit.get("cpu")), "gpu": _finite(gpu.get("util")), "ram": share(vit), "vram": share(gpu)}

    def sample(self, vit: dict | None, now: float) -> None:
        got = self.read(vit or {})
        with self.lock:
            if any(v is not None for v in got.values()) and (not self.points or now - self.points[-1][0] >= 1.0):
                self.points.append((now, got))

    def series(self) -> tuple[dict[str, list[float]], float]:
        """(the readings by key, the seconds they span)."""
        with self.lock:
            pts = list(self.points)
        return ({k: [p[k] for _, p in pts if p[k] is not None] for k in self.KEYS}, pts[-1][0] - pts[0][0] if pts else 0.0)


_VITALS = (("cpu", "CPU", "plum"), ("gpu", "GPU", "cyan"), ("ram", "RAM", "emerald"), ("vram", "VRAM", "cyan"))


def sparkline_data(history: VitalsHistory, tasks, now: float) -> dict:
    got, span = history.series()
    out = [{"key": k, "label": label, "unit": "%", "color": color, "lo": 0, "hi": 100,
            "values": [round(v, 1) for v in got[k]], **series_stats(got[k])} for k, label, color in _VITALS]
    vel = landing_velocity(tasks, now)
    out.append({"key": "velocity", "label": "Landed per day", "unit": "", "color": "plum", "lo": 0, "hi": max(max(vel), 1),
                "values": vel, **series_stats(vel), "total": sum(vel)})
    return {"now": now, "span_seconds": round(span), "velocity_days": len(vel), "series": out}


def render_vitals_panel_html(data: dict) -> str:
    """One tile per series: its name, the reading now, the curve, and lowest / highest."""
    def num(v: float | None, unit: str) -> str:
        return "—" if v is None else f"{v:.0f}{unit}"
    span = data["span_seconds"]
    tiles = []
    for s in data["series"]:
        wide = s["key"] == "velocity"
        svg = render_sparkline_svg(s["values"], color=s["color"], label=s["label"] + (" in percent" if s["unit"] else ""), lo=s["lo"], hi=s["hi"])
        if s["current"] is None:
            pills = '<span class="chip">no reading</span>'
        else:
            pills = (f'<span class="chip">min {num(s["min"], s["unit"])}</span><span class="chip">max {num(s["max"], s["unit"])}</span>'
                     + (f'<span class="chip">{s["total"]} in {data["velocity_days"]} days</span>' if wide else ""))
        tiles.append(f'<div class="rx-tile{" rx-wide" if wide else ""}"><div class="rx-top"><span>{esc(s["label"])}</span>'
                     f'<b>{num(s["current"], s["unit"])}{"<small> last 24 h</small>" if wide else ""}</b></div>{svg}<div class="rx-pills">{pills}</div></div>')
    window = f"last {max(1, round(span / 60))} min" if span >= 60 else "just started"
    return f'<section class="card rx-vitals"><h2>VITALS &amp; VELOCITY<span>{window}</span></h2><div class="rx-tiles">{"".join(tiles)}</div></section>'


# ── the data behind the routes ───────────────────────────────────────
class RichContext:
    """What the routes need, as four callables, so nothing here depends on how Pocket is built.

    repo_for(project)       → the folder of that project's repository ("" = the open project); raises RichError
    proposals_for(project)  → the list `nyx-board --json proposals` prints; raises RichError
    vitals()                → the machine's latest readings (Vitals.snap)
    tasks()                 → the open project's tasks (Board.snap["tasks"])
    """

    def __init__(self, repo_for: Callable[[str], str], proposals_for: Callable[[str], list], vitals: Callable[[], dict],
                 tasks: Callable[[], list], clock: Callable[[], float] = time.time):
        self.repo_for, self.proposals_for, self.vitals, self.tasks, self.clock = repo_for, proposals_for, vitals, tasks, clock
        self.history = VitalsHistory()
        self._stop = threading.Event()

    def sample(self) -> None:
        self.history.sample(self.vitals(), self.clock())

    def start(self, every: float = 2.0) -> RichContext:
        """Keep the vitals history going between requests. The thread ends with close(), or with this object."""
        threading.Thread(target=_sample_loop, args=(weakref.ref(self), self._stop, every), name="pocket-rich", daemon=True).start()
        return self

    def close(self) -> None:
        self._stop.set()


def _sample_loop(ref: weakref.ref, stop: threading.Event, every: float) -> None:
    while not stop.wait(every):
        ctx = ref()
        if ctx is None:
            return
        try:
            ctx.sample()
        except Exception:
            pass                    # a reading that failed is a gap in the line; the next one is two seconds away
        del ctx


def read_proposals(project_id: str, cli: str | None = None) -> list:
    """Ask the board for a project's proposals. Read-only: no agent id is passed, and a stopped daemon stays stopped."""
    cli = cli or cli_path()
    if not cli:
        raise RichError(503, "nyx-board is not installed on this computer")
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]*", project_id):
        raise RichError(404, "this project is not on the board")
    try:
        r = subprocess.run([cli, "--no-autostart", "--json", "proposals", "--project", project_id], capture_output=True, text=True,
                           timeout=10, stdin=subprocess.DEVNULL, shell=False)
        rows = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise RichError(502, "the board did not answer") from e
    if not isinstance(rows, list):
        raise RichError(502, clean(safe_text(r.stderr), 200) or "the board did not answer")
    return rows


def context_for(desk) -> RichContext:
    """The context for a running pocket.Desk, with its vitals history already being kept."""
    cache: dict[str, tuple[float, list]] = {}

    def find(name: str):
        with desk.lock:
            ck = desk.ck
            p = ck.project if not name else next((p for p in ck.projects if p.name == name), None) or \
                next((p for p in ck.projects if p.board_id == name), None)
        if p is None:
            raise RichError(404, "no such project")
        if p.locked:
            raise RichError(403, "that folder is locked")
        return p

    def proposals_for(name: str) -> list:
        pid = find(name).board_id
        if not pid:
            raise RichError(404, "this project is not on the board")
        at, rows = cache.get(pid, (0.0, []))
        if not at or time.monotonic() - at > 5.0:           # a phone that polls must not start a process every time
            rows = read_proposals(pid, desk.board.cli)
            cache[pid] = (time.monotonic(), rows)
        return rows

    return RichContext(lambda name: find(name).path, proposals_for, lambda: desk.ck.vitals(),
                       lambda: desk.board.snap.get("tasks") or []).start()


# ── 4. the router ────────────────────────────────────────────────────
def _diff(q: dict, ctx: RichContext) -> dict:
    if not valid_sha(q.get("sha")):                         # before anything is looked up
        raise RichError(400, "a commit is named by 7 to 40 hex digits")
    return get_commit_diff(ctx.repo_for(q.get("project") or ""), q["sha"])


def _proposals(q: dict, ctx: RichContext) -> dict:
    return normalize_proposals(ctx.proposals_for(q.get("project") or ""), q.get("status") or "", q.get("severity") or "")


def _sparklines(q: dict, ctx: RichContext) -> dict:
    ctx.sample()
    return sparkline_data(ctx.history, ctx.tasks(), ctx.clock())


_VIEWS = {
    "diff": (_diff, lambda d, q: render_diff_html(d)),
    "proposals": (_proposals, lambda d, q: render_proposals_html(d, q.get("project") or "")),
    "sparklines": (_sparklines, lambda d, q: render_vitals_panel_html(d)),
}
RICH_ROUTES = frozenset(f"/{kind}/{view}" for kind in ("api", "fragment") for view in _VIEWS)


def handle_rich_route(path: str, query, ctx: RichContext) -> tuple[int, bytes, str] | None:
    """Answer one GET, or None if the path is not one of RICH_ROUTES.

    `query` is a query string, or a dict of names to a value or a list of values.
    The result is in the order pocket.py's Handler._send takes it.
    """
    if path not in RICH_ROUTES:
        return None
    if isinstance(query, str):
        query = parse_qs(query)
    q = {str(k): str((v[0] if v else "") if isinstance(v, (list, tuple)) else v) for k, v in (query or {}).items()}
    _, kind, view = path.split("/")
    read, render = _VIEWS[view]
    try:
        data = read(q, ctx)
        status, text = 200, json.dumps(data) if kind == "api" else render(data, q)
    except RichError as e:
        status = e.status
        text = json.dumps({"error": e.message}) if kind == "api" else f'<div class="card s" role="alert">{esc(e.message)}</div>'
    # "replace": a stray half of a surrogate pair in an agent's text must not take the page down.
    return status, text.encode("utf-8", "replace"), JSON_TYPE if kind == "api" else HTML_TYPE


# ── the look, on top of pocket.APP_CSS and its colour names ──────────
POCKET_RICH_CSS = """
[class^="rx-"],[class*=" rx-"]{min-width:0}
.rx-mono,.rx-code,.rx-cmd code,.rx-cut code{font-family:ui-monospace,Menlo,monospace}
.rx-mono{letter-spacing:0;color:var(--rose)}
.rx-top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.rx-ins{color:var(--green)}.rx-del{color:var(--rose)}
.rx-count{font-size:13px;font-weight:700;white-space:nowrap}
.rx-stat{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-top:8px;font-size:14px;font-weight:600}
.rx-ratio{display:block}
.rx-cut{border-color:var(--amber)}.rx-cut code{color:var(--white);overflow-wrap:anywhere}
.rx-file{background:linear-gradient(180deg,rgba(58,12,39,.5),rgba(12,4,11,.95) 64px);border:1px solid var(--edge);border-radius:16px;margin:12px 0;overflow:hidden}
.rx-diff summary,.rx-prps summary{cursor:pointer;list-style:none}
.rx-diff summary::-webkit-details-marker,.rx-prps summary::-webkit-details-marker{display:none}
.rx-file>summary{display:flex;align-items:center;gap:10px;min-height:48px;padding:10px 14px}
.rx-file>summary::before{content:"";flex:none;width:7px;height:7px;border:solid var(--muted);border-width:0 2px 2px 0;transform:rotate(-45deg)}
.rx-file[open]>summary::before{transform:rotate(45deg)}
.rx-path{flex:1;color:var(--white);font-size:14px;font-weight:600;overflow-wrap:anywhere}
.rx-was{display:block;font-weight:400}
.rx-st-added{color:var(--green)}.rx-st-deleted{color:var(--rose)}.rx-st-renamed,.rx-st-copied,.rx-st-mode{color:var(--amber)}
.rx-note{margin:0;padding:12px 14px;border-top:1px solid var(--edge)}
.rx-hunk{padding:6px 14px;background:#0c040b;border-top:1px solid var(--edge);color:var(--muted);font-size:12px;overflow-wrap:anywhere}
.rx-code{font-size:12px;line-height:1.5;padding:4px 0}
.rx-l{display:grid;grid-template-columns:4ch 4ch minmax(0,1fr);column-gap:6px;padding:0 10px 0 6px}
.rx-l i{font-style:normal;text-align:right;color:var(--faint);user-select:none;-webkit-user-select:none}
.rx-l code{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;tab-size:4;padding-left:2ch;position:relative}
.rx-l code::before{position:absolute;left:0}
.rx-add{background:rgba(53,184,98,.15)}.rx-add code::before{content:"+";color:var(--green)}
.rx-rem{background:rgba(255,126,182,.14)}.rx-rem code::before{content:"−";color:var(--rose)}
.rx-add i,.rx-rem i{color:var(--muted)}
.rx-eof{color:var(--faint)}
.rx-l b{font-weight:400}
.rx-k{color:#ff9ecb}.rx-s{color:#a5dfb6}.rx-n{color:#efc583}.rx-c{color:var(--muted)}
.rx-more{margin-top:10px}.rx-more>summary{color:var(--muted);font-size:14px;padding:6px 0;overflow-wrap:anywhere}
.rx-more>summary b{color:var(--rose);font-weight:600}.rx-more[open]>summary span{display:none}
.rx-more>summary::before{content:"› ";color:var(--rose)}.rx-more[open]>summary::before{content:"⌄ "}
.rx-more[open]>summary:has(span)::after{content:"Show less"}
.rx-more p,.rx-text,.rx-say p{margin:6px 0 0;font-size:15px;white-space:pre-wrap;overflow-wrap:anywhere}
.rx-chips,.rx-pills{display:flex;flex-wrap:wrap;gap:8px}
.rx-chips{margin:12px 0}
.rx-chips .chip{text-decoration:none;font-size:14px;padding:10px 14px}
.rx-chips .rx-on{border-color:var(--bright);color:var(--white);background:var(--glass)}
.rx-group>summary{display:flex;justify-content:space-between;padding:14px 2px 4px;color:var(--white);font-weight:700;font-size:15px}
.rx-group>summary span{color:var(--muted)}
.rx-prp{border-left-width:3px;overflow-wrap:anywhere}
.rx-sev-high{border-left-color:var(--red)}.rx-sev-med{border-left-color:var(--amber)}.rx-sev-low{border-left-color:var(--faint)}
.rx-b-high{color:var(--red)}.rx-b-med{color:var(--amber)}.rx-b-low{color:var(--muted)}
.rx-prp .t{margin:8px 0 4px}.rx-area{margin-top:6px}
.rx-say{border-left:2px solid var(--plum);padding-left:10px;margin-top:12px}
.rx-cmd{display:flex;align-items:center;gap:8px;margin-top:8px}
.rx-cmd code{flex:1;min-width:0;font-size:12px;overflow-wrap:anywhere;user-select:all;-webkit-user-select:all;background:#0c040b;border:1px solid var(--edge);border-radius:10px;padding:10px}
.rx-cmd button{min-width:84px;min-height:44px}
.rx-tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.rx-tile{background:#0c040b;border:1px solid var(--edge);border-radius:12px;padding:10px}
.rx-wide{grid-column:1/-1}
.rx-tile .rx-top{font-size:13px;color:var(--muted)}.rx-tile .rx-top b{font-size:20px;color:var(--white)}
.rx-tile small{font-size:12px;font-weight:400;color:var(--muted)}
.rx-spark{display:block;margin:6px 0}
.rx-pills .chip{padding:2px 8px}
"""

# After pocket.APP_JS, in the same file. panel() hands back the same node each time, so Pocket's
# redraw every three seconds neither folds an open file nor loses the place in it.
POCKET_RICH_JS = r"""
var NyxRich = (function () {
  var panels = {}, order = [];
  function load(p) {
    p.rxAt = Date.now();
    var path = p.rxPath;
    fetch(path, {credentials: 'same-origin'}).then(function (r) { return r.status === 401 ? null : r.text(); }).then(function (t) {
      if (t === null || path !== p.rxPath || t === p.rxHtml) return;
      var open = {};
      p.querySelectorAll('details[data-rx-key]').forEach(function (d) { open[d.dataset.rxKey] = d.open; });
      p.rxHtml = t; p.innerHTML = t;      /* every value in it was escaped by pocket_rich.py */
      p.querySelectorAll('details[data-rx-key]').forEach(function (d) { if (d.dataset.rxKey in open) d.open = open[d.dataset.rxKey]; });
    }).catch(function () { if (!p.rxHtml) p.textContent = 'The computer did not answer.'; });
  }
  /* The view at `path` (one of the /fragment/ routes), read again when older than `every` milliseconds (0 = once). */
  function panel(path, every) {
    var p = panels[path];
    if (!p) {
      p = panels[path] = document.createElement('div');
      p.className = 'rx-host'; p.rxPath = path; p.textContent = 'reading…';
      order.push(path);
      if (order.length > 12) delete panels[order.shift()];
      load(p);
    } else if (every && Date.now() - p.rxAt >= every) load(p);
    return p;
  }
  function diff(project, sha) { return panel('/fragment/diff?project=' + encodeURIComponent(project) + '&sha=' + encodeURIComponent(sha), 0); }
  function copied(b, ok) { var was = b.textContent; b.textContent = ok ? 'Copied' : 'Select it'; b.disabled = true;
    setTimeout(function () { b.textContent = was; b.disabled = false; }, 1400); }
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-rx-copy]'), a = e.target.closest('a[data-rx-load]'), host = a && a.closest('.rx-host');
    if (b && navigator.clipboard) navigator.clipboard.writeText(b.dataset.rxCopy).then(function () { copied(b, true); }, function () { copied(b, false); });
    else if (b) copied(b, false);
    if (host) { e.preventDefault(); host.rxPath = a.getAttribute('href'); load(host); }
  });
  return {panel: panel, diff: diff};
})();
"""
