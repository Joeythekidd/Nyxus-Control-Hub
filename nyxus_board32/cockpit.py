"""Mission Control: the clickable cockpit.

    ┌ header: health strip · clock ─────────────────────────────────────────┐
    │ banner: NEEDS OWNER (pulsing plum, only when something waits on you)  │
    ├───────────┬──────────────────────────────────────┬────────────────────┤
    │ PROJECTS  │ AGENTS & LANES            [+ Launch] │ HEAD               │
    │ sidebar   ├──────────────────────────────────────┤ PIPELINE           │
    │           │ [All Board][Head][Alerts][Stage Queue]│ NEEDS OWNER queue  │
    │           │ message board / agent console         │ USAGE              │
    │           │ [Type message…]                       │ ALERTS             │
    └───────────┴──────────────────────────────────────┴────────────────────┘

Everything on screen that does something is a hit box and has a key. The
cockpit itself only reads; what it can change goes through actions.py and
always asks first.
"""

from __future__ import annotations

import os
import threading
import time

from . import actions, agents, deskpanels as DP, gitstat, notify, panels, projects as P, sheets, theme as T, usage as U
from .board import Board
from .canvas import View
from .library import load_state, save_state, wrap
from .term import Mouse, Paste
from .textutil import ago, clock, fit
from .watchdog import Watchdog

SIDE_W = 34
WIDE = 170            # at this width the sidebar is pinned open
CHANNELS = ("owner", "board", "handoff", "alert")
BASE_TABS = (("all", "All Board"), ("head", "Head"), ("alerts", "Alerts"), ("queue", "Stage Queue"))
REGIONS = ("side", "agents", "console", "owner")
ROLE_FG = {"head": T.WHITE, "builder": 0xF0A8CB, "verifier": 0xCDB6E0, "owner": T.EMERALD, "system": T.MUTED}
HEALTH_FG = {"dead": T.RED, "idle": T.AMBER, "loop": T.MAGENTA, "working": T.GREEN}
DECK_COLS = (("staged", "STAGED / QUEUED"), ("building", "BUILDING"), ("verify", "STAGE 1 VERIFY"),
             ("head", "STAGE 2 HEAD"), ("landed", "LANDED"))
KEYS_HELP = "P projects  L launch  M message  J jump  Tab tabs  D deck  U usage  G git  ^K palette  V view  ? help  Q quit"


def deck(snap: dict, now: float) -> dict:
    """The five pipeline columns, from the snapshot (plus the queue engine's view when the board has one)."""
    tasks = snap.get("tasks") or []
    by_id = {t["id"]: t for t in tasks}
    q = snap.get("queue") or {}
    qtasks = {str(t.get("id")): t for t in q.get("tasks") or [] if isinstance(t, dict)}
    paused = {str(l.get("lane")): l for l in q.get("lanes") or [] if isinstance(l, dict) and l.get("paused")}
    live: dict[str, list] = {}
    for tk in snap.get("tickets") or []:
        if tk["status"] in ("ACTIVE", "ISSUED", "SUBMITTED"):
            live.setdefault(tk["task"], []).append(tk)
    cols: dict[str, list] = {k: [] for k, _ in DECK_COLS}
    held = []
    for t in tasks:
        qt = qtasks.get(t["id"]) or {}
        deps = [str(d) for d in (qt.get("depends_on") or t.get("depends_on") or [])]
        waiting = [d for d in deps if (by_id.get(d) or {}).get("state") != "LANDED"]
        lane = str(qt.get("lane") or t.get("lane") or "opus")
        tks = live.get(t["id"]) or []
        builder = next((k for k in tks if k["role"] == "builder"), None)
        verifier = next((k for k in tks if k["role"] == "verifier"), None)
        card = {"id": t["id"], "title": t["title"], "state": t["state"], "lane": lane, "priority": t["priority"],
                "deps": deps, "waiting": waiting, "builder": builder, "verifier": verifier, "task": t,
                "worktree": qt.get("worktree") or (builder or {}).get("worktree") or "",
                "prestaged": qt.get("ticket") or "", "paused": lane in paused, "since": t.get("updated")}
        st = t["state"]
        if st in ("STAGED", "QUEUED"):
            card["ready"] = st == "QUEUED" and not waiting
            card["sub"] = ("waits on " + ", ".join(waiting)) if waiting or st == "STAGED" else \
                ("READY" + (f" · {card['prestaged']} pre-staged" if card["prestaged"] else
                            f" · {builder['id']} issued" if builder else ""))
            if st == "STAGED" and not waiting:
                card["sub"] = "staged"
            cols["staged"].append(card)
        elif st == "BUILDING":
            who = builder["agent"] if builder else "no builder ticket"
            card["sub"] = f"{who} · {ago(now - (builder.get('created') or t.get('updated') or now))}" if builder else who
            cols["building"].append(card)
        elif st == "STAGE_1_VERIFY":
            card["sub"] = (f"{verifier['agent']} checking" if verifier and verifier["status"] == "ACTIVE"
                           else "waiting for a verifier") + (f" · {ago(now - t['updated'])}" if t.get("updated") else "")
            cols["verify"].append(card)
        elif st == "STAGE_2_HEAD":
            card["sub"] = "Stage 1 passed · waiting on Head" + (f" · {ago(now - t['updated'])}" if t.get("updated") else "")
            cols["head"].append(card)
        elif st == "LANDED":
            card["sub"] = "landed " + (clock(t.get("landed") or t.get("updated")) if (t.get("landed") or t.get("updated")) else "")
            cols["landed"].append(card)
        elif st in ("HELD", "NEEDS_OWNER"):
            card["sub"] = t["hold_reason"] or "held"
            held.append(card)
    cols["staged"].sort(key=lambda c: (c["lane"], not c.get("ready"), c["priority"], c["id"]))
    for k in ("building", "verify", "head"):
        cols[k].sort(key=lambda c: (c["priority"], c["id"]))
    cols["landed"].sort(key=lambda c: -(c["task"].get("landed") or c["task"].get("updated") or 0))
    lanes = sorted({c["lane"] for c in cols["staged"] + cols["building"]} | set(paused)
                   | {str(l.get("lane")) for l in q.get("lanes") or [] if isinstance(l, dict)})
    return {"cols": cols, "held": held, "lanes": lanes, "paused": paused, "engine": bool(snap.get("queue"))}


class Cockpit:
    def __init__(self, app):
        self.app = app
        self.board: Board = app.board
        self.cli = self.board.cli
        self.tracker = agents.Tracker()
        self.git = gitstat.GitCache()
        self.usage = U.Usage()
        self.policy = P.Policy()
        self.memory = load_state()
        self.persist = bool(self.memory.get("@board", {}).get("persist", True))   # agents outlive their window (tmux)
        self.watchdog = Watchdog()
        self.notifier = notify.Notifier(self.cli, health_fn=None)
        self.notifier.usage_fn = lambda: self.usage.snap     # budget warnings reuse the summary already on screen
        self.health: dict[str, dict] = {}
        self.projects: list[P.Project] = []
        self.active = ""                 # path of the project every panel shows
        self._born = time.monotonic()
        self.side_open = True
        self.side_cur = 0
        self.side_top = 0
        self.focus = "console"
        self.rows: list[dict] = []
        self.row_cur = 0
        self.oq: list[dict] = []
        self.oq_cur = 0
        self.tab = "all"
        self.scroll: dict[str, int] = {}
        self.expanded: set = set()
        self.composing = False
        self.draft = ""
        self.target = 0
        self.channel = 0
        self.sheet: sheets.Sheet | None = None
        self.toast: tuple[str, bool, float] | None = None
        self.dirty = True
        self.pulses: list[tuple] = []
        self.deck_cur = [0, 0]
        self._deck: dict = {}
        self._sig = None
        self._vault_at = 0.0
        self._vault: list[P.Project] = []
        self._free = None
        self._last_click = (None, 0.0)
        self._stop = threading.Event()
        self._pending_other: dict[str, int] = {}
        self._health_thread = threading.Thread(target=self._health_loop, name="health", daemon=True)
        self.want = None                 # a request for the app: "quit", "library", "ambient"

    # ── lifecycle ────────────────────────────────────────────────────
    def start(self) -> None:
        for t in (self.tracker, self.git, self.usage, self._health_thread):
            t.start()
        if not os.environ.get("NYXUS_BOARD32_NO_NOTIFIER"):
            from .watchdog import project_health
            self.notifier.health_fn = project_health
            self.notifier.start()
        self._sync(time.time(), force=True)

    def stop(self) -> None:
        self._stop.set()
        for t in (self.tracker, self.git, self.usage, self.notifier):
            t.stop()
        if self.sheet:
            self.sheet.close(self)

    def _health_loop(self) -> None:
        while not self._stop.wait(4.0):
            p = self.project
            if p is None or p.locked:
                continue
            try:
                found = self.watchdog.project(p.name, self.tracker.sessions, self.board.snap)
            except Exception:
                continue
            new = {h["role"]: h for h in found}
            if {k: (v["state"], v["badge"]) for k, v in new.items()} != \
                    {k: (v["state"], v["badge"]) for k, v in self.health.items()}:
                self.dirty = True
            self.health = new

    # ── data ─────────────────────────────────────────────────────────
    @property
    def project(self) -> P.Project | None:
        for p in self.projects:
            if p.path == self.active:
                return p
        return None

    def say(self, msg: str, bad: bool = False, secs: float = 5.0) -> None:
        self.toast = (msg, bad, time.monotonic() + secs)
        self.dirty = True

    def _sync(self, now: float, force: bool = False) -> None:
        """Fold every background source into what the panels draw. Cheap unless something changed."""
        mono = time.monotonic()
        if force or mono - self._vault_at > 5.0:
            self._vault_at = mono
            self._vault = P.list_vault()
            self.policy.load()
            self._free = P.free_space(P.vault_root())
            try:
                with open(os.path.join(P.runtime_dir(), "pending.json")) as f:
                    import json
                    raw = json.load(f)
                self._pending_other = {str(k): int(v) for k, v in (raw.get("projects") or {}).items()}
            except (OSError, ValueError, AttributeError, TypeError):
                pass
        snap = self.board.snap
        sig = (snap.get("version"), self.tracker.version, self.git.version, self.usage.version, self.policy._mtime,
               tuple((p.name, p.active) for p in self._vault), len(self.board.projects), self.notifier.rounds)
        if sig == self._sig and not force:
            return
        self._sig = sig
        self.dirty = True
        merged = P.merge([_copy(p) for p in self._vault], self.board.projects, self.policy, self.memory)
        busy = {p.path: self.board.busy.get(p.board_id or "", 0) + self.tracker.running_count(p.name) for p in merged}
        old_key = self.projects[self.side_cur].path if self.projects and self.side_cur < len(self.projects) else None
        self.projects = P.order(merged, busy)
        if not self.active or self.project is None:
            # The project asked for (or picked by autoproject, or adopted by the
            # board poller since). A registered project outside the vault only
            # shows up once the board's project list is in, so give that a
            # moment before falling back to the first folder in the sidebar.
            want = self.app.args.project or self.board.project
            first = next((p for p in self.projects if want and (p.board_id == want or p.name == want)), None)
            waiting = first is None and want and not self.board.projects_ok and mono - self._born < 4.0
            first = first or (None if waiting else next((p for p in self.projects if not p.locked), None))
            if first:
                self._activate(first, remember=False)
            elif waiting:
                self._sig = None             # look again next frame
        if self.project is not None:
            self._point_board(self.project)      # registration may have become known since it was opened
            snap = self.board.snap
        if old_key:
            self.side_cur = next((i for i, p in enumerate(self.projects) if p.path == old_key), 0)
        elif self.project:
            self.side_cur = self.projects.index(self.project)
        self.git.watch([p.path for p in self.projects if not p.locked and p.path != self.active][:60]
                       if not self.active else [self.active] + [p.path for p in self.projects
                                                               if not p.locked and p.path != self.active][:60])
        self._build_rows(snap, now)
        health = [h for h in self.health.values()]
        self.oq = notify.pending_owner(snap, now, health) if snap.get("ok") else []
        self.oq_cur = min(self.oq_cur, max(0, len(self.oq) - 1))
        self._deck = deck(snap, now) if snap.get("registered", True) else {}
        if self.tab.startswith("agent:") and self.tab[6:] not in {r["key"] for r in self.rows}:
            self.tab = "all"

    def _build_rows(self, snap: dict, now: float) -> None:
        p = self.project
        rows, used = [], set()
        sessions = self.tracker.for_project(p.name) if p else []
        live = U.live_sessions(now) if self.usage.version else []
        for a in snap.get("agents") or []:
            claimed = a["agent"] != "unclaimed"
            short = agents.short_name(a["agent"]) if claimed else a["lane"]
            s = next((s for s in sessions if s["role"] == short and s["role"] not in used), None) if claimed else None
            if s:
                used.add(s["role"])
            rows.append({"key": a["agent"] if claimed else a["id"], "name": a["agent"] if claimed else f"{a['lane']} lane",
                         "short": short, "ticket": a, "session": s})
        for s in sessions:
            if s["role"] in used or s["role"] == "jailshell":
                continue
            if not s["running"] and now - float(s.get("ended") or s.get("started") or 0) > 12 * 3600:
                continue
            rows.append({"key": "s:" + s["role"], "name": s["role"], "short": s["role"], "ticket": None, "session": s})
        for r in rows:
            cwds = {c for c in ((r["session"] or {}).get("dir"), (r["ticket"] or {}).get("worktree")) if c}
            r["ctx"] = next((l for l in live if l.get("cwd") in cwds or l.get("project_dir") in cwds), None)
            r["health"] = self.health.get((r["session"] or {}).get("role") or "")
        self.rows = rows
        self.row_cur = min(self.row_cur, max(0, len(rows) - 1))

    def _point_board(self, p: P.Project) -> None:
        """Aim the board poller at this project (or at nothing, for a local or locked one)."""
        if p.locked:
            self.board.set_project(p.name, registered=False, note="Locked folder. Its contents are never read.")
        elif p.board_id:
            self.board.set_project(p.board_id, registered=True)
        elif self.board.projects_ok:
            self.board.set_project(p.name, registered=False,
                                   note="This project is not registered on the nyxus-board yet (LOCAL).")
        else:
            self.board.set_project(p.name, registered=True)      # the project list is not in yet: assume, then correct

    def _activate(self, p: P.Project, remember: bool = True) -> None:
        """Point the whole board at another project."""
        if p.locked:
            self.say(f"{p.name} is locked: Terminal and Files only (press L).", True)
        self.active = p.path
        self._point_board(p)
        self.tab, self.scroll, self.expanded, self.row_cur, self.oq_cur = "all", {}, set(), 0, 0
        self.composing, self.draft, self.health = False, "", {}
        if remember:
            P.touch_opened(self.memory, p.path)
            save_state(self.memory)
        self.git.refresh(p.path)
        self._sig = None
        self.dirty = True

    # ── things the UI can do ─────────────────────────────────────────
    def tabs(self) -> list[tuple[str, str]]:
        out = list(BASE_TABS)
        seen = set()
        for r in self.rows:
            if r["key"] not in seen:
                seen.add(r["key"])
                out.append(("agent:" + r["key"], r["short"]))
        return out

    def row_for_tab(self) -> dict | None:
        if self.tab.startswith("agent:"):
            return next((r for r in self.rows if r["key"] == self.tab[6:]), None)
        if self.focus == "agents" and self.rows:
            return self.rows[self.row_cur]
        return None

    def targets(self) -> list[str]:
        out = ["@head", "@all"]
        r = self.row_for_tab()
        if r and r["ticket"] and r["ticket"]["agent"] != "unclaimed":
            out.insert(0, "@" + r["ticket"]["agent"])
        return out

    def open_composer(self, text: str = "", target: str | None = None) -> None:
        p = self.project
        if not p or not p.board_id:
            self.say("Messages go to a board project. This one is not registered.", True)
            return
        self.composing, self.draft, self.focus = True, text, "console"
        ts = self.targets()
        self.target = ts.index(target) if target in ts else 0
        self.dirty = True

    def send_message(self) -> None:
        p, text = self.project, self.draft.strip()
        if not text or not p or not p.board_id:
            return
        target = self.targets()[self.target % len(self.targets())]
        body = text if target.lower() in text.lower() else f"{target} {text}"
        channel = CHANNELS[self.channel]
        r = self.row_for_tab()
        task = r["ticket"]["task"] if r and r["ticket"] and target not in ("@head", "@all") else ""
        args = actions.post_args(p.board_id, channel, body, task)

        def done(run, ck=self):
            ck.composing, ck.draft = False, ""
            ck.board.refresh()
            ck.say("Posted to the board.")
        self.sheet = sheets.OwnerSheet(self, "Post as Owner", args, [f"to {target} on the {channel} channel", body],
                                       on_ok=done)
        self.dirty = True

    def jump(self, row: dict | None) -> None:
        p = self.project
        if not row or not p:
            self.say("Pick an agent first.", True)
            return
        role = (row["session"] or {}).get("role") or row["short"]
        if self.tracker.detached(p.name, role):
            self.attach(role)
            return
        if not self.tracker.window(p.name, role) and not row["session"] and not os.environ.get("NYXUS_BOARD32_DRYRUN"):
            self.say(f"No window for {row['name']}: it was not launched from this board.", True)
            return
        err = self.tracker.jump(p.name, role)
        self.say(f"Jump: {err}" if err else f"Jumped to {row['name']}.", bool(err))

    def nudge(self, row: dict | None) -> None:
        p = self.project
        if not row or not p or not p.board_id:
            self.say("Pick an agent on a board project first.", True)
            return
        who = row["ticket"]["agent"] if row["ticket"] and row["ticket"]["agent"] != "unclaimed" else row["short"]
        notify.emit_wake(p.board_id, f"agent:{who}", "nudge", "The Owner is checking in on you",
                         "Post a one-line status on the board, then carry on.", (row["ticket"] or {}).get("task", ""))
        self.tab = "agent:" + row["key"]
        self.open_composer("status check: please post a one-line update on what you are doing.", "@" + who)
        self.say(f"Wake sent to {who}. Enter also posts the check-in on the board; Esc skips it.")

    def resume(self, row: dict | None) -> None:
        p = self.project
        if not row or not p or not row["session"]:
            self.say("Only agents launched from this board can be resumed here (press L to launch one).", True)
            return
        role = row["session"]["role"]
        if row["session"].get("running"):
            self.jump(row)
            return
        second = role.endswith("-2")
        entry = agents.BY_KEY.get(role[:-2] if second else role)
        if not entry:
            self.say(f"Do not know how to resume {role}.", True)
            return
        self.launch(entry, second, resume=True)

    def launch(self, entry: agents.Entry, second: bool = False, resume: bool = False) -> None:
        p = self.project
        if not p:
            return
        if entry.key == "github":
            remote = gitstat.remote_url(p.path)
        else:
            remote = ""
        plan = agents.plan(entry, p, second, resume, remote, p.run, self.persist)
        if not plan.ok:
            self.say(f"{entry.label}: {plan.why}", True)
            return
        if plan.tracked and self.tracker.running(p.name, plan.role):
            if self.tracker.detached(p.name, plan.role):
                self.attach(plan.role)
                return
            err = self.tracker.jump(p.name, plan.role)
            self.say(f"{plan.role} is already running: jumped to it." if not err else f"{plan.role} is running ({err})")
            return
        err = agents.dispatch(plan.command)
        if err:
            self.say(f"{entry.label}: {err}", True)
            return
        where = f" [{plan.sandbox.upper()}]" if plan.sandbox else ""
        self.say(f"Launched {entry.label}{' · 2nd' if second and entry.second_ok else ''}{where} in {p.name}"
                 + (" · survives logout." if plan.persist else "."))
        self.tracker.poke()

    def attach(self, role: str) -> None:
        """Open a new window onto an agent that is running in tmux without one."""
        p = self.project
        cmd = agents.attach_command(p, role) if p else None
        if not cmd:
            self.say("Attach needs ghostty and tmux.", True)
            return
        err = agents.dispatch(cmd)
        self.say(f"Attach: {err}" if err else f"Opened a window onto {role} (it kept running the whole time).", bool(err))
        self.tracker.poke()

    def toggle_persist(self) -> None:
        self.persist = not self.persist
        self.memory.setdefault("@board", {})["persist"] = self.persist
        save_state(self.memory)

    def toggle_pin(self) -> None:
        if not self.projects:
            return
        p = self.projects[self.side_cur]
        m = self.memory.setdefault(p.path, {})
        m["pinned"] = not m.get("pinned")
        save_state(self.memory)
        self._sig = None

    def open_owner_item(self, item: dict) -> None:
        p = self.project
        if not p or not p.board_id:
            return
        kind, ref = item["kind"], item["ref"]
        if kind == "unhold":
            self.sheet = sheets.UnholdSheet(self, ref)
        elif kind == "root":
            self.sheet = sheets.RootSheet(self, ref)
        elif kind == "token":
            self.sheet = sheets.TokenSheet(self, ref)
        elif kind == "agent":
            row = next((r for r in self.rows if (r["session"] or {}).get("role") == ref["role"]), None)
            if row:
                self.tab, self.focus = "agent:" + row["key"], "console"
        else:
            self.expanded.add(ref.get("id"))
            self.tab = "alerts"
            self.open_composer("", "@" + ref["author"] if ref.get("author") else None)
        self.dirty = True

    def command(self, name: str, arg=None) -> None:
        """Every action by name: keys, clicks and the palette all end up here."""
        p = self.project
        if name == "quit":
            self.want = "quit"
        elif name == "sidebar":
            self.side_open = not self.side_open
            if self.side_open:
                self.focus = "side"
        elif name == "launch":
            self.sheet = sheets.LaunchSheet(self)
        elif name == "message":
            self.open_composer()
        elif name == "jump":
            self.jump(self.row_for_tab())
        elif name == "nudge":
            self.nudge(self.row_for_tab())
        elif name == "resume":
            self.resume(self.row_for_tab())
        elif name == "view":
            self.want = "ambient"
        elif name == "library":
            self.want = "library"
        elif name == "deck":
            self.tab = "all" if self.tab == "queue" else "queue"
            self.focus = "console"
        elif name == "usage":
            self.sheet = sheets.UsageSheet(self)
        elif name == "github":
            if p and not p.locked:
                self.git.want_peek(p.path, force=True)
                self.sheet = sheets.GitSheet(self, p)
            else:
                self.say("Locked folder: git is never inspected.", True)
        elif name == "newproject":
            self.sheet = sheets.NewProjectSheet(self)
        elif name == "palette":
            self.sheet = sheets.PaletteSheet(self)
        elif name == "help":
            self.sheet = sheets.HelpSheet(self)
        elif name == "refresh":
            self.board.refresh()
            self.usage.refresh()
            self.tracker.poke()
            if p:
                self.git.refresh(p.path)
            self.say("Refreshing.", secs=1.5)
        elif name == "sandbox":
            if p and p.in_vault and not p.locked:
                self.sheet = sheets.SandboxSheet(self, p)
            else:
                self.say("Only projects in the vault have a sandbox setting.", True)
        elif name == "pin":
            self.toggle_pin()
        elif name == "token":
            if p and p.board_id:
                self.sheet = sheets.TokenSheet(self, None)
        elif name == "tab":
            self.tab = arg
        elif name == "project":
            self._activate(arg)
        self.dirty = True

    # ── input ────────────────────────────────────────────────────────
    def handle(self, events: list, now: float) -> None:
        for ev in events:
            self.dirty = True
            if isinstance(ev, Mouse):
                self._mouse(ev)
            elif isinstance(ev, Paste):
                text = " ".join(ev.text.split())
                if self.sheet:
                    self.sheet.paste(text, self)
                elif self.composing:
                    self.draft = (self.draft + text)[:1500]
            elif self.sheet:
                if self.sheet.key(ev, self):
                    self.close_sheet()
            elif self.composing:
                self._compose_key(ev)
            else:
                self._key(ev)
            if self.want:
                return

    def close_sheet(self) -> None:
        if self.sheet:
            self.sheet.close(self)
        self.sheet = None
        self.dirty = True

    def _compose_key(self, k: str) -> None:
        if k == "\x1b":
            self.composing = False
        elif k in ("\r", "\n"):
            self.send_message()
        elif k == "\t":
            self.target = (self.target + 1) % len(self.targets())
        elif k == "backtab":
            self.channel = (self.channel + 1) % len(CHANNELS)
        elif k in ("\x7f", "\x08"):
            self.draft = self.draft[:-1]
        elif k == "\x15":
            self.draft = ""
        elif k in ("pgup", "pgdn"):
            self._scroll(8 if k == "pgup" else -8)
        elif len(k) == 1 and k.isprintable():
            self.draft = (self.draft + k)[:1500]

    def _scroll(self, d: int) -> None:
        self.scroll[self.tab] = max(0, self.scroll.get(self.tab, 0) + d)

    def _key(self, k: str) -> None:
        simple = {"q": "quit", "Q": "quit", "\x03": "quit", "\x04": "quit", "p": "sidebar", "P": "sidebar",
                  "l": "launch", "L": "launch", "m": "message", "M": "message", "j": "jump", "J": "jump",
                  "v": "view", "V": "view", "o": "library", "O": "library", "d": "deck", "D": "deck",
                  "u": "usage", "U": "usage", "g": "github", "G": "github", "\x0e": "newproject",
                  "\x0b": "palette", "/": "palette", "?": "help", "r": "refresh", "f5": "refresh",
                  "n": "nudge", "N": "nudge", "R": "resume", "s": "sandbox", "S": "sandbox", "*": "pin",
                  "t": "token", "T": "token"}
        if k in simple:
            self.command(simple[k])
            return
        tabs = self.tabs()
        ids = [t for t, _ in tabs]
        if k in ("\t", "backtab"):
            i = ids.index(self.tab) if self.tab in ids else 0
            self.tab = ids[(i + (1 if k == "\t" else -1)) % len(ids)]
            self.focus = "console"
        elif k.isdigit() and k != "0" and int(k) <= len(ids):
            self.tab, self.focus = ids[int(k) - 1], "console"
        elif k in ("pgup", "pgdn"):
            self._scroll(8 if k == "pgup" else -8)
        elif k == "home":
            self.scroll[self.tab] = 10 ** 6
        elif k == "end":
            self.scroll[self.tab] = 0
        elif k in ("left", "right"):
            if self.tab == "queue" and self.focus == "console":
                if (k == "left" and self.deck_cur[0] > 0) or (k == "right" and self.deck_cur[0] < len(DECK_COLS) - 1):
                    self.deck_cur = [self.deck_cur[0] + (1 if k == "right" else -1), 0]
                    return
            order = [r for r in REGIONS if r != "side" or self._side_shown()]
            i = order.index(self.focus) if self.focus in order else 0
            self.focus = order[(i + (1 if k == "right" else -1)) % len(order)]
        elif k in ("up", "down"):
            d = 1 if k == "down" else -1
            if self.focus == "side" and self.projects:
                self.side_cur = max(0, min(len(self.projects) - 1, self.side_cur + d))
            elif self.focus == "agents" and self.rows:
                self.row_cur = max(0, min(len(self.rows) - 1, self.row_cur + d))
            elif self.focus == "owner" and self.oq:
                self.oq_cur = max(0, min(len(self.oq) - 1, self.oq_cur + d))
            elif self.tab == "queue":
                col = self._deck.get("cols", {}).get(DECK_COLS[self.deck_cur[0]][0], [])
                self.deck_cur[1] = max(0, min(len(col) - 1, self.deck_cur[1] + d))
            else:
                self._scroll(-d)
        elif k in ("\r", "\n", " "):
            if self.focus == "side" and self.projects:
                self._activate(self.projects[self.side_cur])
            elif self.focus == "agents" and self.rows:
                self.tab, self.focus = "agent:" + self.rows[self.row_cur]["key"], "console"
            elif self.focus == "owner" and self.oq:
                self.open_owner_item(self.oq[self.oq_cur])
            elif self.tab == "queue":
                col = self._deck.get("cols", {}).get(DECK_COLS[self.deck_cur[0]][0], [])
                if col:
                    self.sheet = sheets.TaskSheet(self, col[min(self.deck_cur[1], len(col) - 1)])
            else:
                self.open_composer()
        elif k == "\x1b" and self.app.args.role == "desk":
            self.want = "hide"

    def _side_shown(self) -> bool:
        return self.side_open

    def _mouse(self, ev: Mouse) -> None:
        canvas = self.app.canvas
        if canvas is None:
            return
        hit = canvas.hit_at(ev.x, ev.y)
        hid, data = hit if hit else (None, {})
        if ev.kind in ("wheel_up", "wheel_down"):
            d = 3 if ev.kind == "wheel_up" else -3
            if self.sheet:
                self.sheet.wheel(d, self)
            elif hid in ("proj", "newproj", "side"):
                self.side_top = max(0, self.side_top - (1 if d > 0 else -1))
                self._side_scrolled = True
            else:
                self._scroll(d)
            return
        if ev.kind != "press" or ev.button != 0:
            return
        mono = time.monotonic()
        key = (hid, tuple(sorted((k, str(v)) for k, v in data.items())))
        double = self._last_click[0] == key and mono - self._last_click[1] < 0.45
        self._last_click = (None, 0.0) if double else (key, mono)
        if self.sheet:
            if hid == "sheet_bg":
                self.close_sheet()
            elif hid and hid.startswith("sheet") and self.sheet.click(hid, data, self, double):
                self.close_sheet()
            return
        if hid is None:
            return
        if hid == "proj":
            self.focus, self.side_cur = "side", data["i"]
            self._activate(self.projects[data["i"]])
        elif hid == "newproj":
            self.command("newproject")
        elif hid == "tab":
            self.tab, self.focus = data["id"], "console"
        elif hid == "agent":
            i = data["i"]
            self.focus, self.row_cur = "agents", i
            if double:
                self.jump(self.rows[i])
            else:
                self.tab = "agent:" + self.rows[i]["key"]
        elif hid == "act":
            row = self.rows[data["i"]] if data.get("i") is not None and data["i"] < len(self.rows) else self.row_for_tab()
            {"jump": self.jump, "nudge": self.nudge, "resume": self.resume}[data["name"]](row)
        elif hid == "cmd":
            self.command(data["name"])
        elif hid == "msg":
            self.focus = "console"
            (self.expanded.discard if data["id"] in self.expanded else self.expanded.add)(data["id"])
        elif hid == "compose":
            if not self.composing:
                self.open_composer()
        elif hid == "target":
            self.target = (self.target + 1) % len(self.targets())
        elif hid == "channel":
            self.channel = (self.channel + 1) % len(CHANNELS)
        elif hid == "send":
            self.send_message()
        elif hid == "oq":
            self.focus, self.oq_cur = "owner", data["i"]
            self.open_owner_item(self.oq[data["i"]])
        elif hid == "banner":
            if self.oq:
                self.focus = "owner"
                self.open_owner_item(self.oq[min(data.get("i", 0), len(self.oq) - 1)])
        elif hid == "card":
            self.deck_cur, self.focus = [data["c"], data["i"]], "console"
            col = self._deck.get("cols", {}).get(DECK_COLS[data["c"]][0], [])
            card = col[data["i"]] if data["i"] < len(col) else None
            if card and double and (card["builder"] or card["verifier"]):
                who = (card["builder"] or card["verifier"])["agent"]
                self.jump(next((r for r in self.rows if r["key"] == who), None))
            elif card:
                self.sheet = sheets.TaskSheet(self, card)
        elif hid == "held":
            card = self._deck["held"][data["i"]]
            item = next((o for o in self.oq if o["task"] == card["id"]), None)
            if item:
                self.open_owner_item(item)
            else:
                self.sheet = sheets.TaskSheet(self, card)
        elif hid == "lane":
            self.sheet = sheets.LaneSheet(self, data["lane"], data["lane"] in self._deck.get("paused", {}))
        elif hid == "region":
            self.focus = data["name"]

    # ── drawing ──────────────────────────────────────────────────────
    def layout(self, w: int, h: int) -> dict:
        top, bottom = 2, h - 1
        H = bottom - top
        side = SIDE_W if self.side_open else 0
        x0 = 1 + (side + 1 if side else 0)
        r = {"side": (1, top, side, H) if side else None}
        if side:
            # The projects list takes what it needs; the machine panel below it takes
            # the rest (it stretches: its graphs just get taller).
            sys_min = 13 if H >= 36 else 8 if H >= 26 else 0
            if sys_min:
                need = 4 + 2 * max(1, len(self.projects))      # borders, the New Project row, two rows each
                proj_h = max(6, min(need, H - sys_min))
                r["side"] = (1, top, side, proj_h)
                r["system"] = (1, top + proj_h, side, H - proj_h)
        if self.tab == "queue":
            r["deck"] = (x0, top, w - x0 - 1, H)
            return r
        right_w = max(44, min(62, int(w * 0.27)))
        mid_w = w - x0 - 1 - right_w - 1
        if mid_w < 56:                     # narrow terminal: the right column gives way
            right_w = max(0, w - x0 - 1 - 57)
            if right_w < 36:
                right_w = 0
            mid_w = w - x0 - 1 - (right_w + 1 if right_w else 0)
        agents_h = max(5, min(3 + max(1, len(self.rows)) * (2 if H >= 44 else 1), H // 3, 13))
        r["agents"] = (x0, top, mid_w, agents_h)
        r["console"] = (x0, top + agents_h, mid_w, H - agents_h)
        if right_w:
            rx, y = x0 + mid_w + 1, top
            head_h = 8
            snap = self.board.snap
            # Every panel gets what it can fill; the activity log takes whatever is left over.
            mins = {"pipeline": 6, "owner": 5, "usage": 7 if H >= 40 else 5, "alerts": 4}
            wants = {"owner": 2 + 2 * len(self.oq) if self.oq else 5, "pipeline": DP.pipeline_want(snap),
                     "usage": DP.usage_want(self.usage.snap, self.usage.live, self.notifier.cfg),
                     "alerts": 4 + min(6, (snap.get("alerts") or {}).get("total", 0))}
            hh = DP.spread(H - head_h, ["owner", "usage", "pipeline", "alerts"], mins, wants, "alerts")
            # The usage table is one row or two per source, nothing in between: hand back the odd rows.
            two = 3 + 2 * len(DP.USAGE_ROWS)
            fits = max((n for n in (mins["usage"], 7, two, wants["usage"]) if n <= hh["usage"]), default=hh["usage"])
            hh["alerts"] += hh["usage"] - fits
            hh["usage"] = fits
            for key, ph in (("head", head_h), ("pipeline", hh["pipeline"]), ("owner", hh["owner"]), ("usage", hh["usage"]),
                            ("alerts", hh["alerts"])):
                if ph >= 3:
                    r[key] = (rx, y, right_w, ph)
                y += ph
        return r

    def draw(self, root: View, w: int, h: int, now: float) -> None:
        """One full pass. Rebuilds every hit box."""
        self._sync(now)
        root._c.clear_hits()
        self.pulses = []
        root.fill(0, 0, w, h, T.OBSIDIAN)
        snap = self.board.snap
        self._draw_header(root, w, snap, now)
        r = self.layout(w, h)
        if r.get("side"):
            self._draw_side(root, *r["side"], now)
        if r.get("system"):
            DP.draw_system(root, *r["system"], self.vitals(), now, self.pulses)
        if "deck" in r:
            self._draw_deck(root, *r["deck"], snap, now)
        else:
            self._draw_agents(root, *r["agents"], snap, now)
            self._draw_console(root, *r["console"], snap, now)
            if "head" in r:
                panels.draw_head(root, *r["head"], snap, now)
            if "pipeline" in r:
                DP.draw_pipeline(root, *r["pipeline"], snap, now, self._eta(snap, now))
                root.hit(r["pipeline"][0], r["pipeline"][1], r["pipeline"][2], r["pipeline"][3], "cmd", name="deck")
            if "owner" in r:
                self._draw_owner(root, *r["owner"], now)
            if "usage" in r:
                DP.draw_usage(root, *r["usage"], self.usage.snap, self.usage.live, self.notifier.cfg, now)
                root.hit(r["usage"][0], r["usage"][1], r["usage"][2], r["usage"][3], "cmd", name="usage")
            if "alerts" in r:
                DP.draw_activity(root, *r["alerts"], snap, now)
                root.hit(r["alerts"][0], r["alerts"][1], r["alerts"][2], r["alerts"][3], "tab", id="alerts")
        self._draw_footer(root, w, h - 1, snap, now)
        if self.sheet:
            root.hit(0, 0, w, h, "sheet_bg")
            self.sheet.render(root, w, h, self, now)
        self.dirty = False

    def animate(self, root: View, mono: float) -> None:
        """Every frame: the few cells that breathe."""
        f = T.pulse(mono)
        for x, y, ch, a, b, bg in self.pulses:
            root.put(x, y, ch, T.mix(a, b, f), bg)
        if self.sheet and self.sheet.tick(self):
            self.dirty = True
        if self.toast and time.monotonic() > self.toast[2]:
            self.toast, self.dirty = None, True

    def vitals(self) -> dict:
        """The machine's live readings (network, CPU, memory, disk, GPU), or {} before the first one."""
        return getattr(getattr(self.app, "vitals", None), "snap", None) or {}

    def _eta(self, snap: dict, now: float) -> tuple | None:
        """(seconds to go, average seconds between landings) for the pipeline panel."""
        try:
            from .scenes.mission import figures
            f = figures(snap.get("tasks") or [], now)
            return f.get("eta"), f.get("each")
        except Exception:
            return None

    def _focus_mark(self, c: View, x: int, y: int, name: str) -> None:
        if self.focus == name and not self.sheet:
            c.text(x, y, "╭─", T.WHITE)
            c.put(x + 2, y, "▸", T.WHITE)

    def _draw_header(self, c: View, w: int, snap: dict, now: float) -> None:
        panels.draw_header(c, snap, now)
        p = self.project
        # The health strip sits in the header, left of LIVE: one glance, four answers.
        d = self.board.daemon_info
        bits = [("daemon", "●" if d.get("running") else "○", T.GREEN if d.get("running") else T.ROSE)]
        gate = (snap.get("gate") or "").lower()
        if gate:
            bits.append(("gate", gate, {"enforce": T.EMERALD, "observe": T.AMBER}.get(gate, T.MUTED)))
        if self._free:
            free, total = self._free
            bits.append(("vault", P.human_bytes(free) + " free", T.ROSE if total and free / total < 0.08 else T.INK))
        net_text, net_fg, net_alarm = DP.net_chip(self.vitals())
        bits.insert(0, ("net", net_text, net_fg))
        a = self.git.auth
        bits.append(("gh", "✓" if a["state"] == "ok" else a["text"], T.GREEN if a["state"] == "ok" else T.AMBER))
        bits.append(("alerts", "on" if self.notifier.active else "elsewhere" if self.notifier.is_alive() else "off",
                     T.GREEN if self.notifier.active else T.MUTED))
        text_w = sum(len(k) + len(v) + 4 for k, v, _ in bits)
        where = "  ·  ".join(p_ for p_ in (snap.get("project"), snap.get("machine")) if p_)
        title_end = 42 + (len(where) + 5 if where and 42 + 6 + len(where) < w - 46 else 0)
        x = w - 46 - text_w
        for keep in (("net", "daemon", "alerts"), ("net", "daemon"), ("net",), ()):
            if x > title_end:
                break                      # narrow: the ones that matter most stay, the rest give way
            bits = [b for b in bits if b[0] in keep]
            x = w - 46 - sum(len(k) + len(v) + 4 for k, v, _ in bits)
        if bits and x > title_end:
            for k, v, col in bits:
                x = c.text(x, 0, k, T.FAINT)
                if k == "net" and net_alarm and v[:1] in "●○":
                    self.pulses.append((x + 1, 0, v[0], col, T.OBSIDIAN, T.OBSIDIAN))
                x = c.text(x + 1, 0, v, col, bold=(k == "net" and net_alarm)) + 3
        c.hit(0, 0, w, 1, "cmd", name="help")
        if self.oq:
            crit = sum(1 for o in self.oq if o["level"] == "critical")
            bg = T.mix(T.PLUM, T.OBSIDIAN, 0.35)
            c.fill(0, 1, w, 1, bg)
            for i in range(2):
                self.pulses.append((i, 1, "▌", T.ROSE, T.PLUM, bg))
            x = c.text(3, 1, f"NEEDS OWNER ({len(self.oq)})", T.WHITE, bg, True) + 2
            for i, o in enumerate(self.oq):
                label = fit(o["title"], 46)
                if x + len(label) + 14 > w:
                    c.text(x, 1, f"+{len(self.oq) - i} more", T.MUTED, bg)
                    break
                end = c.text(x, 1, label, T.ROSE if o["level"] == "critical" else T.INK, bg)
                c.hit(x, 1, len(label), 1, "banner", i=i)
                x = end + 3
            c.rtext(w - 3, 1, "[Review]", T.WHITE, bg, True)
            c.hit(w - 11, 1, 9, 1, "banner", i=0)
            if crit:
                self.pulses.append((w - 13, 1, "●", T.ROSE, T.PLUM, bg))

    def _draw_side(self, c: View, x: int, y: int, w: int, h: int, now: float) -> None:
        n_run = sum(self.tracker.running_count(p.name) for p in self.projects)
        v = panels.panel(c, x, y, w, h, "PROJECTS", f"{len(self.projects)}" + (f" · {n_run} up" if n_run else ""), T.MUTED)
        self._focus_mark(c, x, y, "side")
        c.hit(x, y, w, h, "side")
        v.button(0, 0, "[+ New Project]", "newproj", T.WHITE, bold=True)
        v.rtext(v.w - 1, 0, "^N", T.FAINT)
        rows = max(1, (v.h - 2) // 2)
        if not getattr(self, "_side_scrolled", False) or self.focus == "side":
            if self.side_cur < self.side_top:
                self.side_top = self.side_cur
            elif self.side_cur >= self.side_top + rows:
                self.side_top = self.side_cur - rows + 1
        self._side_scrolled = False
        self.side_top = max(0, min(self.side_top, max(0, len(self.projects) - rows)))
        pid = self.project.board_id if self.project else None
        for n, i in enumerate(range(self.side_top, min(len(self.projects), self.side_top + rows))):
            p = self.projects[i]
            ry = 2 + n * 2
            active, cursor = p.path == self.active, i == self.side_cur and self.focus == "side"
            bg = T.SEL_BG if cursor else T.ACTIVE_BG if active else None
            if bg is not None:
                v.fill(0, ry, v.w, 2, bg)
            v.hit(0, ry, v.w, 2, "proj", i=i)
            if active:
                v.put(0, ry, "▌", T.WHITE, bg)
                v.put(0, ry + 1, "▌", T.WHITE, bg)
            nx = 2
            if p.pinned:
                nx = v.text(nx, ry, "★", T.AMBER, bg) + 1
            fg = T.FAINT if p.locked else T.WHITE if active else T.INK
            v.text(nx, ry, fit(p.name, v.w - nx - 3), fg, bg, bold=active)
            waiting = len(self.oq) if (active and self.oq) else (self._pending_other.get(p.board_id or "", 0)
                                                               if p.board_id and p.board_id != pid else 0)
            if waiting:
                self.pulses.append((v.x0 + v.w - 2, v.y0 + ry, "●", T.ROSE, T.PLUM, bg if bg is not None else v.rowbg[ry]))
                v.put(v.w - 2, ry, "●", T.ROSE, bg)
            if p.locked:
                v.text(2, ry + 1, "LOCKED", T.FAINT, bg)
                v.text(10, ry + 1, "terminal · files only", T.FAINT, bg)
                continue
            if p.os_host:
                bx = v.text(2, ry + 1, "OS / HOST", T.AMBER, bg, True)
            elif p.sandbox == "host":
                bx = v.text(2, ry + 1, "HOST", T.AMBER, bg, True)
            else:
                bx = v.text(2, ry + 1, "JAIL", T.EMERALD, bg, True)
            bx = v.text(bx + 1, ry + 1, p.tier, T.WHITE if p.tier == "GOV" else T.MUTED, bg)
            up = self.tracker.running_count(p.name)
            if up:
                bx = v.text(bx + 1, ry + 1, "●" * min(up, 4) + (f"+{up - 4}" if up > 4 else ""), T.GREEN, bg)
            st = self.git.status.get(p.path)
            badge = gitstat.badge(st)
            if badge:
                kind = (st or {}).get("kind")
                col = T.GREEN if badge == "✓" else T.AMBER if kind in ("behind", "diverged", "error") else \
                    T.MUTED if kind == "local" or not st else T.INK
                v.rtext(v.w - 2, ry + 1, badge, col, bg)
        if len(self.projects) > rows:
            v.rtext(v.w - 1, v.h - 1, f"{self.side_top + 1}–{min(len(self.projects), self.side_top + rows)} of {len(self.projects)}", T.FAINT)

    def _draw_agents(self, c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
        up = sum(1 for r in self.rows if (r["session"] or {}).get("running") or (r["ticket"] or {}).get("status") == "ACTIVE")
        v = panels.panel(c, x, y, w, h, "AGENTS & LANES", f"{up} working" if up else "", T.MUTED)
        self._focus_mark(c, x, y, "agents")
        c.hit(x, y, w, h, "region", name="agents")
        label = "[+ Launch Agent]"
        c.text(x + w - len(label) - 3, y, " " + label + " ", T.WHITE, bold=True)
        c.hit(x + w - len(label) - 3, y, len(label) + 2, 1, "cmd", name="launch")
        p = self.project
        if not self.rows:
            if p and p.locked:
                msg = "Locked folder. No agent can be launched here: Terminal and Files only (L)."
            elif snap.get("note"):
                msg = snap["note"] + "  Press L to launch an agent."
            else:
                msg = "No agents at work." if snap.get("fetched") else "connecting to the board…"
                msg += "  Press L (or click + Launch Agent) to start one." if snap.get("fetched") else ""
            v.text(0, 0, fit(msg, v.w), T.MUTED)
            return
        per = 2 if v.h >= len(self.rows) * 2 else 1
        for i, r in enumerate(self.rows[: max(1, v.h // per)]):
            ry = i * per
            cursor = i == self.row_cur and self.focus == "agents"
            open_ = self.tab == "agent:" + r["key"]
            bg = T.SEL_BG if cursor else T.ACTIVE_BG if open_ else None
            if bg is not None:
                v.fill(0, ry, v.w, per, bg)
            v.hit(0, ry, v.w, per, "agent", i=i)
            t, s, hl = r["ticket"], r["session"], r["health"]
            running = bool(s and s.get("running"))
            state = (hl or {}).get("state")
            dot_fg = HEALTH_FG.get(state, T.GREEN if running else T.WHITE if t and t["status"] == "ACTIVE" else T.FAINT)
            v.put(0, ry, "●" if running or (t and t["status"] == "ACTIVE") else "○", dot_fg, bg)
            nx = v.text(2, ry, fit(r["name"], 22), T.WHITE, bg, True)
            if s:
                nx = v.text(nx + 1, ry, "JAIL" if s.get("sandbox") == "jail" else "HOST",
                            T.EMERALD if s.get("sandbox") == "jail" else T.AMBER, bg)
            if hl and hl.get("badge"):
                nx = v.text(nx + 1, ry, hl["badge"], HEALTH_FG.get(state, T.AMBER), bg, True)
                if state in ("dead", "loop"):
                    self.pulses.append((v.x0, v.y0 + ry, "●", dot_fg, T.OBSIDIAN, bg if bg is not None else v.rowbg[ry]))
            elif hl and hl.get("working"):
                nx = v.text(nx + 1, ry, f"▸ {fit(hl['working'], 14)}", T.GREEN, bg)
            # the row's buttons, right-aligned
            bx = v.w - 1
            away = bool(s and running and self.tracker.detached(p.name, s["role"]))
            for name, lab in (("jump", "[Attach]" if away else "[Jump]"), ("nudge", "[Nudge]"), ("resume", "[Resume]")):
                if name == "resume" and not (s and not running):
                    continue
                if name == "nudge" and not t:
                    continue
                bx -= len(lab)
                v.button(bx, ry, lab, "act", T.RED if name == "resume" and state == "dead" else
                         T.WHITE if lab == "[Attach]" else T.MUTED, bg, name=name, i=i)
                bx -= 1
            ctx = r.get("ctx")
            if ctx and ctx.get("context_pct") is not None:
                pct = float(ctx["context_pct"])
                lab = f"ctx {pct:.0f}%"
                bx -= len(lab) + 8
                if bx > nx + 4:
                    panels.bar(v, bx, ry, 6, pct / 100, T.ROSE if pct >= 85 else T.AMBER if pct >= 65 else T.INK)
                    v.text(bx + 7, ry, lab, T.ROSE if pct >= 85 else T.MUTED, bg)
                    bx -= 1
            start = max(nx + 2, 26) if max(nx + 2, 26) + 18 < bx else nx + 2
            if t:
                mid = f"{t['id']} → {t['task']}"
                if start + len(mid) >= bx:
                    mid = t["task"]
                if start + len(mid) < bx:
                    mx = v.text(start, ry, mid, T.INK, bg, True)
                    if t["title"] and mx + 6 < bx:
                        v.text(mx + 2, ry, fit(t["title"], bx - mx - 3), T.MUTED, bg)
            elif s and start + 8 < bx:
                v.text(start, ry, fit("running" if running else f"ended {ago(now - (s.get('ended') or now))} ago"
                                      + ("" if s.get("rc") in (0, None) else f" (exit {s['rc']})"), bx - start - 1),
                       T.MUTED if running else T.FAINT, bg)
            if per == 2:
                bits = []
                if t:
                    bits.append(f"{t['role']} · {t['model'] or t['tier']}")
                    if t["status"] == "ISSUED":
                        bits.append("issued, waiting to be taken")
                    elif t["heartbeat"]:
                        bits.append(f"heartbeat {ago(now - t['heartbeat'])} ago")
                if hl and hl.get("detail") and state in ("dead", "idle", "loop", "working"):
                    bits.append(hl["detail"])
                elif ctx and ctx.get("model"):
                    bits.append(f"{ctx['model']}")
                v.text(2, ry + 1, fit("  ·  ".join(bits), v.w - 3), HEALTH_FG.get(state, T.FAINT) if state in ("dead", "loop") else T.FAINT, bg)

    def _filter(self, snap: dict) -> list[dict]:
        feed = snap.get("feed") or []
        if self.tab == "head":
            return [m for m in feed if m["role"] == "head" or "head" in m["mentions"] or m["channel"] in ("owner", "handoff")]
        if self.tab == "alerts":
            return [m for m in feed if m["channel"] == "alert" or notify.addressed_to_owner(m)]
        if self.tab.startswith("agent:"):
            r = self.row_for_tab()
            if not r:
                return []
            who = r["key"].lower()
            short = r["short"].lower()
            task = (r["ticket"] or {}).get("task")
            return [m for m in feed if m["author"].lower() == who or who in m["mentions"] or short in m["mentions"]
                    or (task and m["task"] == task)]
        return feed

    def _draw_console(self, c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
        msgs = self._filter(snap)
        newest = msgs[0]["ts"] if msgs and msgs[0]["ts"] else None
        v = panels.panel(c, x, y, w, h, "MESSAGE BOARD", f"latest {ago(now - newest)} ago" if newest else "", T.MUTED)
        self._focus_mark(c, x, y, "console")
        c.hit(x, y, w, h, "region", name="console")
        tx = self._draw_tabs(v, 0)
        top = 2
        r = self.row_for_tab() if self.tab.startswith("agent:") else None
        if r:
            top = self._draw_agent_card(v, top, r, now)
        compose_h = 2
        area_h = v.h - top - compose_h
        if area_h > 0:
            self._draw_messages(v, top, area_h, msgs, snap, now)
        self._draw_composer(v, v.h - 1)

    def _draw_tabs(self, v: View, y: int) -> int:
        x = 0
        for n, (tid, label) in enumerate(self.tabs()):
            on = tid == self.tab
            text = f" {label} "
            if x + len(text) + 2 > v.w:
                v.text(x, y, "…", T.FAINT)
                break
            extra = ""
            if tid == "queue":
                held = len(self._deck.get("held") or [])
                extra = f"{held}!" if held else ""
            fg = T.WHITE if on else T.GREEN if tid.startswith("agent:") else T.MUTED
            v.text(x, y, "[" + text.strip() + (" " + extra if extra else "") + "]", fg, T.ACTIVE_BG if on else None, bold=on)
            width = len(text.strip()) + 2 + (len(extra) + 1 if extra else 0)
            v.hit(x, y, width, 1, "tab", id=tid)
            x += width + 1
        return x

    def _draw_agent_card(self, v: View, y: int, r: dict, now: float) -> int:
        t, s, hl = r["ticket"], r["session"], r["health"]
        v.fill(0, y, v.w, 4, T.mix(T.GLASS, T.OBSIDIAN, 0.35))
        bg = T.mix(T.GLASS, T.OBSIDIAN, 0.35)
        nx = v.text(1, y, r["name"], T.WHITE, bg, True)
        state = (hl or {}).get("state")
        if hl and hl.get("badge"):
            nx = v.text(nx + 2, y, hl["badge"], HEALTH_FG.get(state, T.AMBER), bg, True)
        bx = v.w - 1
        away = bool(s and s.get("running") and self.project and self.tracker.detached(self.project.name, s["role"]))
        for name, lab in (("jump", "[J Attach]" if away else "[J Jump]"), ("nudge", "[N Nudge]"), ("resume", "[R Resume / Respawn]")):
            if name == "resume" and not (s and not s.get("running")):
                continue
            bx -= len(lab)
            v.button(bx, y, lab, "act", T.WHITE, bg, name=name, i=None)
            bx -= 1
        if t:
            v.text(1, y + 1, fit(f"ticket {t['id']} → {t['task']}  {t['title']}", v.w - 2), T.INK, bg)
            beat = f"heartbeat {ago(now - t['heartbeat'])} ago" if t["heartbeat"] else "no heartbeat yet"
            v.text(1, y + 2, fit(f"{t['status']} · {t['role']} · {t['model'] or t['tier']} · {beat}"
                                 + (f" · expires in {ago(t['expires'] - now)}" if t["expires"] else ""), v.w - 2), T.MUTED, bg)
            v.text(1, y + 3, fit("worktree " + (P.tilde(t["worktree"]) if t["worktree"] else "—")
                                 + (f"  ·  branch {t['branch']}" if t["branch"] else ""), v.w - 2), T.FAINT, bg)
        else:
            v.text(1, y + 1, "No board ticket. Launched from this board.", T.MUTED, bg)
            if s:
                v.text(1, y + 2, fit(f"{'running' if s.get('running') else 'ended'} · {s.get('sandbox', '').upper()} · {P.tilde(s.get('dir') or '')}", v.w - 2), T.MUTED, bg)
        if hl and hl.get("detail") and state in ("dead", "idle", "loop", "working"):
            v.text(1, y + 3 if not t else y + 3, fit(hl["detail"], v.w - 2), HEALTH_FG.get(state, T.MUTED), bg)
        return y + 5

    def _draw_messages(self, v: View, top: int, h: int, msgs: list, snap: dict, now: float) -> None:
        if not msgs:
            empty = snap.get("note") or ("Nothing here yet." if snap.get("fetched") else "…")
            v.text(1, top, fit(empty, v.w - 2), T.MUTED)
            return
        width = v.w - 4
        lines: list[tuple] = []          # oldest first: (kind, msg, text)
        for m in reversed(msgs[:120]):
            lines.append(("head", m, ""))
            full = m["id"] in self.expanded
            body = wrap(m["full"] if full else m["body"], width, 60 if full else 2)
            for b in body:
                lines.append(("body", m, b))
            if not full and len(m["full"]) > sum(len(b) for b in body) + 4:
                lines[-1] = ("more", m, lines[-1][2])
        off = max(0, min(self.scroll.get(self.tab, 0), max(0, len(lines) - h)))
        self.scroll[self.tab] = off
        end = len(lines) - off
        shown = lines[max(0, end - h):end]
        y = top + (h - len(shown))
        for kind, m, text in shown:
            v.hit(0, y, v.w, 1, "msg", id=m["id"])
            if kind == "head":
                x = v.text(1, y, clock(m["ts"]), T.MUTED)
                x = v.text(x + 2, y, fit(m["author"], 24), ROLE_FG.get(m["role"], T.INK), bold=True)
                if m["task"]:
                    x = v.text(x + 2, y, m["task"], T.WHITE)
                if m["channel"] and m["channel"] != "board":
                    x = v.text(x + 2, y, m["channel"], T.ROSE if m["channel"] == "alert" else T.FAINT)
                if notify.addressed_to_owner(m):
                    v.text(x + 2, y, "→ you", T.ROSE)
            else:
                v.text(3, y, text, T.INK if m["role"] in ("owner", "head") else T.MUTED)
                if kind == "more":
                    v.rtext(v.w - 1, y, "▾", T.FAINT)
            y += 1
        if off:
            v.rtext(v.w - 1, top, f"↓ {off} newer (End)", T.AMBER)

    def _draw_composer(self, v: View, y: int) -> None:
        p = self.project
        v.fill(0, y - 1, v.w, 1, v.rowbg[y - 1] if v.rowbg else T.GLASS, "─", T.EDGE_LO)
        v.hit(0, y, v.w, 1, "compose")
        if not self.composing:
            hint = "[Type message…]" if p and p.board_id else "[not a board project: no message board]"
            v.text(1, y, hint, T.WHITE if p and p.board_id else T.FAINT, bold=bool(p and p.board_id))
            for tip in ("M message · click a message to expand · PgUp/PgDn scroll", "M message · PgUp/PgDn scroll", "M"):
                if len(hint) + len(tip) + 6 <= v.w:
                    v.rtext(v.w - 1, y, tip, T.FAINT)
                    break
            return
        targets = self.targets()
        tgt = targets[self.target % len(targets)]
        x = v.text(1, y, "To", T.FAINT)
        v.button(x + 1, y, tgt + " ▾", "target", T.EMERALD, bold=True)
        x += len(tgt) + 4
        x = v.text(x + 1, y, "on", T.FAINT)
        ch = CHANNELS[self.channel]
        v.button(x + 1, y, ch + " ▾", "channel", T.ROSE if ch == "alert" else T.WHITE)
        x += len(ch) + 4
        send = "[Enter Send]"
        room = v.w - x - len(send) - 5
        shown = self.draft[-room:] if len(self.draft) > room else self.draft
        ex = v.text(x + 1, y, "› " + shown, T.WHITE)
        self.pulses.append((v.x0 + ex, v.y0 + y, "▏", T.WHITE, T.FAINT, v.rowbg[y] if v.rowbg else T.GLASS))
        v.button(v.w - len(send) - 1, y, send, "send", T.WHITE, bold=True)

    def _draw_owner(self, c: View, x: int, y: int, w: int, h: int, now: float) -> None:
        crit = any(o["level"] == "critical" for o in self.oq)
        v = panels.panel(c, x, y, w, h, "NEEDS OWNER", f"{len(self.oq)} waiting" if self.oq else "nothing waiting",
                         T.ROSE if crit else T.MUTED)
        self._focus_mark(c, x, y, "owner")
        c.hit(x, y, w, h, "region", name="owner")
        if not self.oq:
            v.text(0, 0, "Nothing is waiting on you.", T.MUTED)
            v.button(0, v.h - 1, "[T Mint unlock token]", "cmd", T.FAINT, name="token")
            return
        per = 2 if v.h >= 2 * len(self.oq) else 1
        verb = {"unhold": "[Release]", "root": "[Inspect]", "token": "[Mint token]", "message": "[Reply]", "agent": "[Open]"}
        for i, o in enumerate(self.oq[: max(1, v.h // per)]):
            ry = i * per
            cursor = i == self.oq_cur and self.focus == "owner"
            bg = T.SEL_BG if cursor else None
            if bg is not None:
                v.fill(0, ry, v.w, per, bg)
            v.hit(0, ry, v.w, per, "oq", i=i)
            hot = o["level"] == "critical"
            v.put(0, ry, "▲" if hot else "·", T.ROSE if hot else T.MUTED, bg)
            if hot:
                self.pulses.append((v.x0, v.y0 + ry, "▲", T.ROSE, T.PLUM, bg if bg is not None else v.rowbg[ry]))
            lab = verb.get(o["kind"], "[Open]")
            v.text(2, ry, fit(o["title"], v.w - len(lab) - 4), T.WHITE if hot else T.INK, bg, hot)
            v.rtext(v.w - 1, ry, lab, T.WHITE, bg, True)
            if per == 2:
                v.text(2, ry + 1, fit(o["body"], v.w - 3), T.FAINT, bg)

    def _draw_deck(self, c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
        d = self._deck or {"cols": {k: [] for k, _ in DECK_COLS}, "held": [], "lanes": [], "paused": {}, "engine": False}
        total = sum(len(v_) for v_ in d["cols"].values())
        v = panels.panel(c, x, y, w, h, "STAGE QUEUE", f"{total} tasks" + ("" if d["engine"] else " · engine not on this board yet"), T.MUTED)
        self._focus_mark(c, x, y, "console")
        self._draw_tabs(v, 0)
        yy = 2
        # NEEDS OWNER strip
        if d["held"] or self.oq:
            bg = T.mix(T.PLUM, T.OBSIDIAN, 0.35)
            v.fill(0, yy, v.w, 1, bg)
            self.pulses.append((v.x0, v.y0 + yy, "▌", T.ROSE, T.PLUM, bg))
            xx = v.text(2, yy, "NEEDS OWNER", T.WHITE, bg, True) + 2
            for i, card in enumerate(d["held"]):
                lab = f"{card['id']} held"
                if xx + len(lab) + 4 > v.w:
                    break
                v.button(xx, yy, lab, "held", T.ROSE, bg, True, i=i)
                xx += len(lab) + 3
            for i, o in enumerate(self.oq):
                if o["kind"] == "unhold":
                    continue
                lab = fit(o["title"], 36)
                if xx + len(lab) + 4 > v.w:
                    break
                v.button(xx, yy, lab, "banner", T.INK, bg, i=i)
                xx += len(lab) + 3
            yy += 2
        # lanes: click one to pause or resume it
        xx = v.text(0, yy, "LANES", T.FAINT) + 2
        for lane in d["lanes"] or ["—"]:
            paused = lane in d["paused"]
            lab = f"{lane} {'❙❙ paused' if paused else '▶'}"
            if xx + len(lab) + 3 > v.w:
                break
            v.button(xx, yy, lab, "lane", T.AMBER if paused else T.GREEN, None, paused, lane=lane)
            xx += len(lab) + 3
        for tip in ("←→ column · ↑↓ card · Enter details · double-click jumps to the agent", "←→ ↑↓ move · Enter details", ""):
            if xx + len(tip) + 2 <= v.w:
                v.rtext(v.w - 1, yy, tip, T.FAINT)
                break
        yy += 2
        colw = max(12, min((v.w - 4) // 5, (v.w + 1) // 5 - 1))     # five columns always fit, however narrow
        short = dict(zip((k for k, _ in DECK_COLS), ("QUEUE", "BUILD", "VERIFY", "HEAD", "LANDED")))
        col_fg = (0x8A1856, T.BRIGHT, 0xE08AB5, T.ROSE, T.WHITE)
        lanes = d["lanes"]
        events = (snap.get("raw") or {}).get("events") or []
        room = v.h - (yy + 2)                          # rows below the column headings
        band = min(len(lanes), 6) + 2 if lanes and room >= 16 else 0           # the lane-load table

        def need(ch: int) -> int:
            """Rows the fullest column needs with cards `ch` tall."""
            out = 0
            for k, _ in DECK_COLS:
                cards_ = d["cols"][k]
                heads = len({k_["lane"] for k_ in cards_}) if k == "staged" else 0
                out = max(out, len(cards_) * (ch + 1) + heads)
            return out

        # Under the columns: the lane table, then what just moved through the pipeline
        # (two columns of it on a wide screen). Cards grow to use the height that is left.
        ncol = 2 if v.w >= 150 else 1
        spare = room - band - need(2)
        flow_rows = max(0, min(-(-len(events) // ncol), 12, spare - 2))
        flow = flow_rows + 1 if flow_rows >= 3 else 0
        card_h = next((ch for ch in (5, 4, 3, 2) if need(ch) <= room - band - flow), 2)
        bottom = v.h - band - flow
        for ci, (key, title) in enumerate(DECK_COLS):
            cx = ci * (colw + 1)
            cards = d["cols"][key]
            focus_col = ci == self.deck_cur[0] and self.focus == "console"
            v.text(cx, yy, title if len(title) <= colw - 3 else short[key], T.WHITE if focus_col else T.MUTED, bold=True)
            v.rtext(cx + colw - 1, yy, str(len(cards)), col_fg[ci], bold=True)
            for i in range(colw):
                v.put(cx + i, yy + 1, "━" if focus_col else "─", col_fg[ci])
            if ci:                                     # a hairline between columns
                for ry_ in range(yy + 2, bottom):
                    v.put(cx - 1, ry_, "│", T.mix(T.PLUM, T.OBSIDIAN, 0.72))
            ry, last_lane = yy + 2, None
            for i, card in enumerate(cards):
                if key == "staged" and card["lane"] != last_lane:
                    last_lane = card["lane"]
                    if ry >= bottom - 1:
                        break
                    ready = sum(1 for k in cards if k["lane"] == last_lane and k.get("ready"))
                    n = sum(1 for k in cards if k["lane"] == last_lane)
                    v.text(cx, ry, fit(f"{last_lane} · {n}" + (f" ({ready} ready)" if ready else "")
                                       + (" · PAUSED" if last_lane in d["paused"] else ""), colw), T.AMBER if last_lane in d["paused"] else T.MUTED)
                    ry += 1
                if ry + card_h > bottom:
                    v.text(cx, bottom - 1, f"+ {len(cards) - i} more", T.FAINT)
                    break
                sel = focus_col and i == self.deck_cur[1]
                bg = T.SEL_BG if sel else T.mix(T.GLASS, T.OBSIDIAN, 0.3)
                v.fill(cx, ry, colw, card_h, bg)
                v.hit(cx, ry, colw, card_h, "card", c=ci, i=i)
                for k_ in range(card_h):
                    v.put(cx, ry + k_, "▎", col_fg[ci], bg)
                ix = v.text(cx + 1, ry, card["id"], T.WHITE, bg, True)
                if card["priority"] == 1:
                    ix = v.text(ix + 1, ry, "P1", T.ROSE, bg, True)
                sub_fg = T.GREEN if card.get("ready") else T.AMBER if card.get("waiting") else T.FAINT
                if card_h == 2:
                    v.text(ix + 1, ry, fit(card["title"], colw - (ix - cx) - 2), T.INK, bg)
                else:
                    if ix + 2 + len(card["lane"]) < cx + colw:
                        v.rtext(cx + colw - 2, ry, card["lane"], T.MUTED, bg)
                    lines = wrap(card["title"], colw - 3, card_h - 2 - (1 if card_h >= 5 else 0))
                    for li, part in enumerate(lines):
                        v.text(cx + 1, ry + 1 + li, part, T.INK, bg)
                    if card_h >= 5 or len(lines) < card_h - 2:  # a line for the particulars
                        t_ = card.get("task") or {}
                        bits = [f"P{card['priority']}", f"{t_.get('tier') or 'any'} tier"]
                        if t_.get("strikes"):
                            bits.append(f"strike {t_['strikes']}")
                        if card.get("deps"):
                            bits.append("after " + ", ".join(card["deps"][:2]) + ("…" if len(card["deps"]) > 2 else ""))
                        v.text(cx + 1, ry + card_h - 2, fit(" · ".join(bits), colw - 2), T.FAINT, bg)
                v.text(cx + 1, ry + card_h - 1, fit(card["sub"], colw - 2), sub_fg, bg)
                ry += card_h + 1
            if not cards:
                v.text(cx + 1, ry, "nothing here", T.FAINT)
        if band:
            by = bottom
            v.text(0, by, "LANE LOAD", T.FAINT)
            for i in range(10, v.w):
                v.put(i, by, "─", T.mix(T.PLUM, T.OBSIDIAN, 0.55))
            q_lanes = {str(l.get("lane")): l for l in (snap.get("queue") or {}).get("lanes") or [] if isinstance(l, dict)}
            staged, building = d["cols"]["staged"], d["cols"]["building"]
            peak = max((sum(1 for k in staged + building if k["lane"] == ln) for ln in lanes), default=1) or 1
            for i, lane in enumerate(lanes[: band - 2]):
                ry = by + 1 + i
                paused = lane in d["paused"]
                n_staged = sum(1 for k in staged if k["lane"] == lane)
                n_ready = sum(1 for k in staged if k["lane"] == lane and k.get("ready"))
                n_build = sum(1 for k in building if k["lane"] == lane)
                v.button(0, ry, fit(lane, 10), "lane", T.AMBER if paused else T.WHITE, None, True, lane=lane)
                v.text(12, ry, "❙❙ paused" if paused else "▶ open", T.AMBER if paused else T.GREEN)
                tx = v.text(24, ry, f"{n_staged} waiting", T.INK if n_staged else T.FAINT)
                tx = v.text(tx + 3, ry, f"{n_ready} ready", T.GREEN if n_ready else T.FAINT)
                tx = v.text(tx + 3, ry, f"{n_build} building", T.BRIGHT if n_build else T.FAINT)
                why = (d["paused"].get(lane) or {}).get("pause_reason") or (q_lanes.get(lane) or {}).get("pause_reason") or ""
                bw = min(40, v.w - tx - 6)
                if paused and why:
                    v.text(tx + 3, ry, fit(str(why), v.w - tx - 4), T.AMBER)
                elif bw >= 8:
                    panels.bar(v, v.w - bw, ry, bw, (n_staged + n_build) / peak, T.BRIGHT if not paused else T.AMBER)
        if flow:
            fy = bottom + band
            v.text(0, fy, "JUST MOVED", T.FAINT)
            for i in range(11, v.w):
                v.put(i, fy, "─", T.mix(T.PLUM, T.OBSIDIAN, 0.55))
            rows_ = flow - 1                             # wide screens: two columns of events, newest top-left
            cw_ = v.w // ncol
            for i, e in enumerate(sorted(events, key=lambda e: -(e.get("id") or 0))[: rows_ * ncol]):
                ox, ry_ = (i // rows_) * cw_, fy + 1 + i % rows_
                words, fg = DP._event_line(e)
                ts = DP.parse_ts(e.get("created_at"))
                v.text(ox, ry_, fit(clock(ts) if ts else "", 9), T.FAINT)
                v.text(ox + 10, ry_, fit(words, 28), fg)
                v.text(ox + 39, ry_, fit(DP.event_ref(e), 10), T.WHITE)
                who = str(e.get("actor_id") or "")
                if who and cw_ > 66:
                    v.text(ox + 50, ry_, fit("by " + who, cw_ - 52), T.MUTED)

    def _draw_footer(self, c: View, w: int, y: int, snap: dict, now: float) -> None:
        c.fill(0, y, w, 1, T.OBSIDIAN)
        if self.toast:
            c.text(2, y, fit(self.toast[0], w - 4), T.ROSE if self.toast[1] else T.EMERALD, bold=True)
            return
        x = 2
        cmds = {"P": "sidebar", "L": "launch", "M": "message", "J": "jump", "D": "deck", "U": "usage", "G": "github",
                "^K": "palette", "V": "view", "?": "help", "Q": "quit"}
        for part in KEYS_HELP.split("  "):
            key, _, label = part.partition(" ")
            if x + len(part) + 2 > w - 30:
                break
            c.text(x, y, key, T.MUTED)
            c.text(x + len(key) + 1, y, label, T.FAINT)
            if key in cmds:
                c.hit(x, y, len(part), 1, "cmd", name=cmds[key])
            x += len(part) + 3
        if snap.get("error") and snap.get("registered", True):
            c.rtext(w - 3, y, fit(snap["error"], max(10, w - x - 6)), T.ROSE)
        elif snap.get("fetched"):
            c.rtext(w - 3, y, f"synced {ago(now - snap['fetched'])} ago", T.FAINT)


def _copy(p: P.Project) -> P.Project:
    q = P.Project(p.name, p.path)
    for k in P.Project.__slots__:
        setattr(q, k, getattr(p, k))
    return q
