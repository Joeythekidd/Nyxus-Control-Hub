"""The board itself: layout, the frame loop, keys, and scene switching."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

from . import __version__, autoproject, panels, theme as T
from .audio import runtime_dir
from .board import Board
from .canvas import Canvas
from .cockpit import Cockpit
from .library import Library
from .scenes import Context, SceneManager
from .term import Terminal
from .textutil import fit
from .vitals import Vitals

MIN_W, MIN_H = 110, 34
HERE = os.path.dirname(os.path.abspath(__file__))
USER_SCENES = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "nyxus-board-32", "scenes")


def layout(w: int, h: int) -> dict:
    """Rectangles (x, y, w, h) for every panel on a w×h grid.

    Two columns under a header: the hero, worker lanes and feed on the
    left; head, pipeline, tokens, vitals and alerts stacked on the right.
    Fixed-size panels keep their size; the hero and the alerts list take
    up whatever a taller screen has to spare.
    """
    top, bottom = 2, h - 1
    H = bottom - top
    right_w = max(52, min(70, int(w * 0.385)))
    left_w = w - 2 - 1 - right_w
    lx, rx = 1, 1 + left_w + 1

    lanes_h = 8
    feed_h = max(6, min(14, round(H * 0.23)))
    hero_h = H - lanes_h - feed_h

    head_h, pipe_h, tok_h, vit_h = 8, 6, 6, 8
    alert_h = H - head_h - pipe_h - tok_h - vit_h
    y = top
    r = {}
    r["hero"] = (lx, y, left_w, hero_h)
    r["lanes"] = (lx, y + hero_h, left_w, lanes_h)
    r["feed"] = (lx, y + hero_h + lanes_h, left_w, feed_h)
    for key, ph in (("head", head_h), ("pipeline", pipe_h), ("tokens", tok_h), ("vitals", vit_h), ("alerts", alert_h)):
        r[key] = (rx, y, right_w, ph)
        y += ph
    return r


class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.fps = max(5, min(60, args.fps))
        self.board = Board(args.project, note=getattr(args, "project_note", ""))
        self.vitals = Vitals()
        self.scenes = SceneManager([os.path.join(HERE, "scenes"), USER_SCENES])
        self.ctx = Context()
        self.idx = 0
        self.scene = None
        self.scene_err: str | None = None
        self.scene_t0 = 0.0
        self.cycle = float(args.cycle or 0)
        self.cycle_at = 0.0
        self.note = ""
        self.repaint = False
        self.frames = 0
        self.started = time.time()
        self.stats = {"fps": 0.0, "frame_ms": 0.0, "frame_ms_max": 0.0}
        self.control_path = os.path.join(runtime_dir(), "control")
        self.status_path = os.path.join(runtime_dir(), f"status-{os.getpid()}.json")
        self._control_mtime = self._mtime(self.control_path)
        self.lib: Library | None = None   # built the first time it is opened
        self.lib_open = False
        self._wipe = False
        self.view = args.view if args.view in ("mission", "ambient") else "mission"
        self.canvas: Canvas | None = None
        self.cockpit = Cockpit(self)
        self._crash_after = int(os.environ.get("NYXUS_BOARD32_CRASH_AFTER") or 0)   # tests: prove the terminal is restored
        if args.scene:
            i = self.scenes.index_of(args.scene)
            if i is not None:
                self.idx = i

    # ── scenes ───────────────────────────────────────────────────────
    @staticmethod
    def _mtime(path: str) -> int:
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return 0

    def _drop_scene(self) -> None:
        if self.scene is not None:
            try:
                self.scene.teardown()
            except Exception:
                pass
        self.scene = None

    def show(self, idx: int, mono: float) -> None:
        """Switch the hero to scene number idx (wraps around)."""
        self._drop_scene()
        self.scene_err = None
        if not self.scenes.order:
            self.scene_err = "no scenes found"
            return
        self.idx = idx % len(self.scenes.order)
        self.scene_t0 = mono
        self.cycle_at = mono + self.cycle if self.cycle else 0.0
        self._hero_size = None  # setup() runs on the next frame, once the size is known

    def open_library(self) -> None:
        if self.lib is None:
            self.lib = Library(desk=self.args.role == "desk")
        self.lib.open()
        self.lib_open = True

    def close_library(self) -> None:
        self.lib_open = False
        self.repaint = True   # the panels come back on the very next frame
        self._wipe = True     # and the gaps between them go back to bare wall

    def _command(self, word: str, mono: float) -> None:
        word = word.strip().lower()
        if word == "library":
            # Only the parked copy has a keyboard to drive it with.
            if self.args.role == "desk":
                self.open_library()
        elif word == "board":
            # Asked for the board itself: put the library away.
            if self.args.role == "desk" and self.lib_open:
                self.close_library()
        elif word in ("mission", "ambient"):
            self.set_view(word)
        elif word in ("next", "cycle"):
            self.show(self.idx + 1, mono)
        elif word in ("prev", "previous"):
            self.show(self.idx - 1, mono)
        elif word.isdigit() and 1 <= int(word) <= len(self.scenes.order):
            self.show(int(word) - 1, mono)
        else:
            i = self.scenes.index_of(word)
            if i is not None:
                self.show(i, mono)

    def set_view(self, view: str) -> None:
        self.view = view
        self.repaint = self._wipe = True
        self.cockpit.dirty = True

    def hide_desk(self) -> None:
        """The parked copy lives on its own workspace: put it away again."""
        launcher = os.path.join(os.path.dirname(HERE), "bin", "nyxus-board-32")
        try:
            subprocess.Popen([launcher, "--show"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def _poll_files(self, mono: float) -> None:
        """Once a second: pick up edited scene files."""
        current = self.scenes.order[self.idx] if self.scenes.order and self.idx < len(self.scenes.order) else None
        changed = self.scenes.poll()
        if changed:
            if current is not None and current in self.scenes.order:
                idx = self.scenes.order.index(current)
                if current.path in changed or idx != self.idx:
                    self.show(idx, mono)
            else:
                self.show(min(self.idx, max(0, len(self.scenes.order) - 1)), mono)
        # A scene file that will not load is named in the footer for as
        # long as it stays broken, and not a moment longer.
        errs = self.scenes.errors()
        note = errs[0] if errs else ""
        if note != self.note:
            self.note = note
            self.repaint = True

    def _poll_control(self, mono: float) -> None:
        """Every frame (one stat): a command left by the launcher."""
        m = self._mtime(self.control_path)
        if m != self._control_mtime:
            self._control_mtime = m
            try:
                with open(self.control_path) as f:
                    self._command(f.read(64), mono)
            except OSError:
                pass

    def _write_status(self, size: tuple[int, int]) -> None:
        snap = self.board.snap
        entry = self.scenes.order[self.idx] if self.scenes.order and self.idx < len(self.scenes.order) else None
        data = {
            "pid": os.getpid(), "version": __version__, "started": self.started, "updated": time.time(),
            "cols": size[0], "rows": size[1], "frames": self.frames,
            "scene": entry.name if entry else None, "scene_error": self.scene_err,
            "scene_load_errors": self.scenes.errors(), "library": self.lib_open,
            "view": self.view, "project": snap.get("project_id"), "active_path": self.cockpit.active,
            "tab": self.cockpit.tab, "focus": self.cockpit.focus, "composing": self.cockpit.composing,
            "sheet": type(self.cockpit.sheet).__name__ if self.cockpit.sheet else None,
            "toast": self.cockpit.toast[0] if self.cockpit.toast else None,
            "agents": [r["key"] for r in self.cockpit.rows], "pending_owner": len(self.cockpit.oq),
            "sidebar": self.cockpit.side_open, "notifier": self.cockpit.notifier.active,
            "board_ok": bool(snap.get("ok")), "board_error": snap.get("error"),
            "board_age": (time.time() - snap["fetched"]) if snap.get("fetched") else None,
            **self.stats,
        }
        tmp = self.status_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self.status_path)
        except OSError:
            pass

    # ── drawing ──────────────────────────────────────────────────────
    def _draw_hero(self, root, rect, mono: float, dt: float) -> None:
        x, y, w, h = rect
        entry = self.scenes.order[self.idx] if self.scenes.order and self.idx < len(self.scenes.order) else None
        title = entry.title.upper() if entry else "HERO"
        n = len(self.scenes.order)
        v = panels.panel(root, x, y, w, h, title, f"{self.idx + 1} / {n}" if n else "", T.MUTED)
        if entry is not None and self.scene_err is None:
            try:
                if self.scene is None:
                    self.scene = entry.cls()
                    self._hero_size = None
                if self._hero_size != (v.w, v.h):
                    self.scene.setup(v.w, v.h)
                    self._hero_size = (v.w, v.h)
                self.scene.render(v, mono - self.scene_t0, dt, self.ctx)
                return
            except Exception as e:
                self._drop_scene()
                self.scene_err = f"{type(e).__name__}: {e}"
                v.clear()
        v.text(1, 1, "This scene stopped with an error:", T.MUTED)
        v.text(1, 3, fit(self.scene_err or "no scene", v.w - 2), T.ROSE)
        v.text(1, 5, "Fix the file and it reloads by itself, or press another number.", T.FAINT)

    def _draw_small(self, canvas: Canvas, w: int, h: int) -> None:
        v = canvas.view()
        v.fill(0, 0, w, h, T.OBSIDIAN)
        lines = ["N Y X U S   C O N T R O L   B O A R D", "",
                 f"This board needs at least {MIN_W} × {MIN_H} cells.",
                 f"This terminal is {w} × {h}. Make it larger or the font smaller."]
        y0 = max(0, (h - len(lines)) // 2)
        for i, ln in enumerate(lines):
            v.text(max(0, (w - len(ln)) // 2), y0 + i, fit(ln, w), T.WHITE if i == 0 else T.MUTED, bold=(i == 0))

    # ── main loop ────────────────────────────────────────────────────
    def run(self) -> int:
        self.board.start()
        self.vitals.start()
        self.cockpit.start()
        frame_dt = 1.0 / self.fps
        with Terminal() as term:
            try:
                return self._loop(term, frame_dt)
            finally:
                self._drop_scene()
                self.cockpit.stop()
                self.board.stop()
                self.vitals.stop()
                try:
                    os.unlink(self.status_path)
                except OSError:
                    pass

    def _loop(self, term: Terminal, frame_dt: float) -> int:
        canvas = None
        rects: dict = {}
        size = (0, 0)
        mono = last = time.monotonic()
        next_frame = mono
        self.show(self.idx, mono)
        last_second = -1
        last_versions = None
        files_at = status_at = 0.0
        win_t0, win_frames, win_ms, win_max = mono, 0, 0.0, 0.0

        while not term.stop:
            events = term.events(max(0.0, next_frame - time.monotonic()))
            keys = [e for e in events if isinstance(e, str)]
            if self.lib_open and keys:
                # The library has the keyboard until it closes. After a
                # launch from the parked copy it closes by itself: the
                # pull-down has been put away, so the next look at the
                # board should be the board.
                event = self.lib.handle(keys)
                if event == "close" or (event == "launched" and self.args.role == "desk"):
                    self.close_library()
                keys = events = []
                last_second = -1
            if self.view == "mission" and events and not self.lib_open:
                # The cockpit takes keys, clicks, wheel and paste.
                self.cockpit.handle(events, time.time())
                want, self.cockpit.want = self.cockpit.want, None
                if want == "quit":
                    return 0
                if want == "library":
                    self.open_library()
                elif want == "ambient":
                    self.set_view("ambient")
                elif want == "hide":
                    self.hide_desk()
                keys = []
                last_second = -1
            for key in keys:
                mono = time.monotonic()
                if key in ("q", "Q", "\x03", "\x04"):
                    return 0
                if key in ("v", "V", "m", "M"):
                    self.set_view("mission")
                    last_second = -1
                    break
                if key in ("o", "O", "/"):
                    self.open_library()
                    last_second = -1
                    break
                if key in "123456789":
                    if int(key) <= len(self.scenes.order):
                        self.show(int(key) - 1, mono)
                elif key in ("c", "C", "n", " ", "\t", "right"):
                    self.show(self.idx + 1, mono)
                elif key in ("b", "p", "left"):
                    self.show(self.idx - 1, mono)
                elif key in ("h", "H", "\x1b") and self.args.role == "desk":
                    self.hide_desk()
                elif key in ("r", "R"):
                    self.board.refresh()
                    if canvas:
                        canvas.invalidate()
                last_second = -1
            mono = time.monotonic()
            if mono < next_frame:
                continue  # woke early for a key; finish waiting out the frame
            dt = min(0.25, mono - last)
            last = mono
            next_frame += frame_dt
            if next_frame < mono - 0.25:
                next_frame = mono + frame_dt  # fell behind (suspend, stall): do not sprint

            t_start = time.perf_counter()
            if term.resized:
                term.resized = False
                size = term.size()
                canvas = self.canvas = Canvas(size[0], size[1], T.OBSIDIAN)
                rects = layout(*size)
                last_second = -1
                self.cockpit.dirty = True

            if mono - files_at >= 1.0:
                files_at = mono
                self._poll_files(mono)
            self._poll_control(mono)
            if self.cycle_at and mono >= self.cycle_at:
                self.show(self.idx + 1, mono)

            w, h = size
            if w < MIN_W or h < MIN_H:
                self._draw_small(canvas, w, h)
                term.frame(canvas.render())
                if mono - status_at >= 2.0:
                    status_at = mono
                    self._write_status(size)
                continue

            now = time.time()
            snap, vit = self.board.snap, self.vitals.snap
            self.ctx.board, self.ctx.vitals = snap, vit
            self.ctx.health = self.cockpit.health
            root = canvas.view()
            if self._crash_after and self.frames >= self._crash_after:
                raise RuntimeError("crash requested by NYXUS_BOARD32_CRASH_AFTER")
            mission = self.view == "mission" and not self.lib_open

            # Panels only change when the clock ticks or new data lands,
            # so that is the only time they are redrawn. The hero is live.
            versions = (snap.get("version"), id(vit))
            if self.lib_open:
                # The library takes the whole panel area; the hero rests.
                if int(now) != last_second or self.lib.dirty:
                    last_second = int(now)
                    panels.draw_header(root, snap, now)
                    self.lib.draw(root, 0, 2, w, h - 3, now)
                    self.lib.draw_footer(root, h - 1)
            elif mission:
                # The cockpit redraws when something changed or the clock
                # ticked; in between, only the pulsing cells are touched.
                self.cockpit._sync(now)
                if self.cockpit.dirty or int(now) != last_second:
                    last_second = int(now)
                    self._wipe = False
                    self.cockpit.draw(root, w, h, now)
                self.cockpit.animate(root, mono)
            elif int(now) != last_second or versions != last_versions or self.repaint:
                canvas.clear_hits()
                last_second, last_versions, self.repaint = int(now), versions, False
                if self._wipe:
                    self._wipe = False
                    root.fill(0, 0, w, h, T.OBSIDIAN)
                note = self.note
                panels.draw_header(root, snap, now)
                panels.draw_head(root, *rects["head"], snap, now)
                panels.draw_pipeline(root, *rects["pipeline"], snap, now)
                panels.draw_tokens(root, *rects["tokens"], snap, now)
                panels.draw_vitals(root, *rects["vitals"], vit, snap.get("machine") or "")
                panels.draw_alerts(root, *rects["alerts"], snap, now)
                panels.draw_lanes(root, *rects["lanes"], snap, now)
                panels.draw_feed(root, *rects["feed"], snap, now)
                panels.draw_footer(root, h - 1, snap, [e.title for e in self.scenes.order], self.idx, now, note,
                                   hide_key=self.args.role == "desk")

            if not self.lib_open and not mission:
                self._draw_hero(root, rects["hero"], mono, dt)
            try:
                term.frame(canvas.render())
            except OSError:
                return 0  # the terminal went away mid-frame

            self.frames += 1
            ms = (time.perf_counter() - t_start) * 1000
            win_frames += 1
            win_ms += ms
            win_max = max(win_max, ms)
            if mono - status_at >= 2.0:
                span = mono - win_t0
                if span > 0 and win_frames:
                    self.stats = {"fps": win_frames / span, "frame_ms": win_ms / win_frames, "frame_ms_max": win_max}
                win_t0, win_frames, win_ms, win_max = mono, 0, 0.0, 0.0
                status_at = mono
                self._write_status(size)
            if self.args.frames and self.frames >= self.args.frames:
                return 0
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nyxus-board-32", description="Nyxus Control Board v2: mission-control cockpit and wall dashboard.")
    ap.add_argument("--project", default=None,
                    help="board project (default: NYXUS_BOARD_PROJECT, else the registered project this folder "
                         "is in, else the board's most active project)")
    ap.add_argument("--fps", type=int, default=int(os.environ.get("NYXUS_BOARD32_FPS", "24")))
    ap.add_argument("--scene", default=os.environ.get("NYXUS_BOARD32_SCENE", ""), help="scene to open on (name or number)")
    ap.add_argument("--cycle", type=float, default=float(os.environ.get("NYXUS_BOARD32_CYCLE", "0")),
                    help="seconds between automatic scene changes (0 = stay put)")
    ap.add_argument("--view", choices=("mission", "ambient"), default=os.environ.get("NYXUS_BOARD32_VIEW", "mission"),
                    help="mission: the clickable cockpit (default). ambient: the showcase with the ASCII hero")
    ap.add_argument("--frames", type=int, default=0, help=argparse.SUPPRESS)  # exit after N frames (tests)
    ap.add_argument("--role", default="", help=argparse.SUPPRESS)             # "desk" for the parked copy
    ap.add_argument("--open", default="", help=argparse.SUPPRESS)             # "library": start with it open
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)
    if not sys.stdout.isatty():
        print("nyxus-board-32: this is a full-screen board; run it in a terminal.", file=sys.stderr)
        return 2
    pick = autoproject.resolve(args.project)
    args.project, args.project_note = pick.project, pick.note
    app = App(args)
    if args.scene.isdigit() and 1 <= int(args.scene) <= len(app.scenes.order):
        app.idx = int(args.scene) - 1
    if args.open == "library":
        app.open_library()
    return app.run()
