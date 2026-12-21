"""Nyxus Emblem: the wordmark over its own reflection.

NYXUS turned upside down in still water reads SUXYN, which is the whole
name of the system. A slow light crosses the letters; the water moves.
"""

import math
import random

from nyxus_board32 import theme
from nyxus_board32.scenes import Scene

# 14 × 7, three-column strokes: heavy enough to read from across the room.
GLYPHS = {
    "N": ("###........###", "####.......###", "###.###....###", "###...###..###", "###....###.###", "###.......####", "###........###"),
    "Y": ("###........###", ".###......###.", "..###....###..", "...########...", ".....####.....", ".....####.....", ".....####....."),
    "X": ("###........###", ".###......###.", "...###..###...", ".....####.....", "...###..###...", ".###......###.", "###........###"),
    "U": ("###........###", "###........###", "###........###", "###........###", "###........###", ".###......###.", "...########..."),
    "S": ("..###########.", "###...........", "###...........", "..##########..", "...........###", "...........###", ".###########.."),
}
GW = 14
WORD = "NYXUS"


class Emblem(Scene):
    title = "Nyxus Emblem"
    order = 40

    def setup(self, w, h):
        self.size = (w, h)
        step = 1 if w >= 5 * GW + 4 * 3 + 4 else 2   # narrow panel: every other column
        gw = GW // step
        gap = 3 if step == 1 else 2
        self.total = total = 5 * gw + 4 * gap
        self.ox = (w - total) // 2
        self.refl = max(0, min(5, h - 7 - 4))
        block = 7 + 1 + self.refl
        self.oy = max(0, (h - block - 2) // 2)
        self.pix = []   # (column within the word, glyph row)
        for li, letter in enumerate(WORD):
            g = GLYPHS[letter]
            for gy in range(7):
                for gx in range(gw):
                    if g[gy][gx * step] == "#":
                        self.pix.append((li * (gw + gap) + gx, gy))
        rnd = random.Random(5)
        hy = self.oy + 7
        self.stars = [
            (rnd.randrange(w), rnd.randrange(max(1, hy)), rnd.random(), rnd.uniform(0.4, 1.6), rnd.uniform(0, 6.28))
            for _ in range(w * h // 40)
        ]

    def render(self, c, t, dt, ctx):
        if (c.w, c.h) != self.size:
            self.setup(c.w, c.h)
        w, h = c.w, c.h
        put, ramp, sin, exp = c.put, theme.ramp, math.sin, math.exp
        ox, oy, total = self.ox, self.oy, self.total
        lit = {(ox + x, oy + y) for x, y in self.pix}

        for x, y, base, f, ph in self.stars:
            if (x, y) not in lit:
                put(x, y, ".", ramp(0.06 + 0.34 * base * (0.5 + 0.5 * sin(t * f + ph))))

        sweep = (t * 0.13) % 1.7 - 0.35      # the light's position across the word
        breath = 0.60 + 0.06 * sin(t * 0.7)
        hy = oy + 7                           # the waterline
        for x, y in self.pix:
            d = (x + y * 2.2) / total - sweep
            glow = exp(-(d * 6.5) ** 2)
            v = min(1.0, breath - 0.022 * y + 0.42 * glow)   # a touch brighter at the top
            put(ox + x, oy + y, "@" if glow > 0.55 else "#", ramp(v), None, True)
            # Reflection: the same pixel mirrored below the line, dimmer the
            # deeper it goes, each row sliding with the swell.
            ry = 6 - y
            if ry < self.refl:
                depth = ry / max(1, self.refl)
                shift = int(round(sin(t * 1.1 + ry * 0.9) * (0.6 + depth * 1.2)))
                rv = (0.34 - 0.24 * depth) + 0.22 * glow * (1 - depth)
                put(ox + x + shift, hy + 1 + ry, "=" if ry < 2 else "-" if ry < 4 else ".", ramp(rv))

        for x in range(w):
            edge = abs(x - (w - 1) / 2) / (w / 2)
            put(x, hy, "─", theme.mix(theme.PLUM, theme.GLASS, min(1.0, edge ** 1.4 * 1.15)))

        cap = "N Y X U S   ·   S U X Y N"
        cy = min(h - 1, hy + self.refl + 2)
        c.text((w - len(cap)) // 2, cy, cap, theme.MUTED)
