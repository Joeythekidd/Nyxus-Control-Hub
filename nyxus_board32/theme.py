"""Palette: obsidian black + dark-plum glass, crisp white accents.

Colours are plain 0xRRGGBB ints. The four anchors come straight from the
brief; everything else is a tint or shade derived from them so the board
stays inside one family.
"""

from __future__ import annotations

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


RAMP = _build_ramp()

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
