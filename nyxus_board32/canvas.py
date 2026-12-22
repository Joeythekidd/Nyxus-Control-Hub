"""Cell buffer with a diffing renderer.

Every frame is drawn into the buffer, then `render()` emits only the cells
that changed since the last frame. Together with synchronized output in
term.py that is what makes the board flicker-free: the terminal never sees
a clear, and never sees a half-drawn frame.

One cell is one column, always: render() swaps anything the terminal would
draw wider or narrower for a stand-in, so a border further along the row can
never be pushed out of line.
"""

from __future__ import annotations

from . import theme
from .textutil import glyph

Cell = tuple  # (char, fg, bg, bold)


class Canvas:
    def __init__(self, w: int, h: int, base_bg: int):
        self.w = w
        self.h = h
        self.base = base_bg
        self.cells: list[Cell] = [(" ", 0, base_bg, False)] * (w * h)
        self._prev: list[Cell] | None = None
        # Hit boxes: what a click at (x, y) means. Rebuilt on every full
        # panel pass; the last one registered over a cell wins, so an
        # overlay drawn after the panels sits on top of them for clicks too.
        self.hits: list[tuple] = []

    def clear_hits(self) -> None:
        self.hits = []

    def hit_at(self, x: int, y: int) -> tuple | None:
        """(id, data) of the topmost hit box under a cell, or None."""
        for x0, y0, x1, y1, hid, data in reversed(self.hits):
            if x0 <= x < x1 and y0 <= y < y1:
                return hid, data
        return None

    def view(self, x: int = 0, y: int = 0, w: int | None = None, h: int | None = None) -> "View":
        return View(self, x, y, self.w - x if w is None else w, self.h - y if h is None else h)

    def invalidate(self) -> None:
        """Force the next render to repaint every cell."""
        self._prev = None

    def render(self) -> str:
        cells, prev, w = self.cells, self._prev, self.w
        full = prev is None
        out: list[str] = []
        add = out.append
        cur_fg = cur_bg = cur_bold = None
        for y in range(self.h):
            a = y * w
            row = cells[a:a + w]
            if full:
                prow = None
            else:
                prow = prev[a:a + w]
                if row == prow:
                    continue
            x = 0
            while x < w:
                if prow is not None and row[x] == prow[x]:
                    x += 1
                    continue
                # A run of changed cells; bridge gaps of up to 3 unchanged
                # cells, since a cursor move costs more than repainting them.
                end = x + 1
                gap = 0
                k = end
                while k < w:
                    if prow is None or row[k] != prow[k]:
                        end = k + 1
                        gap = 0
                    else:
                        gap += 1
                        if gap > 3:
                            break
                    k += 1
                add(f"\x1b[{y + 1};{x + 1}H")
                for k in range(x, end):
                    ch, fg, bg, bold = row[k]
                    if fg != cur_fg or bg != cur_bg or bold != cur_bold:
                        parts = []
                        if bold != cur_bold:
                            parts.append("1" if bold else "22")
                            cur_bold = bold
                        if fg != cur_fg:
                            parts.append(f"38;2;{(fg >> 16) & 255};{(fg >> 8) & 255};{fg & 255}")
                            cur_fg = fg
                        if bg != cur_bg:
                            parts.append(f"48;2;{(bg >> 16) & 255};{(bg >> 8) & 255};{bg & 255}")
                            cur_bg = bg
                        add("\x1b[" + ";".join(parts) + "m")
                    add(ch if " " <= ch <= "~" and len(ch) == 1 else glyph(ch))
                x = end
        self._prev = cells[:]
        return "".join(out)


class View:
    """A clipped window onto a canvas. Panels and scenes draw through one."""

    def __init__(self, canvas: Canvas, x0: int, y0: int, w: int, h: int, rowbg: list[int] | None = None):
        x0 = max(0, min(x0, canvas.w))
        y0 = max(0, min(y0, canvas.h))
        self._c = canvas
        self.x0 = x0
        self.y0 = y0
        self.w = max(0, min(w, canvas.w - x0))
        self.h = max(0, min(h, canvas.h - y0))
        # Background colour of each row, so clear() can restore a gradient.
        self.rowbg = rowbg

    def sub(self, x: int, y: int, w: int, h: int) -> "View":
        x = max(0, x)
        y = max(0, y)
        w = max(0, min(w, self.w - x))
        h = max(0, min(h, self.h - y))
        rb = self.rowbg[y:y + h] if self.rowbg else None
        return View(self._c, self.x0 + x, self.y0 + y, w, h, rb)

    def hit(self, x: int, y: int, w: int, h: int, hid: str, **data) -> None:
        """Make a rectangle of this view clickable. Clipped like everything else."""
        x1, y1 = max(0, x), max(0, y)
        x2, y2 = min(self.w, x + w), min(self.h, y + h)
        if x2 > x1 and y2 > y1:
            self._c.hits.append((self.x0 + x1, self.y0 + y1, self.x0 + x2, self.y0 + y2, hid, data))

    def button(self, x: int, y: int, label: str, hid: str, fg: int, bg: int | None = None,
               bold: bool = False, **data) -> int:
        """Text that is also a hit box. Returns the x just past it."""
        end = self.text(x, y, label, fg, bg, bold)
        self.hit(x, y, len(label), 1, hid, **data)
        return end

    def put(self, x: int, y: int, ch: str, fg: int, bg: int | None = None, bold: bool = False) -> None:
        """One cell. With bg=None the cell keeps whatever is behind it."""
        if 0 <= x < self.w and 0 <= y < self.h:
            cells = self._c.cells
            i = (self.y0 + y) * self._c.w + self.x0 + x
            cells[i] = (ch, fg, cells[i][2] if bg is None else bg, bold)

    def text(self, x: int, y: int, s: str, fg: int, bg: int | None = None, bold: bool = False) -> int:
        """Left-to-right text, clipped. Returns the x just past the text.

        In crisp contrast mode a colour too dim for what is behind it is
        lifted just enough to read (WCAG AA). Art drawn with put() is not.
        """
        if not (0 <= y < self.h):
            return x + len(s)
        cells = self._c.cells
        base = (self.y0 + y) * self._c.w + self.x0
        w = self.w
        if theme.CRISP:
            need = theme.AA_TEXT if any(map(str.isalnum, s)) else theme.AA_GRAPHIC
            for ch in s:
                if 0 <= x < w:
                    i = base + x
                    on = cells[i][2] if bg is None else bg
                    cells[i] = (ch, theme.legible(fg, on, need), on, bold)
                x += 1
            return x
        for ch in s:
            if 0 <= x < w:
                i = base + x
                cells[i] = (ch, fg, cells[i][2] if bg is None else bg, bold)
            x += 1
        return x

    def rtext(self, x_right: int, y: int, s: str, fg: int, bg: int | None = None, bold: bool = False) -> int:
        """Text whose last character sits at x_right. Returns its start x."""
        x = x_right - len(s) + 1
        self.text(x, y, s, fg, bg, bold)
        return x

    def fill(self, x: int, y: int, w: int, h: int, bg: int, ch: str = " ", fg: int = 0) -> None:
        x1 = max(0, x)
        x2 = min(self.w, x + w)
        if x2 <= x1:
            return
        cells = self._c.cells
        blank = [(ch, fg, bg, False)] * (x2 - x1)
        for yy in range(max(0, y), min(self.h, y + h)):
            i = (self.y0 + yy) * self._c.w + self.x0 + x1
            cells[i:i + (x2 - x1)] = blank

    def clear(self) -> None:
        """Wipe to the backdrop (the row gradient if there is one)."""
        cells = self._c.cells
        cw = self._c.w
        w = self.w
        for yy in range(self.h):
            bg = self.rowbg[yy] if self.rowbg else self._c.base
            i = (self.y0 + yy) * cw + self.x0
            cells[i:i + w] = [(" ", 0, bg, False)] * w
