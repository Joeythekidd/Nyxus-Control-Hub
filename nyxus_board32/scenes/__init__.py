"""Hero scenes: the hot-swappable ASCII art plugins.

A scene is one small file. Drop a `.py` that defines a `Scene` subclass, or
just a `.txt` of ASCII art, into either scene folder and it joins the
rotation within a second, with no restart:

    <project>/nyxus_board32/scenes/        the built-in five live here
    ~/.config/nyxus-board-32/scenes/       yours

Edit a scene file while the board is running and it reloads in place. A
scene that raises is shown as an error in the hero panel; it cannot take
the board down.

The whole contract:

    from nyxus_board32.scenes import Scene
    from nyxus_board32 import theme

    class Rain(Scene):
        title = "Rain"            # shown on the board
        order = 50                # position in the 1-9 key order

        def setup(self, w, h):    # on show, and whenever the panel resizes
            ...
        def render(self, c, t, dt, ctx):
            # c   : a View, already cleared. c.w × c.h cells.
            #       c.put(x, y, "#", theme.ramp(0.8))   c.text(x, y, "hi", theme.WHITE)
            # t   : seconds since the scene was shown;  dt: seconds since last frame
            # ctx : ctx.vitals and ctx.board (latest snapshots), ctx.aspect
            ...
        def teardown(self):       # on hide: stop anything you started
            ...
"""

from __future__ import annotations

import math
import os
import types

from .. import theme

_counter = 0


class Context:
    """What a scene may look at while it draws."""

    def __init__(self) -> None:
        self.vitals: dict = {}
        self.board: dict = {}
        self.health: dict = {}   # launched agents' watchdog state, by role
        self.aspect = 2.3  # a cell is about 2.3× taller than it is wide


class Scene:
    name = ""        # id; defaults to the file name
    title = ""       # display name; defaults to the class name
    order = 100      # sort key for the number keys

    def setup(self, w: int, h: int) -> None:
        pass

    def render(self, c, t: float, dt: float, ctx: Context) -> None:
        raise NotImplementedError

    def teardown(self) -> None:
        pass


class TextArt(Scene):
    """A static block of ASCII art, centred, with a slow light sweeping it."""

    art = ""

    def setup(self, w: int, h: int) -> None:
        self.lines = [ln.rstrip() for ln in self.art.expandtabs(4).splitlines()]
        while self.lines and not self.lines[-1]:
            self.lines.pop()
        while self.lines and not self.lines[0]:
            self.lines.pop(0)
        self.aw = max((len(ln) for ln in self.lines), default=0)

    def render(self, c, t, dt, ctx) -> None:
        ox = (c.w - self.aw) // 2
        oy = (c.h - len(self.lines)) // 2
        span = max(1, self.aw + len(self.lines) * 2)
        sweep = (t * 0.16) % 1.5 - 0.25
        for j, ln in enumerate(self.lines):
            for i, ch in enumerate(ln):
                if ch == " " or len(ch.encode()) > 3:
                    continue
                d = (i + j * 2) / span - sweep
                glow = math.exp(-(d * 7) ** 2)
                c.put(ox + i, oy + j, ch, theme.ramp(0.52 + 0.48 * glow), bold=glow > 0.6)


class Entry:
    def __init__(self, path: str):
        self.path = path
        self.mtime = -1
        self.cls: type | None = None
        self.error: str | None = None
        self.stem = os.path.splitext(os.path.basename(path))[0]

    @property
    def name(self) -> str:
        return (self.cls.name if self.cls else "") or self.stem

    @property
    def title(self) -> str:
        return (self.cls.title if self.cls else "") or self.stem.replace("_", " ").title()

    @property
    def order(self):
        return (self.cls.order if self.cls else 999, self.stem)


class SceneManager:
    """Discovers scene files and reloads them when they change on disk."""

    def __init__(self, dirs: list[str]):
        self.dirs = dirs
        self.entries: dict[str, Entry] = {}
        self.order: list[Entry] = []
        self.poll()

    def poll(self) -> set[str]:
        """Rescan. Returns the paths that were added, changed or removed."""
        changed: set[str] = set()
        seen = set()
        for d in self.dirs:
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for fn in names:
                if fn.startswith(("_", ".")) or not fn.endswith((".py", ".txt")):
                    continue
                path = os.path.join(d, fn)
                try:
                    mtime = os.stat(path).st_mtime_ns
                except OSError:
                    continue
                seen.add(path)
                e = self.entries.get(path)
                if e is None:
                    e = self.entries[path] = Entry(path)
                if e.mtime != mtime:
                    e.mtime = mtime
                    self._load(e)
                    changed.add(path)
        for path in [p for p in self.entries if p not in seen]:
            del self.entries[path]
            changed.add(path)
        if changed:
            # A file that never loaded has nothing to show; one that loaded
            # before and is now broken keeps its slot (with the last good
            # class) so a typo mid-edit does not reshuffle the keys.
            self.order = sorted((e for e in self.entries.values() if e.cls), key=lambda e: e.order)
        return changed

    def _load(self, e: Entry) -> None:
        global _counter
        try:
            with open(e.path, encoding="utf-8") as f:
                src = f.read()
            if e.path.endswith(".txt"):
                e.cls = type("Art_" + e.stem, (TextArt,), {"art": src, "name": e.stem})
                e.error = None
                return
            _counter += 1
            mod = types.ModuleType(f"nb32_scene_{e.stem}_{_counter}")
            mod.__file__ = e.path
            exec(compile(src, e.path, "exec"), mod.__dict__)
            found = [
                v for v in mod.__dict__.values()
                if isinstance(v, type) and issubclass(v, Scene)
                and v.__module__ == mod.__name__ and v.__dict__.get("render")
            ]
            if not found:
                raise ValueError("no Scene subclass with a render() method")
            cls = found[0]
            if not cls.name:
                cls.name = e.stem
            if not cls.title:
                cls.title = cls.__name__
            e.cls = cls
            e.error = None
        except Exception as ex:  # keep the last good class, report the error
            e.error = f"{os.path.basename(e.path)}: {type(ex).__name__}: {ex}"

    def errors(self) -> list[str]:
        return [e.error for e in self.entries.values() if e.error]

    def index_of(self, name: str) -> int | None:
        name = name.lower()
        for i, e in enumerate(self.order):
            if name in (e.name.lower(), e.stem.lower(), e.title.lower()):
                return i
        return None
