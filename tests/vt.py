"""A tiny terminal emulator: just enough to replay the board's own output.

It understands exactly what canvas.py and term.py emit (cursor position,
truecolour SGR, bold, clear, private modes) and rebuilds the screen, so a
test can look at what a real terminal would be showing.
"""

from __future__ import annotations

import re

_CSI = re.compile(r"\x1b\[([?0-9;]*)([A-Za-z])")


class Screen:
    def __init__(self, cols: int, rows: int):
        self.cols, self.rows = cols, rows
        self.cells = [[(" ", 0xFFFFFF, 0x000000, False)] * cols for _ in range(rows)]
        self.x = self.y = 0
        self.fg, self.bg, self.bold = 0xFFFFFF, 0x000000, False
        self.clears = 0          # ED (erase display) count: each one is a potential flash
        self.sync_open = False
        self.sync_frames = 0
        self.unsynced_writes = 0  # printable cells written outside a synchronized frame
        self.overflow = 0         # writes past the right or bottom edge
        self.modes: dict[str, bool] = {}
        self.unknown: list[str] = []

    def feed(self, data: str) -> None:
        i, n = 0, len(data)
        while i < n:
            ch = data[i]
            if ch == "\x1b":
                m = _CSI.match(data, i)
                if not m:
                    self.unknown.append(repr(data[i:i + 8]))
                    i += 1
                    continue
                self._csi(m.group(1), m.group(2))
                i = m.end()
                continue
            if ch >= " ":
                if 0 <= self.x < self.cols and 0 <= self.y < self.rows:
                    self.cells[self.y][self.x] = (ch, self.fg, self.bg, self.bold)
                    if not self.sync_open:
                        self.unsynced_writes += 1
                else:
                    self.overflow += 1
                self.x += 1
            i += 1

    def _csi(self, params: str, final: str) -> None:
        if params.startswith("?"):
            on = final == "h"
            self.modes[params[1:]] = on
            if params == "?2026":
                self.sync_open = on
                if on:
                    self.sync_frames += 1
            return
        if final == "H":
            p = [int(v) if v else 1 for v in params.split(";")] if params else [1, 1]
            self.y, self.x = p[0] - 1, (p[1] if len(p) > 1 else 1) - 1
        elif final == "J":
            self.clears += 1
        elif final == "m":
            p = [int(v) if v else 0 for v in params.split(";")] if params else [0]
            k = 0
            while k < len(p):
                v = p[k]
                if v == 0:
                    self.fg, self.bg, self.bold = 0xFFFFFF, 0x000000, False
                elif v == 1:
                    self.bold = True
                elif v == 22:
                    self.bold = False
                elif v in (38, 48) and k + 4 < len(p) and p[k + 1] == 2:
                    col = (p[k + 2] << 16) | (p[k + 3] << 8) | p[k + 4]
                    if v == 38:
                        self.fg = col
                    else:
                        self.bg = col
                    k += 4
                else:
                    self.unknown.append(f"SGR {v}")
                k += 1
        else:
            self.unknown.append(f"CSI {params}{final}")

    def text(self) -> str:
        return "\n".join("".join(c[0] for c in row).rstrip() for row in self.cells)

    def png(self, path: str, font_path: str, cell=(11, 25), font_px=18.5, pad=(14, 10)) -> None:
        """Render the screen roughly as a terminal would, for eyeballing."""
        from PIL import Image, ImageDraw, ImageFont

        cw, chh = cell
        img = Image.new("RGB", (self.cols * cw + pad[0] * 2, self.rows * chh + pad[1] * 2), (3, 2, 3))
        d = ImageDraw.Draw(img)
        font = ImageFont.truetype(font_path, font_px)
        try:
            bold = ImageFont.truetype(font_path.replace("Regular", "Bold"), font_px)
        except OSError:
            bold = font
        rgb = lambda c: ((c >> 16) & 255, (c >> 8) & 255, c & 255)
        vblocks = "▁▂▃▄▅▆▇█"
        hblocks = "▏▎▍▌▋▊▉"
        for y, row in enumerate(self.cells):
            for x, (ch, fg, bg, b) in enumerate(row):
                px, py = pad[0] + x * cw, pad[1] + y * chh
                d.rectangle([px, py, px + cw - 1, py + chh - 1], fill=rgb(bg))
                if ch == " ":
                    continue
                if ch in vblocks:
                    hh = round(chh * (vblocks.index(ch) + 1) / 8)
                    d.rectangle([px, py + chh - hh, px + cw - 1, py + chh - 1], fill=rgb(fg))
                elif ch in hblocks:
                    ww = round(cw * (hblocks.index(ch) + 1) / 8)
                    d.rectangle([px, py, px + ww - 1, py + chh - 1], fill=rgb(fg))
                else:
                    d.text((px, py + 1), ch, font=bold if b else font, fill=rgb(fg))
        img.save(path)
