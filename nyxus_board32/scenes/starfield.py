"""Twinkling Starfield: fixed stars that breathe, dust that drifts, and
now and then something falling."""

import math
import random

from nyxus_board32 import theme
from nyxus_board32.scenes import Scene


class Starfield(Scene):
    title = "Twinkling Starfield"
    order = 20

    def setup(self, w, h):
        self.size = (w, h)
        rnd = self.rnd = random.Random(1217)
        self.stars = []
        used = set()
        for _ in range(w * h // 11):
            p = (rnd.randrange(w), rnd.randrange(h))
            if p in used:
                continue
            used.add(p)
            mag = rnd.random() ** 2.6  # most stars are faint; a few blaze
            ch = "." if mag < 0.30 else "·" if mag < 0.55 else "+" if mag < 0.80 else "*"
            self.stars.append((p[0], p[1], mag, ch, rnd.uniform(0.35, 2.4), rnd.uniform(0, math.tau)))
        # Per-cell grain, so dust thins out toward the edge of a cloud
        # instead of filling it in as a solid block.
        self.grain = [[rnd.random() for _ in range(w)] for _ in range(h)]
        self.meteors = []
        self.next_meteor = 2.5

    def render(self, c, t, dt, ctx):
        if (c.w, c.h) != self.size:
            self.setup(c.w, c.h)
        w, h = c.w, c.h
        put, ramp, sin = c.put, theme.ramp, math.sin

        # Dust: three slow interfering waves; only their crests are drawn.
        a = [sin(x * 0.071 + t * 0.050) for x in range(w)]
        b = [sin(y * 0.330 - t * 0.037) for y in range(h)]
        d = [sin(k * 0.047 + t * 0.021 + 1.7) for k in range(w + 2 * h)]
        for y in range(h):
            by = b[y]
            grain = self.grain[y]
            for x in range(w):
                n = a[x] + by + d[x + 2 * y] - 1.55
                if n > 0 and n * 0.42 > grain[x]:
                    put(x, y, ":" if n > 0.9 else ".", ramp(0.04 + n * 0.16))

        for x, y, mag, ch, f, ph in self.stars:
            tw = 0.5 + 0.5 * sin(t * f + ph)
            v = (0.16 + 0.84 * mag) * (0.30 + 0.70 * tw)
            put(x, y, ch, ramp(0.10 + 0.90 * v), None, mag > 0.8 and tw > 0.7)

        if t >= self.next_meteor:
            r = self.rnd
            self.meteors.append([r.uniform(0.05, 0.75) * w, r.uniform(-1, h * 0.35), r.uniform(46, 70), r.uniform(7, 12), 0.0])
            self.next_meteor = t + r.uniform(4.0, 9.0)
        alive = []
        for m in self.meteors:
            m[4] += dt
            life = m[4]
            if life > 1.1:
                continue
            alive.append(m)
            fade = 1.0 - life / 1.1
            for k in range(14):
                back = k * 0.012
                if life < back:
                    break
                mx = int(m[0] + m[2] * (life - back))
                my = int(m[1] + m[3] * (life - back))
                v = fade * (1.0 - k / 14)
                put(mx, my, "*" if k == 0 else "=" if k < 4 else "-", ramp(0.15 + 0.85 * v), None, k == 0)
        self.meteors = alive
