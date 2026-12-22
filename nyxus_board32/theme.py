"""Palette: obsidian black + dark-plum glass, crisp white accents.

Colours are plain 0xRRGGBB ints. The four anchors come straight from the
brief; everything else is a tint or shade derived from them so the board
stays inside one family.

Two contrast modes share that family (env NYXUS_BOARD_CONTRAST):

    standard   the palette as designed for a dense laptop panel
    crisp      the same hues with the quiet tones lifted until small text
               clears WCAG AA (4.5:1) and thin lines clear 3:1. The tv32
               display profile turns it on: at about 69 pixels per inch a
               dim one-pixel stroke is mostly anti-aliasing, and vanishes.

The display profiles themselves (which monitor gets which font size and
Ghostty settings) are at the bottom; bin/nyxus-board-32 applies them.
See docs/DISPLAY-SHARPNESS.md.
"""

from __future__ import annotations

import os
import re

# ── anchors ──────────────────────────────────────────────────────────
OBSIDIAN = 0x030203  # the wall behind everything
GLASS = 0x150613     # dark-plum panel glass
PLUM = 0x630E3C      # edges, rules, the accent
WHITE = 0xFFFFFF     # values that matter


def rgb(c: int) -> tuple[int, int, int]:
    return (c >> 16) & 255, (c >> 8) & 255, c & 255


def mix(a: int, b: int, t: float) -> int:
    """Linear blend from a (t=0) to b (t=1)."""
    if t <= 0:
        return a
    if t >= 1:
        return b
    ar, ag, ab = rgb(a)
    br, bg, bb = rgb(b)
    return (
        (int(ar + (br - ar) * t + 0.5) << 16)
        | (int(ag + (bg - ag) * t + 0.5) << 8)
        | int(ab + (bb - ab) * t + 0.5)
    )


# ── derived ──────────────────────────────────────────────────────────
GLASS_HI = mix(GLASS, PLUM, 0.10)      # top of a panel: catches the light
GLASS_LO = mix(GLASS, OBSIDIAN, 0.42)  # bottom of a panel: falls away
EDGE_HI = PLUM
EDGE_LO = mix(PLUM, OBSIDIAN, 0.50)

INK = 0xEFE6EC      # body text
MUTED = 0xA08C9A    # labels
FAINT = 0x5E4756    # decoration, old news
TRACK = 0x2B0C22    # empty part of a bar
BRIGHT = 0xB5266F   # plum, lit: work in flight
ROSE = 0xFF5C9D     # the one alarm colour: same hue as PLUM, turned up

# Cockpit status colours. Kept soft so they sit on plum glass without
# shouting: they mark state (sandboxed, on the host, alive), never decorate.
EMERALD = 0x4FD6A0  # [JAIL]: the agent is sandboxed
AMBER = 0xE8A84C    # [HOST]: the agent runs on the real desktop
GREEN = 0x7BE28F    # a live agent
RED = 0xFF4D5E      # DEAD: an agent that died holding a ticket
MAGENTA = 0xE04FD0  # LOOP?: an agent that may be spinning
SEL_BG = mix(PLUM, OBSIDIAN, 0.30)     # the keyboard cursor's row
ACTIVE_BG = mix(PLUM, OBSIDIAN, 0.55)  # the project / tab that is open
SHEET_BG = mix(GLASS, OBSIDIAN, 0.25)  # modal sheets



# ── contrast ─────────────────────────────────────────────────────────
CONTRAST_ENV = "NYXUS_BOARD_CONTRAST"
AA_TEXT = 4.5       # WCAG 2 AA, body text
AA_GRAPHIC = 3.0    # WCAG 2 AA, lines and other non-text marks

_CRISP = {
    "PLUM": 0xA63A74,      # edges and rules, lit until a one-pixel line shows
    "EDGE_HI": 0xB5417F,
    "EDGE_LO": 0xA63A74,
    "INK": 0xF8F3F6,
    "MUTED": 0xC9B8C3,
    "FAINT": 0x9F8897,
    "TRACK": 0x3A1230,
    "BRIGHT": 0xD862B0,
    "RED": 0xFF5C6B,
    "MAGENTA": 0xE868D8,
    # SEL_BG and ACTIVE_BG stay as designed: they sit behind text, and
    # lighting them would take away the contrast this mode is for.
}
_STANDARD = {k: globals()[k] for k in _CRISP}
CRISP = False


def luminance(c: int) -> float:
    """WCAG relative luminance, 0 (black) to 1 (white)."""
    r, g, b = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in (n / 255 for n in rgb(c)))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: int, b: int) -> float:
    """WCAG contrast ratio of two colours, 1 to 21."""
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


_legible: dict[tuple, int] = {}


def legible(fg: int, bg: int, ratio: float = AA_TEXT) -> int:
    """fg, moved only as far toward white (or black) as `ratio` on bg needs."""
    key = (fg, bg, ratio)
    out = _legible.get(key)
    if out is None:
        out = fg
        if contrast(fg, bg) < ratio:
            # Away from the background, unless that side has no room left.
            pole = WHITE if luminance(fg) >= luminance(bg) else 0
            if contrast(pole, bg) < ratio:
                pole = 0 if pole else WHITE
            for i in range(1, 33):
                out = mix(fg, pole, i / 32)
                if contrast(out, bg) >= ratio:
                    break
        if len(_legible) > 20000:   # fading text makes new pairs for ever
            _legible.clear()
        _legible[key] = out
    return out


def set_contrast(mode: str | None) -> bool:
    """Switch the palette; returns True for crisp. Anything but "crisp" is standard.

    Call it before the panels are imported: some of them copy colours.
    """
    global CRISP
    CRISP = (mode or "").strip().lower() == "crisp"
    globals().update(_CRISP if CRISP else _STANDARD)
    return CRISP


def pulse(t: float, period: float = 1.6) -> float:
    """0..1..0, smoothly, for the one thing on screen allowed to breathe."""
    import math
    return 0.5 - 0.5 * math.cos(2 * math.pi * (t % period) / period)

# Brightness ramp for the ASCII hero: glass → plum → rose-white → white.
_STOPS = [
    (0.00, mix(GLASS, PLUM, 0.20)),
    (0.30, PLUM),
    (0.58, 0xB24A82),
    (0.82, 0xEAC3D6),
    (1.00, WHITE),
]
_RAMP_N = 96


def _build_ramp() -> list[int]:
    out = []
    for i in range(_RAMP_N):
        v = i / (_RAMP_N - 1)
        for (p0, c0), (p1, c1) in zip(_STOPS, _STOPS[1:]):
            if v <= p1:
                out.append(mix(c0, c1, (v - p0) / (p1 - p0)))
                break
    return out


RAMP = _build_ramp()   # the art keeps the designed ramp in both contrast modes
set_contrast(os.environ.get(CONTRAST_ENV))

# Characters from empty to dense, for shading by brightness.
ASCII_RAMP = " .:-=+*#%@"


def ramp(v: float) -> int:
    """Colour for a brightness in 0..1."""
    if v <= 0:
        return RAMP[0]
    if v >= 1:
        return RAMP[-1]
    return RAMP[int(v * (_RAMP_N - 1) + 0.5)]


def shade(v: float) -> str:
    """ASCII character for a brightness in 0..1."""
    if v <= 0:
        return " "
    if v >= 1:
        return "@"
    return ASCII_RAMP[int(v * 9.999)]


# ── display profiles ─────────────────────────────────────────────────
# Which Ghostty settings make text sharp depends on the pixels it lands on.
# Everything below is pure arithmetic: bin/nyxus-board-32 asks the compositor
# for the monitor, checks the flags against the installed Ghostty, and
# launches with them. Reasons and measurements: docs/DISPLAY-SHARPNESS.md.
PROFILES = ("tv32", "laptop", "4k")
DPI_PROFILE_ENV = "NYXUS_BOARD32_DPI_PROFILE"

# The cockpit gives up its right-hand column under 129 columns, and the
# board refuses to draw under 34 rows. A profile never pushes it there.
FIT_COLS, FIT_ROWS = 129, 35
MIN_FONT = 9
# The launcher's window padding: 14 and 10 points a side.
_PAD_X, _PAD_Y = 2 * 14, 2 * 10
_EM_W, _EM_H = 0.6, 1.32   # cell size of the usual coding fonts, in ems


def pick_profile(mon: dict) -> str:
    """The profile for a monitor as `hyprctl -j monitors` describes it."""
    if re.match(r"(eDP|LVDS|DSI)\b", str(mon.get("name") or ""), re.I):
        return "laptop"
    long, short = sorted((int(mon.get("width") or 0), int(mon.get("height") or 0)), reverse=True)
    return "4k" if long >= 3840 and short >= 2160 else "tv32"


def font_px(pt: float, scale: float = 1.0) -> float:
    """Pixels per em. Ghostty rounds this to a whole number itself."""
    return pt * 96 / 72 * scale


def cell_trim(px: float) -> int:
    """Pixels to take off the line height: a cell becomes twice as high as wide."""
    return -int(px * 0.1 + 1e-6)


def grid(pt: float, w: int, h: int, scale: float = 1.0, trimmed: bool = True) -> tuple[int, int]:
    """About how many (columns, rows) fit a window of w x h logical pixels."""
    px = round(font_px(pt, scale))
    cw = max(1, round(px * _EM_W))
    ch = max(1, round(px * _EM_H) + (cell_trim(px) if trimmed else 0))
    return (int((w * scale - font_px(_PAD_X, scale)) // cw), int((h * scale - font_px(_PAD_Y, scale)) // ch))


def profile_font(profile: str, w: int, h: int, lines: float, scale: float = 1.0) -> int:
    """Whole-point font size for a window of w x h on a monitor `lines` high.

    laptop: the launcher's own size, without its half points.
    tv32, 4k: the size near 14pt per 1080 lines whose em and advance width
    both come out as whole pixels, so every stem meets the same grid.
    """
    if profile == "laptop":
        size = max(MIN_FONT, int(14 * min(1.0, lines / 1080) + 0.5))
    else:
        want = max(float(MIN_FONT), 14 * lines / 1080)

        def off_grid(pt: int) -> tuple:
            px = font_px(pt, scale)
            adv = round(px) * _EM_W
            return round(abs(px - round(px)), 3) > 0.01, round(abs(adv - round(adv)), 3), abs(pt - want)

        size = min(range(max(MIN_FONT, int(want) - 2), int(want) + 3), key=off_grid)
    while size > MIN_FONT:
        cols, rows = grid(size, w, h, scale, profile != "laptop")
        if cols >= FIT_COLS and rows >= FIT_ROWS:
            break
        size -= 1
    return size


def ghostty_options(profile: str, font: float, scale: float = 1.0) -> dict[str, str]:
    """Ghostty settings for a profile, as {key: value}.

    font-thicken is left out on purpose: Ghostty documents it as macOS only
    and it changes no pixel on Linux. font-style and alpha-blending do that
    job here. A font family without a Medium falls back to its regular.
    """
    opts = {
        "font-size": f"{font:g}",
        "background-opacity": "1",
        "background-blur": "false",
        "background-image-opacity": "0",
        "freetype-load-flags": "hinting,no-force-autohint,no-autohint,no-monochrome,light",
    }
    if profile == "laptop":
        return opts
    px = round(font_px(font, scale))
    opts["font-style"] = "Medium"
    opts["alpha-blending"] = "linear"
    opts["adjust-cell-height"] = str(cell_trim(px))
    if profile == "tv32":
        opts["adjust-box-thickness"] = "1"   # one more pixel: 2px rules at this size
    return opts


def profile_contrast(profile: str) -> str:
    return "crisp" if profile == "tv32" else "standard"
