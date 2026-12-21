"""Modal sheets: everything that opens on top of the cockpit.

Each sheet draws itself, takes keys and clicks, and closes on Esc or a
click outside. A sheet that changes something says exactly what it will
run before it runs it, and waits for Enter.
"""

from __future__ import annotations

import os
import time

from . import actions, agents, gitstat, notify, panels, projects as P, theme as T, usage as U
from .canvas import View
from .library import wrap
from .textutil import ago, clock, fit, fit_path

ENTER = ("\r", "\n")
BACK = ("\x7f", "\x08")


def typed(k: str) -> bool:
    return len(k) == 1 and k.isprintable()


class Sheet:
    title = ""
    width, height = 78, 18
    foot = "Esc close"

    def __init__(self, ck=None):
        pass

    def render(self, root: View, w: int, h: int, ck, now: float) -> None:
        sw, sh = min(self.width, w - 4), min(self.height, h - 4)
        x, y = (w - sw) // 2, max(2, (h - sh) // 2)
        root.fill(x - 1, y, sw + 2, sh, T.OBSIDIAN)
        v = panels.panel(root, x, y, sw, sh, self.title, self.foot, T.FAINT)
        root.hit(x - 1, y, sw + 2, sh, "sheet_body")
        if v.w:
            self.draw(v, ck, now)

    def draw(self, v: View, ck, now: float) -> None: ...

    def key(self, k: str, ck) -> bool:
        return k == "\x1b"

    def click(self, hid: str, data: dict, ck, double: bool) -> bool:
        if hid == "sheet_btn":
            return self.key(data["key"], ck)
        return False

    def wheel(self, d: int, ck) -> None: ...
    def paste(self, text: str, ck) -> None: ...

    def tick(self, ck) -> bool:
        return False

    def close(self, ck) -> None: ...

    @staticmethod
    def btn(v: View, x: int, y: int, label: str, key: str, fg: int = T.WHITE, bold: bool = True) -> int:
        return v.button(x, y, label, "sheet_btn", fg, None, bold, key=key) + 2


class Form(Sheet):
    """A few fields: Tab / arrows move, type to edit, Space toggles, ←→ cycles a choice."""

    def __init__(self):
        self.fields: list[dict] = []
        self.cur = 0
        self.error = ""

    def field(self, name: str, label: str, kind: str = "text", value="", choices=(), hint: str = "") -> None:
        self.fields.append({"name": name, "label": label, "kind": kind, "value": value, "choices": list(choices), "hint": hint})

    def val(self, name: str):
        return next(f["value"] for f in self.fields if f["name"] == name)

    def draw_fields(self, v: View, y: int, lw: int = 12) -> int:
        for i, f in enumerate(self.fields):
            on = i == self.cur
            if on:
                v.fill(0, y, v.w, 1, T.SEL_BG)
            v.hit(0, y, v.w, 1, "sheet_field", i=i)
            v.text(1, y, f["label"], T.WHITE if on else T.MUTED, None, on)
            if f["kind"] == "bool":
                v.text(lw, y, "[x]" if f["value"] else "[ ]", T.EMERALD if f["value"] else T.MUTED)
                v.text(lw + 4, y, fit(f["hint"], v.w - lw - 5), T.FAINT)
            elif f["kind"] == "choice":
                v.text(lw, y, f"‹ {f['value']} ›", T.WHITE)
                v.text(lw + len(str(f["value"])) + 6, y, fit(f["hint"], v.w - lw - len(str(f["value"])) - 7), T.FAINT)
            else:
                room = v.w - lw - 2
                text = str(f["value"])
                shown = text[-room:] if len(text) > room else text
                v.text(lw, y, shown + ("▏" if on else ""), T.WHITE)
                if not text and f["hint"]:
                    v.text(lw + 1, y, fit(f["hint"], room - 1), T.FAINT)
            y += 1
        return y

    def form_key(self, k: str) -> bool:
        """True if the key was used by a field."""
        f = self.fields[self.cur]
        n = len(self.fields)
        if k in ("\t", "down"):
            self.cur = (self.cur + 1) % n
        elif k in ("backtab", "up"):
            self.cur = (self.cur - 1) % n
        elif f["kind"] == "bool" and k == " ":
            f["value"] = not f["value"]
        elif f["kind"] == "choice" and k in ("left", "right", " "):
            i = f["choices"].index(f["value"]) if f["value"] in f["choices"] else 0
            f["value"] = f["choices"][(i + (-1 if k == "left" else 1)) % len(f["choices"])]
        elif f["kind"] == "text" and k in BACK:
            f["value"] = f["value"][:-1]
        elif f["kind"] == "text" and k == "\x15":
            f["value"] = ""
        elif f["kind"] == "text" and typed(k):
            f["value"] = (f["value"] + k)[:400]
        else:
            return False
        self.error = ""
        return True

    def paste(self, text: str, ck) -> None:
        f = self.fields[self.cur]
        if f["kind"] == "text":
            f["value"] = (f["value"] + text)[:400]

    def click(self, hid, data, ck, double) -> bool:
        if hid == "sheet_field":
            self.cur = data["i"]
            f = self.fields[self.cur]
            if f["kind"] in ("bool", "choice"):
                self.form_key(" ")
            return False
        return super().click(hid, data, ck, double)


class OwnerSheet(Sheet):
    """Confirm → the board's one-time code → done. Runs the real `nyx-board` Owner command."""
    width, height = 86, 17
    foot = ""

    def __init__(self, ck, title: str, args: list[str], details: list[str], on_ok=None, secret: str = ""):
        self.title = title.upper()
        self.args, self.details, self.on_ok, self.secret_key = args, details, on_ok, secret
        self.run: actions.OwnerRun | None = None
        self.typed = ""
        self.told = False
        self.copied = ""

    def draw(self, v: View, ck, now: float) -> None:
        y = 0
        for line in self.details[:4]:
            for part in wrap(line, v.w - 2, 2):
                v.text(1, y, part, T.INK)
                y += 1
        y += 1
        v.text(1, y, "This runs, exactly:", T.MUTED)
        cmd = actions.OwnerRun(self.args, "").command
        for part in wrap(cmd, v.w - 4, 3):
            y += 1
            v.text(3, y, part, T.WHITE)
        y += 2
        run = self.run
        if run is None:
            v.text(1, y, "The board will ask for a one-time code to prove it is you.", T.FAINT)
            x = self.btn(v, 1, v.h - 1, "[Enter] Confirm", "\r", T.EMERALD)
            self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)
        elif run.state == "starting":
            v.text(1, y, "asking the board…", T.MUTED)
        elif run.state == "need_code":
            v.text(1, y, "Owner check. The board asks you to type this code:", T.INK)
            v.text(1, y + 1, run.code, T.WHITE, T.ACTIVE_BG, True)
            v.text(len(run.code) + 3, y + 1, f"({run.remaining():.0f} s left)", T.FAINT)
            v.text(1, y + 3, "Type it here ›", T.MUTED)
            v.text(16, y + 3, self.typed + "▏", T.WHITE, None, True)
            x = self.btn(v, 1, v.h - 1, "[Enter] Submit code", "\r", T.EMERALD)
            self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)
        elif run.state == "running":
            v.text(1, y, "the board is checking…", T.MUTED)
        elif run.ok:
            v.text(1, y, "Done. The board accepted it.", T.EMERALD, None, True)
            x = 1
            if self.secret_key and run.secret(self.secret_key):
                v.text(1, y + 1, "The token is not shown on screen." + (f"  {self.copied}" if self.copied else ""), T.FAINT)
                x = self.btn(v, 1, v.h - 1, "[C] Copy token to clipboard", "c", T.WHITE)
            self.btn(v, x, v.h - 1, "[Enter] Close", "\x1b", T.MUTED)
        else:
            for i, part in enumerate(wrap(run.error or "It did not go through.", v.w - 2, 3)):
                v.text(1, y + i, part, T.ROSE)
            self.btn(v, 1, v.h - 1, "[Esc] Close", "\x1b", T.MUTED)

    def tick(self, ck) -> bool:
        if self.run is None:
            return False
        before = self.run.state
        state = self.run.poll()
        if state == "done" and self.run.ok and not self.told:
            self.told = True
            if self.on_ok:
                self.on_ok(self.run)
        return state != before or state == "need_code"

    def key(self, k: str, ck) -> bool:
        run = self.run
        if k == "\x1b":
            return True
        if run is None:
            if k in ENTER:
                self.run = actions.OwnerRun(self.args, self.title, ck.cli).start()
        elif run.state == "need_code":
            if k in ENTER and self.typed:
                run.send_code(self.typed)
            elif k in BACK:
                self.typed = self.typed[:-1]
            elif typed(k) and k.isalnum() and len(self.typed) < 12:
                self.typed += k.upper()
        elif run.state == "done":
            if k in ("c", "C") and run.ok and self.secret_key:
                err = actions.copy_text(run.secret(self.secret_key))
                self.copied = err or "Copied."
            elif k in ENTER:
                return True
        return False

    def close(self, ck) -> None:
        if self.run and self.run.state != "done":
            self.run.cancel()


class TokenSheet(Form):
    title = "MINT UNLOCK TOKEN"
    width, height = 86, 15
    foot = "Tab next · ←→ change · Enter review · Esc cancel"

    def __init__(self, ck, msg: dict | None):
        super().__init__()
        g = actions.guess_unlock(msg or {})
        if msg:
            self.asked = f"{msg.get('author')}: {msg.get('body')}"
        else:
            self.asked = ""
            g["reason"] = ""
        self.field("action", "Action", "choice", g["action"], actions.UNLOCK_ACTIONS)
        self.field("targets", "Targets", "text", ", ".join(g["targets"]), hint="paths, globs or ZONE:NAME, comma-separated")
        self.field("task", "Task", "text", g["task"], hint="optional: bind the token to one task")
        self.field("ttl", "Lives for", "choice", g["ttl"], ("10m", "30m", "1h", "2h", "4h"))
        self.field("reason", "Reason", "text", g["reason"], hint="why you are allowing this")
        self.field("single", "Single use", "bool", True, hint="the token dies after one use")
        self.cur = 1 if not g["targets"] else 4

    def draw(self, v: View, ck, now: float) -> None:
        y = 0
        if self.asked:
            for part in wrap("Asked by " + self.asked, v.w - 2, 2):
                v.text(1, y, part, T.FAINT)
                y += 1
            y += 1
        y = self.draw_fields(v, y)
        if self.error:
            v.text(1, y + 1, fit(self.error, v.w - 2), T.ROSE)
        x = self.btn(v, 1, v.h - 1, "[Enter] Review", "\r", T.EMERALD)
        self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ENTER:
            p = ck.project
            targets = [t.strip() for t in self.val("targets").split(",") if t.strip()]
            if any(P.is_locked(t) for t in targets):
                self.error = "A private locked path cannot be unlocked from here."
            elif not targets and self.val("action") != "waive_stage1_3party":
                self.error = "Name at least one target."
            elif not self.val("reason").strip():
                self.error = "Give a reason: it is written to the audit log."
            else:
                args = actions.unlock_args(p.board_id, self.val("action"), targets, self.val("reason").strip(),
                                           self.val("ttl"), self.val("task").strip(), self.val("single"))
                det = [f"Action   {self.val('action')}", f"Targets  {', '.join(targets) or '—'}",
                       f"Lives    {self.val('ttl')}{' · single use' if self.val('single') else ''}"
                       + (f" · bound to {self.val('task').strip()}" if self.val("task").strip() else ""),
                       f"Reason   {self.val('reason').strip()}"]
                ck.sheet = OwnerSheet(ck, "Mint unlock token", args, det, secret="token",
                                      on_ok=lambda run: (ck.board.refresh(), ck.say("Token minted.")))
            return False
        self.form_key(k)
        return False


class UnholdSheet(Form):
    title = "RELEASE HELD TASK"
    width, height = 86, 13
    foot = "Enter review · Esc cancel"

    def __init__(self, ck, task: dict):
        super().__init__()
        self.task = task
        self.field("note", "Note", "text", "", hint="what you decided, for the audit log")
        self.field("reset", "Reset lockouts", "bool", False, hint="let the locked-out agents and tiers try again")

    def draw(self, v: View, ck, now: float) -> None:
        t = self.task
        v.text(1, 0, fit(f"{t['id']}  {t['title']}", v.w - 2), T.WHITE, None, True)
        v.text(1, 1, fit(f"held · strike {t['strikes']} · cycle {t['cycle']}", v.w - 2), T.ROSE)
        y = 2
        for part in wrap(t["hold_reason"] or "", v.w - 2, 2):
            v.text(1, y, part, T.MUTED)
            y += 1
        y = self.draw_fields(v, y + 1, 16)
        if self.error:
            v.text(1, y, fit(self.error, v.w - 2), T.ROSE)
        x = self.btn(v, 1, v.h - 1, "[Enter] Review", "\r", T.EMERALD)
        self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ENTER:
            note = self.val("note").strip()
            if not note:
                self.error = "Write a note: it is required and goes in the audit log."
                return False
            t = self.task
            ck.sheet = OwnerSheet(ck, f"Release {t['id']}", actions.unhold_args(t["id"], note, self.val("reset")),
                                  [f"{t['id']}  {t['title']}", f"Note: {note}",
                                   "Lockouts are reset." if self.val("reset") else "Lockouts stay as they are."],
                                  on_ok=lambda run: (ck.board.refresh(), ck.say(f"{t['id']} released.")))
            return False
        self.form_key(k)
        return False


class RootSheet(Sheet):
    """A staged root script: where it is, its pinned hash, what is on disk now. Never runs it itself."""
    width, height = 104, 30
    foot = "↑↓ scroll · Esc close"

    def __init__(self, ck, script: dict):
        self.s = script
        self.title = f"{script['id']} · STAGED ROOT SCRIPT"
        self.info = actions.inspect_script(script["path"], script["sha256"])
        self.top = 0
        self.note = ""

    def draw(self, v: View, ck, now: float) -> None:
        s, i = self.s, self.info
        v.text(1, 0, "path     ", T.MUTED)
        v.text(10, 0, fit(s["path"], v.w - 11), T.WHITE)
        v.text(1, 1, "staged   ", T.MUTED)
        v.text(10, 1, fit(s["sha256"], v.w - 11), T.INK)
        v.text(1, 2, "on disk  ", T.MUTED)
        if i["error"]:
            v.text(10, 2, fit(i["error"], v.w - 11), T.ROSE)
        else:
            v.text(10, 2, fit(i["actual"], v.w - 30), T.EMERALD if i["match"] else T.ROSE)
            v.rtext(v.w - 2, 2, "SHA-256 MATCHES" if i["match"] else "DOES NOT MATCH", T.EMERALD if i["match"] else T.ROSE, None, True)
        modes = " ".join(m for m, ok in (("--dry-run", s["dry_run"]), ("--apply", s["apply"]), ("--undo", s["undo"])) if ok)
        v.text(1, 3, fit(f"by {s['by']} · {s['task'] or 'no task'} · supports {modes or 'nothing declared'}", v.w - 2), T.FAINT)
        y = 4
        for part in wrap(s["summary"], v.w - 2, 2):
            v.text(1, y, part, T.MUTED)
            y += 1
        y += 1
        body_h = v.h - y - 4
        lines = i["head"]
        self.top = max(0, min(self.top, max(0, len(lines) - body_h)))
        for n, line in enumerate(lines[self.top:self.top + body_h]):
            v.text(1, y + n, f"{self.top + n + 1:>4} ", T.FAINT)
            v.text(6, y + n, fit(line, v.w - 7), T.INK)
        fy = v.h - 3
        if self.note:
            v.text(1, fy, fit(self.note, v.w - 2), T.EMERALD)
        v.text(1, fy + 1, "Nothing here runs as root. [R] opens a terminal that re-checks the hash, dry-runs, and asks you to type APPLY.", T.FAINT)
        x = self.btn(v, 1, v.h - 1, "[C] Copy command", "c")
        if i["match"]:
            x = self.btn(v, x, v.h - 1, "[D] Dry-run in terminal", "d")
            x = self.btn(v, x, v.h - 1, "[R] Run in terminal…", "r", T.AMBER)
        x = self.btn(v, x, v.h - 1, "[A] Record approval", "a", T.EMERALD)
        x = self.btn(v, x, v.h - 1, "[X] Reject", "x", T.ROSE)

    def wheel(self, d: int, ck) -> None:
        self.top = max(0, self.top - d)

    def key(self, k: str, ck) -> bool:
        s = self.s
        if k == "\x1b":
            return True
        if k in ("up", "down", "pgup", "pgdn"):
            self.top = max(0, self.top + {"up": -1, "down": 1, "pgup": -12, "pgdn": 12}[k])
        elif k in ("c", "C"):
            err = actions.copy_text(actions.root_command(s["path"], "--apply"))
            self.note = err or f"Copied: {actions.root_command(s['path'], '--apply')}"
        elif k in ("d", "D", "r", "R") and self.info["match"]:
            cmd = actions.root_window(s["path"], s["sha256"], apply=k in ("r", "R"))
            err = agents.dispatch(cmd) if cmd else "ghostty not found"
            self.note = err or "Opened a terminal. Read the dry run there."
        elif k in ("a", "A", "x", "X"):
            decision = "APPROVED" if k in ("a", "A") else "REJECTED"
            ck.sheet = OwnerSheet(ck, f"{decision.title()} {s['id']}", actions.decide_root_args(s["id"], decision),
                                  [f"{s['id']}  {s['path']}", f"sha256 {s['sha256']}",
                                   "This only records your decision on the board. It runs nothing."],
                                  on_ok=lambda run: (ck.board.refresh(), ck.say(f"{s['id']} {decision.lower()}.")))
        return False


class LaunchSheet(Sheet):
    title = "LAUNCH INTO"
    width, height = 84, 27
    foot = "↑↓ pick · 2 second account · T survive logout · R resume · Enter launch · Esc"

    def __init__(self, ck):
        self.cur = 0
        self.second = False
        p = ck.project
        self.title = f"LAUNCH INTO {p.name.upper()}" if p else "LAUNCH"
        self.remote = gitstat.remote_url(p.path) if p and not p.locked else ""
        self.items = list(agents.CATALOG)

    def _plan(self, ck, e, resume=False):
        return agents.plan(e, ck.project, self.second, resume, self.remote, ck.project.run, ck.persist)

    def draw(self, v: View, ck, now: float) -> None:
        p = ck.project
        if not p:
            return
        tag, col = ("LOCKED", T.FAINT) if p.locked else ("OS / HOST", T.AMBER) if p.os_host else \
            ("HOST", T.AMBER) if p.sandbox == "host" else ("JAIL", T.EMERALD)
        x = v.text(1, 0, tag, col, None, True)
        what = {"JAIL": "agents see only this project, the board socket and their own sign-in",
                "HOST": "agents run on the real desktop (Owner set this)", "OS / HOST": "an OS-level project outside the vault: runs on the host",
                "LOCKED": "no agent is ever started here"}[tag]
        v.text(x + 2, 0, fit(what, v.w - x - 3), T.FAINT)
        acct = "2nd account (claude-ultra)" if self.second else "Main account"
        bx = v.button(1, 1, f"[2] Claude account: {acct}", "sheet_btn", T.WHITE if self.second else T.MUTED, key="2")
        if agents.tmux_bin():
            v.button(bx + 3, 1, f"[T] Survive logout (tmux): {'on' if ck.persist else 'off'}", "sheet_btn",
                     T.EMERALD if ck.persist else T.MUTED, key="t")
        else:
            v.text(bx + 3, 1, "survive logout: tmux is not installed", T.FAINT)
        y, group = 3, None
        for i, e in enumerate(self.items):
            if e.group != group:
                group = e.group
                if y > 3:
                    y += 1
                v.text(1, y, group, T.FAINT)
                y += 1
            if y >= v.h - 3:
                break
            plan = self._plan(ck, e)
            on = i == self.cur
            if on:
                v.fill(0, y, v.w, 1, T.SEL_BG)
            v.hit(0, y, v.w, 1, "sheet_row", i=i)
            running = plan.tracked and ck.tracker.running(p.name, plan.role)
            v.put(2, y, "●" if running else " ", T.GREEN)
            fg = T.WHITE if plan.ok else T.FAINT
            nx = v.text(4, y, e.label + (" · 2nd" if self.second and e.second_ok else ""), fg, None, on and plan.ok)
            if not plan.ok:
                v.text(max(nx + 2, 30), y, fit(plan.why, v.w - max(nx + 2, 30) - 1), T.FAINT)
            elif running and ck.tracker.detached(p.name, plan.role):
                v.text(max(nx + 2, 30), y, "running without a window · Enter attaches", T.GREEN)
            elif running:
                v.text(max(nx + 2, 30), y, "running · Enter jumps to it", T.GREEN)
            elif plan.sandbox:
                v.text(max(nx + 2, 30), y, plan.sandbox.upper(), T.EMERALD if plan.sandbox == "jail" else T.AMBER)
                note = " · ".join(n for n in ("tmux" if plan.persist else "", plan.note) if n)
                if note:
                    v.text(max(nx + 2, 30) + 6, y, fit(note, v.w - max(nx + 2, 30) - 7), T.FAINT)
            y += 1
        e = self.items[self.cur]
        v.text(1, v.h - 2, fit(e.what, v.w - 2), T.MUTED)
        x = self.btn(v, 1, v.h - 1, "[Enter] Launch", "\r", T.EMERALD)
        x = self.btn(v, x, v.h - 1, "[R] Resume last session", "R")
        self.btn(v, x, v.h - 1, "[Esc] Close", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ("up", "down"):
            self.cur = (self.cur + (1 if k == "down" else -1)) % len(self.items)
        elif k == "2":
            self.second = not self.second
        elif k in ("t", "T"):
            ck.toggle_persist()
        elif k in ENTER or k in ("r", "R"):
            e = self.items[self.cur]
            ck.launch(e, self.second, resume=k in ("r", "R") and e.kind != "quick")
            return True
        return False

    def click(self, hid, data, ck, double) -> bool:
        if hid == "sheet_row":
            if self.cur == data["i"] or double:
                self.cur = data["i"]
                return self.key("\r", ck)
            self.cur = data["i"]
            return False
        return super().click(hid, data, ck, double)


class ConfirmSheet(Sheet):
    width, height = 84, 11
    foot = ""

    def __init__(self, title: str, lines: list[str], on_yes, yes: str = "Confirm"):
        self.title, self.lines, self.on_yes, self.yes = title.upper(), lines, on_yes, yes

    def draw(self, v: View, ck, now: float) -> None:
        y = 0
        for line in self.lines:
            for part in wrap(line, v.w - 2, 3):
                v.text(1, y, part, T.INK)
                y += 1
        x = self.btn(v, 1, v.h - 1, f"[Enter] {self.yes}", "\r", T.EMERALD)
        self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ENTER:
            ck.sheet = None
            self.on_yes()
            return ck.sheet is None
        return False


class NewProjectSheet(Form):
    title = "NEW PROJECT"
    width, height = 84, 17
    foot = "Tab next · Space toggle · Enter create · Esc cancel"

    def __init__(self, ck):
        super().__init__()
        self.field("name", "Name", "text", "", hint="letters, digits, dash, underscore, dot")
        self.field("git", "git init", "bool", True, hint="start a repository on branch main")
        self.field("tier", "Board", "choice", "none", ("none", "governed", "light", "free"),
                   hint="register on the nyxus-board (none = LOCAL)")
        self.field("gh", "GitHub", "bool", False, hint="then offer a private repository (asks again first)")
        self.job: actions.Job | None = None
        self.gh_job: actions.Job | None = None
        self.asked = False

    def draw(self, v: View, ck, now: float) -> None:
        root = P.vault_root()
        name = self.val("name")
        tail = "  (jailed by default; never overwrites)"
        v.text(1, 0, "Creates " + fit_path(P.tilde(os.path.join(root, name or "<name>")), v.w - 10 - len(tail)) + tail, T.MUTED)
        y = self.draw_fields(v, 2)
        y += 1
        if self.job is None:
            problem = actions.name_problem(name, root) if name else ""
            if self.error or problem:
                v.text(1, y, fit(self.error or problem, v.w - 2), T.ROSE if self.error else T.FAINT)
            x = self.btn(v, 1, v.h - 1, "[Enter] Create", "\r", T.EMERALD)
            self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)
            return
        for job in (self.job, self.gh_job):
            for ok, msg in (job.steps if job else []):
                v.put(1, y, "✓" if ok else "✗", T.EMERALD if ok else T.ROSE)
                v.text(3, y, fit(msg, v.w - 4), T.INK if ok else T.ROSE)
                y += 1
        if not self.job.done or (self.gh_job and not self.gh_job.done):
            v.text(1, y, "working…", T.MUTED)
        else:
            self.btn(v, 1, v.h - 1, "[Enter] Open it", "\r", T.EMERALD)

    def tick(self, ck) -> bool:
        if self.job and self.job.done and not self.asked:
            self.asked = True
            ck._vault_at = 0.0
            ck.board.refresh()
            name = self.val("name")
            path = os.path.join(P.vault_root(), name)
            if self.val("gh") and self.job.steps and self.job.steps[0][0]:
                me = self
                cmd = actions.gh_create_command(name, path)

                def go():
                    me.gh_job = actions.Job(actions.gh_create, name, path)
                    ck.sheet = me
                ck.sheet = ConfirmSheet("Create a private GitHub repository?",
                                        [f"This creates {name} on GitHub as a PRIVATE repository and adds it as 'origin'.",
                                         "Nothing is pushed.", "It runs, exactly:", "  " + " ".join(cmd)], go,
                                        "Create on GitHub")
                ck.sheet._back = me
                orig_key = ck.sheet.key

                def key(k, ck_, orig=orig_key):
                    if k == "\x1b":
                        ck_.sheet = me       # declined: back to the result, nothing created
                        return False
                    return orig(k, ck_)
                ck.sheet.key = key
            return True
        return bool(self.job and not self.job.done) or bool(self.gh_job and not self.gh_job.done)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if self.job is not None:
            if k in ENTER and self.job.done and (not self.gh_job or self.gh_job.done):
                ck._sync(time.time(), force=True)
                path = os.path.join(P.vault_root(), self.val("name"))
                p = next((p for p in ck.projects if p.path == path), None)
                if p:
                    ck._activate(p)
                return True
            return False
        if k in ENTER:
            name = self.val("name").strip()
            problem = actions.name_problem(name)
            if problem:
                self.error = problem
                return False
            tier = self.val("tier")
            self.job = actions.Job(actions.create_project, name, self.val("git"), "" if tier == "none" else tier, ck.cli)
            return False
        self.form_key(k)
        return False


class PaletteSheet(Sheet):
    title = "COMMAND PALETTE"
    width, height = 76, 22
    foot = "type to filter · Enter run · Esc"

    def __init__(self, ck):
        self.q = ""
        self.cur = 0
        self.all: list[tuple[str, str, tuple]] = [
            ("Launch agent…", "L", ("launch",)), ("New project…", "^N", ("newproject",)),
            ("Message the board…", "M", ("message",)), ("Stage Queue (Queue Deck)", "D", ("deck",)),
            ("Usage & billing links", "U", ("usage",)), ("GitHub quick peek", "G", ("github",)),
            ("Mint unlock token…", "T", ("token",)), ("Jump to agent window", "J", ("jump",)),
            ("Nudge agent", "N", ("nudge",)), ("Resume / respawn agent", "R", ("resume",)),
            ("Toggle sandbox: jail / host…", "S", ("sandbox",)), ("Pin / unpin project", "*", ("pin",)),
            ("Toggle projects sidebar", "P", ("sidebar",)), ("Ambient showcase view", "V", ("view",)),
            ("Project library", "O", ("library",)), ("Refresh everything", "r", ("refresh",)),
            ("Help: keys and mouse", "?", ("help",)), ("Quit", "Q", ("quit",)),
        ]
        for tid, label in ck.tabs():
            self.all.append((f"Tab: {label}", "", ("tab", tid)))
        for p in ck.projects:
            self.all.append((f"Project: {p.name}", p.tier if not p.locked else "LOCKED", ("project", p)))

    def items(self) -> list:
        words = self.q.lower().split()
        return [i for i in self.all if all(w in i[0].lower() for w in words)]

    def draw(self, v: View, ck, now: float) -> None:
        v.text(1, 0, "› " + self.q + "▏", T.WHITE, None, True)
        items = self.items()
        self.cur = max(0, min(self.cur, len(items) - 1))
        rows = v.h - 2
        top = max(0, min(self.cur - rows + 1, len(items) - rows)) if self.cur >= rows else 0
        for n, (label, key, _) in enumerate(items[top:top + rows]):
            i = top + n
            on = i == self.cur
            if on:
                v.fill(0, 2 + n, v.w, 1, T.SEL_BG)
            v.hit(0, 2 + n, v.w, 1, "sheet_row", i=i)
            v.text(2, 2 + n, fit(label, v.w - 12), T.WHITE if on else T.INK, None, on)
            v.rtext(v.w - 2, 2 + n, key, T.FAINT)
        if not items:
            v.text(2, 2, "Nothing matches.", T.MUTED)

    def _run(self, ck, i: int) -> bool:
        items = self.items()
        if not items:
            return False
        cmd = items[min(i, len(items) - 1)][2]
        ck.sheet = None
        ck.command(*cmd)
        return ck.sheet is None

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ("up", "down"):
            self.cur += 1 if k == "down" else -1
        elif k in ENTER:
            return self._run(ck, self.cur)
        elif k in BACK:
            self.q = self.q[:-1]
        elif typed(k):
            self.q += k
            self.cur = 0
        return False

    def click(self, hid, data, ck, double) -> bool:
        if hid == "sheet_row":
            return self._run(ck, data["i"])
        return False

    def wheel(self, d: int, ck) -> None:
        self.cur = max(0, self.cur - (1 if d > 0 else -1))


HELP = [
    ("PROJECTS", [("P", "show / hide the sidebar"), ("click · Enter", "open a project: the whole board follows"),
                  ("Ctrl-N", "new project in the vault"), ("*", "pin / unpin"), ("S", "sandbox: jail ↔ host (asks first)"),
                  ("G", "git & GitHub quick peek"), ("O", "project library (v1 picker)")]),
    ("AGENTS", [("L", "launch drawer: Claude, Codex, Gemini, Grok, Terminal, Files…"),
                ("T in the drawer", "survive logout: agents run in tmux and outlive their window"),
                ("click", "open the agent's console tab"), ("double-click · J", "jump to its window, or attach if it has none"),
                ("N", "nudge: wake it and offer a check-in message"), ("R", "resume / respawn a stopped agent")]),
    ("MESSAGES", [("Tab · Shift-Tab · 1-9", "switch tab"), ("M · Enter", "write a message as Owner"),
                  ("in the composer", "Tab = who, Shift-Tab = channel, Enter = send, Esc = cancel"),
                  ("wheel · PgUp/PgDn", "scroll"), ("click a message", "expand / collapse it")]),
    ("OWNER", [("→ to NEEDS OWNER, Enter", "release a held task, inspect a root script, mint a token"),
               ("T", "mint an unlock token"), ("every Owner action", "shows the exact command, then asks for the board's code")]),
    ("BOARD", [("D", "Stage Queue: the five-column pipeline"), ("U", "usage, cost estimate, billing links"),
               ("Ctrl-K · /", "command palette"), ("V", "ambient showcase view"), ("r", "refresh"), ("Q", "quit")]),
]


class HelpSheet(Sheet):
    title = "KEYS AND MOUSE"
    width, height = 100, 40
    foot = "everything clickable also has a key · Esc"

    def render(self, root: View, w: int, h: int, ck, now: float) -> None:
        # One column when the terminal is tall enough for all of it; otherwise two, side by side.
        one = sum(len(rows) + 2 for _, rows in HELP) - 1
        self.two = h - 4 < one + 2
        if self.two:
            self.width, self.height = 136, max(sum(len(r) + 2 for _, r in HELP[:2]), sum(len(r) + 2 for _, r in HELP[2:])) + 1
        else:
            self.width, self.height = 100, one + 2
        super().render(root, w, h, ck, now)

    def draw(self, v: View, ck, now: float) -> None:
        cols = (HELP[:2], HELP[2:]) if getattr(self, "two", False) else (HELP,)
        cw = v.w // len(cols)
        kw = 27 if cw >= 70 else 23
        for ci, groups in enumerate(cols):
            x, y = ci * cw, 0
            for head, rows in groups:
                v.text(x + 1, y, head, T.WHITE, None, True)
                y += 1
                for key, what in rows:
                    v.text(x + 3, y, fit(key, kw - 1), T.EMERALD)
                    v.text(x + 3 + kw, y, fit(what, cw - kw - 4), T.INK)
                    y += 1
                y += 1

    def key(self, k: str, ck) -> bool:
        return True


class UsageSheet(Sheet):
    title = "USAGE · LOCAL LOGS"
    width, height = 104, 27
    foot = "1-5 open a page · r re-read · Esc"

    def draw(self, v: View, ck, now: float) -> None:
        s = ck.usage.snap
        src = s.get("sources") or {}
        cols = (("5h", 30), ("today", 42), ("7 days", 54), ("burn / h", 66), ("est. 7d $", 79))
        v.text(1, 0, "tokens processed", T.FAINT)
        for name, x in cols:
            v.rtext(x, 0, name, T.MUTED)
        v.text(82, 0, "last 24 h", T.MUTED)
        y = 1
        if not src:
            v.text(1, 2, "reading local session logs…", T.MUTED)
        for key in U.SOURCES:
            o = src.get(key)
            if not o:
                continue
            hot = key.startswith("claude")
            v.text(1, y, o["label"], T.WHITE if hot else T.INK, None, hot)
            for (name, x), val in zip(cols, (o["5h"]["work"], o["today"]["work"], o["7d"]["work"], o["burn"])):
                v.rtext(x, y, U.human(val) if val else "·", T.WHITE if val and hot else T.INK if val else T.FAINT)
            usd = o["7d"]["usd"]
            v.rtext(79, y, (U.money(usd) + ("+" if o["unpriced"] else "")) if usd else ("no price" if o["unpriced"] else "·"),
                    T.INK if usd else T.FAINT)
            panels.spark(v, 82, y, min(24, v.w - 83), o["spark"], max(max(o["spark"]), 1))
            y += 1
            if o["top_model"]:
                v.text(3, y, fit(f"mostly {o['top_model']} · cache reads {U.human(o['7d']['tok'][2])} in 7 d", v.w - 4), T.FAINT)
            y += 1
        lim = s.get("codex_limits") or {}
        if lim.get("primary"):
            bits = [f"{int((w.get('minutes') or 0) // 60)}h window {w['used']:.0f}%" for w in (lim.get("primary"), lim.get("secondary")) if w]
            v.text(1, y, fit("Codex's own log says: " + " · ".join(bits) + f" (as of {clock(lim.get('ts'))})", v.w - 2), T.MUTED)
            y += 1
        live = ck.usage.live
        if live:
            y += 1
            v.text(1, y, "LIVE CLAUDE SESSIONS (statusLine collector)", T.FAINT)
            y += 1
            for l in live[:4]:
                pct = l.get("context_pct")
                line = f"{fit(os.path.basename(str(l.get('cwd') or '').rstrip('/')) or '?', 24):24} {fit(str(l.get('model') or ''), 16):16}"
                v.text(1, y, line, T.INK)
                if pct is not None:
                    panels.bar(v, 44, y, 12, float(pct) / 100, T.ROSE if float(pct) >= 85 else T.INK)
                    v.text(57, y, f"ctx {float(pct):.0f}%", T.MUTED)
                if l.get("five_hour_pct") is not None:
                    v.text(68, y, f"5h {float(l['five_hour_pct']):.0f}%  7d {float(l.get('seven_day_pct') or 0):.0f}%  (from Claude Code)", T.MUTED)
                y += 1
        elif y < v.h - 9:
            y += 1
            v.text(1, y, "Live context % per lane: opt in to the statusLine collector (docs/COCKPIT-V2.md).", T.FAINT)
            y += 1
        ly = v.h - 8
        v.text(1, ly, "Estimates from logs on this machine. A subscription is not billed per token: the $ column is the API", T.FAINT)
        v.text(1, ly + 1, "list price of the same tokens. The exact server-side figures are on the official pages:", T.FAINT)
        for i, (name, url) in enumerate(U.LINKS):
            v.button(1, ly + 2 + i, f"[{i + 1}] {name}", "sheet_btn", T.WHITE, None, True, key=str(i + 1))
            v.text(42, ly + 2 + i, fit(url, v.w - 43), T.MUTED)

    def tick(self, ck) -> bool:
        v = ck.usage.version
        changed = v != getattr(self, "_v", None)
        self._v = v
        return changed

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k.isdigit() and 1 <= int(k) <= len(U.LINKS):
            name, url = U.LINKS[int(k) - 1]
            err = actions.open_url(url)
            ck.say(f"{name}: {err}" if err else f"Opened {name} in the browser.", bool(err))
        elif k in ("r", "R"):
            ck.usage.refresh()
        return False


class GitSheet(Sheet):
    width, height = 100, 28
    foot = "O open on GitHub · r refresh · Esc"

    def __init__(self, ck, project):
        self.p = project
        self.title = f"GIT · {project.name.upper()}"

    def tick(self, ck) -> bool:
        v = ck.git.version
        changed = v != getattr(self, "_v", None)
        self._v = v
        return changed

    def draw(self, v: View, ck, now: float) -> None:
        pk = ck.git.peeks.get(self.p.path)
        st = (pk or {}).get("status") or ck.git.status.get(self.p.path)
        v.text(1, 0, fit(gitstat.describe(st), v.w - 2), T.WHITE, None, True)
        if st and st.get("branch"):
            v.text(1, 1, fit(f"on {st['branch']}" + (f" → {st['upstream']}" if st.get("upstream") else ""), v.w - 2), T.MUTED)
        if not pk:
            v.text(1, 3, "reading…", T.MUTED)
            return
        v.text(1, 2, fit(pk["url"] or "no remote", v.w - 2), T.FAINT)
        y = 4
        v.text(1, y, "RECENT COMMITS", T.FAINT)
        for cmt in pk["commits"][:8]:
            y += 1
            v.text(1, y, cmt["sha"], T.EMERALD)
            v.text(10, y, fit(cmt["subject"], v.w - 24), T.INK)
            v.rtext(v.w - 2, y, ago(now - cmt["ts"]) if cmt["ts"] else "", T.FAINT)
        if not pk["commits"]:
            y += 1
            v.text(1, y, "no commits yet", T.MUTED)
        y += 2
        if pk["github"] != "ok":
            v.text(1, y, fit("GitHub: " + pk["github"], v.w - 2), T.AMBER if "offline" in pk["github"] else T.MUTED)
            return
        for title, key in (("OPEN PULL REQUESTS", "prs"), ("OPEN ISSUES", "issues")):
            v.text(1, y, f"{title} · {len(pk[key])}", T.FAINT)
            for it in pk[key][:5]:
                y += 1
                if y >= v.h:
                    return
                v.text(1, y, f"#{it['number']}", T.WHITE)
                v.text(8, y, fit(("draft · " if it.get("draft") else "") + it["title"], v.w - 9), T.INK)
            y += 2

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ("o", "O"):
            pk = ck.git.peeks.get(self.p.path) or {}
            err = actions.open_url(pk.get("url") or "")
            ck.say(f"GitHub: {err}" if err else "Opened in the browser.", bool(err))
        elif k in ("r", "R"):
            ck.git.want_peek(self.p.path, force=True)
        return False


class TaskSheet(Sheet):
    width, height = 100, 28
    foot = "J jump · O thread · + raise priority · Esc"

    def __init__(self, ck, card: dict):
        self.c = card
        self.title = f"{card['id']} · {card['state'].replace('_', ' ')}"

    def draw(self, v: View, ck, now: float) -> None:
        c, t = self.c, self.c["task"]
        y = 0
        for part in wrap(c["title"], v.w - 2, 2):
            v.text(1, y, part, T.WHITE, None, True)
            y += 1
        v.text(1, y, fit(f"lane {c['lane']}{' (PAUSED)' if c['paused'] else ''} · priority {c['priority']} · {t['tier']} tier"
                         + (f" · specialist {t['specialist']}" if t["specialist"] else "")
                         + f" · cycle {t['cycle']} · strikes {t['strikes']}", v.w - 2), T.MUTED)
        y += 2
        v.text(1, y, "DEPENDS ON", T.FAINT)
        if not c["deps"]:
            v.text(14, y, "nothing: it can start as soon as its lane is free", T.MUTED)
        for d in c["deps"]:
            y += 1
            done = d not in c["waiting"]
            v.put(2, y, "✓" if done else "…", T.EMERALD if done else T.AMBER)
            other = next((x for x in ck.board.snap.get("tasks") or [] if x["id"] == d), None)
            v.text(4, y, fit(f"{d}  {(other or {}).get('state', '?')}  {(other or {}).get('title', '')}", v.w - 5), T.INK if not done else T.MUTED)
        y += 2
        v.text(1, y, "WORKTREE", T.FAINT)
        v.text(14, y, fit_path(P.tilde(c["worktree"]), v.w - 15) if c["worktree"] else
               fit("none yet" + (" (pre-staged when its ticket is issued)" if c["state"] in ("STAGED", "QUEUED") else ""), v.w - 15), T.INK)
        y += 1
        v.text(1, y, "TICKETS", T.FAINT)
        tks = [k for k in ck.board.snap.get("tickets") or [] if k["task"] == c["id"]][-4:]
        if not tks:
            v.text(14, y, c["prestaged"] or "none issued", T.MUTED)
        for k in tks:
            v.text(14, y, fit(f"{k['id']} {k['role']} {k['status']} · {k['agent']}", v.w - 15), T.INK)
            y += 1
        y += 1
        v.text(1, y, "THREAD", T.FAINT)
        msgs = [m for m in ck.board.snap.get("feed") or [] if m["task"] == c["id"]][: max(0, (v.h - y - 3) // 2)]
        if not msgs:
            v.text(14, y, "no messages about this task yet", T.MUTED)
        for m in msgs:
            y += 1
            v.text(1, y, f"{clock(m['ts'])}  {m['author']}", T.MUTED)
            y += 1
            v.text(3, y, fit(m["body"], v.w - 4), T.INK)
        x = 1
        if c["builder"] or c["verifier"]:
            x = self.btn(v, x, v.h - 1, "[J] Jump to agent", "j")
        x = self.btn(v, x, v.h - 1, "[O] Open thread tab", "o")
        if c["state"] in ("STAGED", "QUEUED") and c["priority"] > 1:
            x = self.btn(v, x, v.h - 1, "[+] Raise priority", "+", T.AMBER)
        self.btn(v, x, v.h - 1, "[Esc] Close", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        c = self.c
        if k == "\x1b":
            return True
        who = (c["builder"] or c["verifier"] or {}).get("agent")
        row = next((r for r in ck.rows if r["key"] == who), None)
        if k in ("j", "J") and who:
            ck.jump(row)
            return True
        if k in ("o", "O"):
            ck.tab = "agent:" + row["key"] if row else "all"
            return True
        if k == "+" and c["state"] in ("STAGED", "QUEUED") and c["priority"] > 1:
            if not ck._deck.get("engine"):
                ck.say("Priority changes need the Queue Deck engine on the board (see docs/COCKPIT-V2.md).", True)
                return True
            new = c["priority"] - 1
            ck.sheet = OwnerSheet(ck, f"Raise {c['id']} to priority {new}", actions.priority_args(c["id"], new),
                                  [f"{c['id']}  {c['title']}", f"Priority {c['priority']} → {new} (1 is first)."],
                                  on_ok=lambda run: (ck.board.refresh(), ck.say(f"{c['id']} is now priority {new}.")))
        return False


class LaneSheet(Sheet):
    width, height = 84, 11
    foot = ""

    def __init__(self, ck, lane: str, paused: bool):
        self.lane, self.paused = lane, paused
        self.title = f"LANE {lane.upper()}"

    def draw(self, v: View, ck, now: float) -> None:
        if self.paused:
            v.text(1, 0, f"The {self.lane} lane is paused: nothing new is handed to it.", T.AMBER)
            v.text(1, 1, "Resume lets waiting agents pick up their next ready ticket at once.", T.MUTED)
        else:
            v.text(1, 0, f"Pause the {self.lane} lane?", T.WHITE, None, True)
            v.text(1, 1, "Work already in flight carries on. No new ticket is issued or claimed in this lane until you resume.", T.MUTED)
        if not ck._deck.get("engine"):
            v.text(1, 3, "This board does not have the Queue Deck engine yet, so lanes cannot be paused from here.", T.ROSE)
            v.text(1, 4, "See docs/COCKPIT-V2.md → Queue Deck cutover.", T.FAINT)
            self.btn(v, 1, v.h - 1, "[Esc] Close", "\x1b", T.MUTED)
            return
        x = self.btn(v, 1, v.h - 1, "[Enter] Resume lane" if self.paused else "[Enter] Pause lane", "\r", T.EMERALD)
        self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ENTER and ck._deck.get("engine"):
            p = ck.project
            verb = "Resume" if self.paused else "Pause"
            ck.sheet = OwnerSheet(ck, f"{verb} lane {self.lane}",
                                  actions.lane_args(p.board_id, self.lane, not self.paused, "Paused by Owner from the board"),
                                  [f"{verb} the {self.lane} lane of {p.board_id}."],
                                  on_ok=lambda run: (ck.board.refresh(), ck.say(f"Lane {self.lane} {verb.lower()}d.")))
        return False


class SandboxSheet(Sheet):
    width, height = 86, 13
    foot = ""

    def __init__(self, ck, project):
        self.p = project
        self.to_host = project.sandbox == "jail"
        self.title = f"SANDBOX · {project.name.upper()}"

    def draw(self, v: View, ck, now: float) -> None:
        if self.to_host:
            v.text(1, 0, "Switch this project from JAIL to HOST?", T.AMBER, None, True)
            lines = ["Agents launched here will run on the real desktop and can read everything you can:",
                     "Documents, keys, every other project. The jail is the default for a reason.",
                     "Only do this for OS-level work that truly needs the host."]
        else:
            v.text(1, 0, "Put this project back in the JAIL?", T.EMERALD, None, True)
            lines = ["Agents launched here will see only this project, the board socket and their own sign-in."]
        for i, line in enumerate(lines):
            v.text(1, 2 + i, fit(line, v.w - 2), T.INK)
        v.text(1, 6, fit(f"Written to {P.tilde(ck.policy.path)} (private to you). Agents already running keep what they have.", v.w - 2), T.FAINT)
        x = self.btn(v, 1, v.h - 1, "[Enter] Switch to HOST" if self.to_host else "[Enter] Switch to JAIL", "\r",
                     T.AMBER if self.to_host else T.EMERALD)
        self.btn(v, x, v.h - 1, "[Esc] Cancel", "\x1b", T.MUTED)

    def key(self, k: str, ck) -> bool:
        if k == "\x1b":
            return True
        if k in ENTER:
            try:
                ck.policy.set(self.p.path, sandbox="host" if self.to_host else None)
            except OSError as e:
                ck.say(f"Could not write the policy: {e}", True)
                return True
            ck._sig = None
            ck.say(f"{self.p.name} is now {'HOST' if self.to_host else 'JAIL'} for new agents.")
            return True
        return False
