#!/usr/bin/env python3
"""Render one frame of one scene, without starting the board.

    tests/preview_scene.py planet                 # print it as text
    tests/preview_scene.py planet --png out.png   # or save a picture
    tests/preview_scene.py my_scene --t 12.5 --size 92x18

Handy while writing a scene of your own.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from nyxus_board32 import panels, theme  # noqa: E402
from nyxus_board32.app import USER_SCENES  # noqa: E402
from nyxus_board32.canvas import Canvas  # noqa: E402
from nyxus_board32.scenes import Context, SceneManager  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("scene")
    ap.add_argument("--t", type=float, default=6.0, help="scene time in seconds")
    ap.add_argument("--size", default="92x18", help="interior size, COLSxROWS")
    ap.add_argument("--png", default="")
    args = ap.parse_args()
    w, h = (int(v) for v in args.size.lower().split("x"))

    mgr = SceneManager([os.path.join(ROOT, "nyxus_board32", "scenes"), USER_SCENES])
    for err in mgr.errors():
        print("load error:", err, file=sys.stderr)
    idx = mgr.index_of(args.scene)
    if idx is None:
        print("no such scene; have:", ", ".join(e.name for e in mgr.order), file=sys.stderr)
        return 1
    entry = mgr.order[idx]
    canvas = Canvas(w + 4, h + 2, theme.OBSIDIAN)
    view = panels.panel(canvas.view(), 0, 0, w + 4, h + 2, entry.title.upper())
    ctx = Context()
    ctx.vitals = {"cpu": 35.0, "gpu": {"util": 20.0}}
    scene = entry.cls()
    scene.setup(view.w, view.h)
    # Step the clock forward so scenes that integrate over time have settled.
    steps = max(1, int(args.t * 24))
    for i in range(steps):
        view.clear()
        scene.render(view, args.t * (i + 1) / steps, 1 / 24, ctx)
    scene.teardown()

    if args.png:
        from vt import Screen
        scr = Screen(canvas.w, canvas.h)
        scr.cells = [canvas.cells[y * canvas.w:(y + 1) * canvas.w] for y in range(canvas.h)]
        font = subprocess.run(["fc-match", "-f", "%{file}", "JetBrainsMono Nerd Font:style=Regular"],
                              capture_output=True, text=True).stdout.strip()
        scr.png(args.png, font)
        print("wrote", args.png)
    else:
        for y in range(canvas.h):
            print("".join(c[0] for c in canvas.cells[y * canvas.w:(y + 1) * canvas.w]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
