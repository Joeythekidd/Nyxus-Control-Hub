"""Example custom scene: plum rain.

Copy this file into either scene folder and it appears on the board within
a second (no restart), on the next free number key:

    ~/.config/nyxus-board-32/scenes/rain.py          (yours, survives updates)
    ~/Projects/nyxus-board-32/nyxus_board32/scenes/  (next to the built-ins)

Preview it without the board:   tests/preview_scene.py rain
"""

import random

from nyxus_board32 import theme
from nyxus_board32.scenes import Scene


class Rain(Scene):
    title = "Plum Rain"   # shown in the hero's title bar and the footer
    order = 50            # built-ins are 10-40; lower sorts earlier

    def setup(self, w, h):
        """Called when the scene is shown and whenever the panel resizes."""
        rnd = random.Random(7)
        # One falling streak per column: (start offset, speed in rows/s, length)
        self.drops = [(rnd.uniform(0, h * 2), rnd.uniform(4, 13), rnd.randint(3, 8)) for _ in range(w)]

    def render(self, c, t, dt, ctx):
        """Draw one frame into c (already cleared). t is seconds on screen."""
        # Busier machine, heavier rain: scenes can read live vitals.
        load = (ctx.vitals.get("cpu") or 0) / 100
        for x, (offset, speed, length) in enumerate(self.drops):
            if x % 2 and load < 0.5:
                continue
            head = (offset + t * speed) % (c.h + length)
            for k in range(length):
                y = int(head) - k
                brightness = 1.0 - k / length
                c.put(x, y, "|" if k else "!", theme.ramp(0.15 + 0.85 * brightness), bold=(k == 0))
