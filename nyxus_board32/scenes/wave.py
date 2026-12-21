"""Live Activity / Audio Wave.

When something is playing this is its spectrum (via cava). In silence it
becomes the machine's own pulse: a wave whose height follows CPU and GPU
load, with a ripple running through it each time the board feed speaks.
"""

import math

from nyxus_board32 import theme
from nyxus_board32.audio import Spectrum
from nyxus_board32.scenes import Scene

BLOCKS = " ▁▂▃▄▅▆▇█"


class Wave(Scene):
    title = "Live Wave"
    order = 30
    spectrum = None

    def setup(self, w, h):
        self.size = (w, h)
        self.n = max(8, (w - 1) // 3)   # bars two cells wide, one apart
        self.levels = [0.0] * self.n
        self.peaks = [0.0] * self.n
        self.mixv = 0.0          # 0 = machine activity, 1 = audio
        self.load = 0.1
        self.ripples = []
        self.last_msg = None
        if self.spectrum:
            self.spectrum.stop()
        self.spectrum = Spectrum(self.n)
        self.spectrum.start()

    def teardown(self):
        if self.spectrum:
            self.spectrum.stop()
            self.spectrum = None

    def render(self, c, t, dt, ctx):
        if (c.w, c.h) != self.size:
            self.setup(c.w, c.h)
        n, w, h = self.n, c.w, c.h
        sin = math.sin
        vit = ctx.vitals or {}
        cpu = (vit.get("cpu") or 0) / 100
        gpu = ((vit.get("gpu") or {}).get("util") or 0) / 100
        self.load += (max(cpu, gpu) - self.load) * min(1.0, dt * 1.5)

        feed = (ctx.board or {}).get("feed") or []
        newest = feed[0]["id"] if feed else None
        if newest != self.last_msg:
            if self.last_msg is not None:
                self.ripples.append(0.0)
            self.last_msg = newest
        self.ripples = [r + dt * 0.55 for r in self.ripples if r < 1.3]

        sp = self.spectrum
        audio = sp.levels if sp and sp.live and len(sp.levels) == n else None
        self.mixv += ((1.0 if audio else 0.0) - self.mixv) * min(1.0, dt * 2.5)
        amp = 0.34 + 0.62 * self.load
        k = min(1.0, dt * 14)
        for i in range(n):
            u = i / (n - 1)
            a = 0.50 * (0.5 + 0.5 * sin(i * 0.42 - t * 1.9)) \
                + 0.32 * (0.5 + 0.5 * sin(i * 0.15 + t * 0.63)) \
                + 0.18 * (0.5 + 0.5 * sin(i * 1.3 + t * 3.1))
            v = amp * (0.12 + 0.88 * a)
            for r in self.ripples:
                v += 0.55 * math.exp(-((u - r) * 14) ** 2)
            if self.mixv > 0.01:
                v = v * (1 - self.mixv) + (audio[i] if audio else 0.0) * self.mixv
            v = min(1.0, v)
            self.levels[i] += (v - self.levels[i]) * k
            self.peaks[i] = max(self.levels[i], self.peaks[i] - dt * 0.42)

        top = 2                       # rows kept clear for the caption
        rows = h - top
        x0 = (w - (n * 3 - 1)) // 2
        put, ramp = c.put, theme.ramp
        for i in range(n):
            eighths = int(self.levels[i] * rows * 8)
            full, rem = divmod(eighths, 8)
            pr = int(self.peaks[i] * rows)
            for x in (x0 + i * 3, x0 + i * 3 + 1):
                for r in range(full):
                    put(x, h - 1 - r, "█", ramp(0.36 + 0.64 * (r / rows) ** 0.75))
                if rem and full < rows:
                    put(x, h - 1 - full, BLOCKS[rem], ramp(0.36 + 0.64 * (full / rows) ** 0.75))
                if full < pr < rows:
                    put(x, h - 1 - pr, "▁", theme.WHITE)
                if not eighths:
                    put(x, h - 1, "▁", ramp(0.3))

        if self.mixv > 0.5:
            c.text(1, 0, "AUDIO", theme.WHITE, bold=True)
            c.text(8, 0, "live spectrum of what is playing", theme.MUTED)
        else:
            c.text(1, 0, "ACTIVITY", theme.WHITE, bold=True)
            c.text(11, 0, f"cpu {cpu * 100:.0f}%   gpu {gpu * 100:.0f}%   ripples on each new feed message", theme.MUTED)
