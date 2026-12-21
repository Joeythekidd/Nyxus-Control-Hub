"""Rotating Planet: a banded, ringed giant turning under one light."""

import math
import random

from nyxus_board32 import theme
from nyxus_board32.scenes import Scene

TW, TH = 256, 72           # surface texture, longitude × latitude
TILT = math.radians(0)     # axis lean in the screen plane (0 keeps the ring a clean ellipse)
ELEV = math.radians(11)    # how far above the ring plane we look from
LIGHT = (-0.58, -0.40, 0.71)
RINGS = ((1.42, 1.66, 1.00), (1.76, 1.96, 0.50))  # inner r, outer r, brightness

# A ring is thinner than a text row, so each cell is sampled at three
# heights and drawn with the stroke that sits where the ring actually is.
STROKE = {
    (1, 0, 0): "¯", (0, 1, 0): "-", (0, 0, 1): "_",
    (1, 1, 0): "=", (0, 1, 1): "=", (1, 0, 1): "=", (1, 1, 1): "=",
}


class Planet(Scene):
    title = "Rotating Planet"
    order = 10
    aspect = 2.3

    def setup(self, w, h):
        self.size = (w, h)
        rnd = random.Random(32)

        # Surface: latitude bands sheared by longitude waves, plus one storm.
        tex = []
        for j in range(TH):
            lat = (j / (TH - 1) - 0.5) * math.pi
            row = []
            for i in range(TW):
                lon = i / TW * math.tau
                band = math.sin(lat * 7.4 + 0.9 * math.sin(lon * 3 + 1.3) + 0.5 * math.sin(lon * 5 - lat * 4))
                v = 0.56 + 0.27 * band + 0.11 * math.sin(lon * 9 + lat * 11) + 0.07 * math.sin(lon * 17 - lat * 6 + 2.1)
                dl = math.remainder(lon - 4.1, math.tau)
                v += 0.34 * math.exp(-((dl * 2.4) ** 2 + ((lat + 0.36) * 7.5) ** 2))
                row.append(min(1.0, max(0.0, v)))
            tex.append(row)
        self.tex = tex

        cx, cy = (w - 1) / 2, (h - 1) / 2
        R = max(2.0, min((h - 1) / 2 - 0.2, w / (2 * 2.04 * self.aspect)))
        ct, st = math.cos(TILT), math.sin(TILT)
        ce, se = math.cos(ELEV), math.sin(ELEV)
        ln = math.sqrt(sum(v * v for v in LIGHT))
        lx, ly, lz = (v / ln for v in LIGHT)

        def ring_at(X, Y):
            """(brightness, in front of the planet?) for a point, or (0, _)."""
            xr = X * ct + Y * st
            yr = -X * st + Y * ct
            rr = math.hypot(xr, yr / se)
            for r0, r1, rb in RINGS:
                if r0 <= rr <= r1:
                    return rb, yr > 0, math.atan2(yr / se, xr)
            return 0.0, yr > 0, 0.0

        self.disk = []   # (x, y, lon 0..1, texture row, lit)
        self.ring = []   # (x, y, brightness, angle, char)
        taken = set()
        for y in range(h):
            for x in range(w):
                X = (x - cx) / (R * self.aspect)
                Y = (y - cy) / R
                d2 = X * X + Y * Y
                inside = d2 < 1.0

                hits, bright, ang = [], 0.0, 0.0
                for sub in (-1 / 3, 0.0, 1 / 3):
                    Ys = (y + sub - cy) / R
                    b, front, a = ring_at(X, Ys)
                    # Behind the planet the ring is hidden by the disk.
                    seen = b > 0 and (front or X * X + Ys * Ys >= 1.0)
                    hits.append(1 if seen else 0)
                    if seen:
                        bright, ang = max(bright, b), a
                if any(hits):
                    # The planet's shadow falls across the ring behind it.
                    xr = X * ct + Y * st
                    yr = -X * st + Y * ct
                    if yr < 0 and 0.15 < xr < 1.25 and abs(yr) < 0.62:
                        bright *= 0.30
                    self.ring.append((x, y, bright, ang, STROKE[tuple(hits)]))
                    taken.add((x, y))
                    continue
                if inside:
                    Z = math.sqrt(1.0 - d2)
                    xr = X * ct + Y * st
                    yr = -X * st + Y * ct
                    y2 = yr * ce - Z * se
                    z2 = yr * se + Z * ce
                    lat = math.asin(max(-1.0, min(1.0, -y2)))
                    lon = math.atan2(xr, z2) / math.tau % 1.0
                    lit = max(0.0, X * lx + Y * ly + Z * lz)
                    self.disk.append((x, y, lon, int((lat / math.pi + 0.5) * (TH - 1)), lit ** 0.75))
                    taken.add((x, y))

        self.stars = []
        for _ in range(w * h // 30):
            p = (rnd.randrange(w), rnd.randrange(h))
            if p not in taken:
                self.stars.append((p[0], p[1], rnd.random(), rnd.uniform(0.5, 1.8), rnd.uniform(0, 6.28)))

    def render(self, c, t, dt, ctx):
        if (c.w, c.h) != self.size or ctx.aspect != self.aspect:
            self.aspect = ctx.aspect
            self.setup(c.w, c.h)
        put, ramp, shade, tex, sin = c.put, theme.ramp, theme.shade, self.tex, math.sin

        for x, y, base, f, ph in self.stars:
            b = base * (0.55 + 0.45 * sin(t * f + ph))
            put(x, y, "." if base < 0.75 else "+", ramp(0.08 + 0.5 * b))

        rot = t * 0.032
        for x, y, lon, row, lit in self.disk:
            u = (lon + rot) % 1.0 * TW
            i = int(u)
            fr = u - i
            line = tex[row]
            surface = line[i % TW] * (1 - fr) + line[(i + 1) % TW] * fr
            v = (0.30 + 0.70 * surface) * lit
            if v > 0.035:
                put(x, y, shade(0.12 + v * 0.95), ramp(0.20 + 0.80 * v), None, v > 0.66)

        swirl = t * 0.22
        for x, y, b, ang, ch in self.ring:
            v = b * (0.86 + 0.14 * sin(ang * 6 - swirl))
            put(x, y, ch, ramp(0.24 + 0.66 * v), None, v > 0.8)
