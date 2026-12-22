"""Phase 3: Solid-Black AGY `/swarm`-Inspired Full-Width Control Board TUI (`nyx-board ui`).

Features:
- Solid `#000000` black ground with subtle `#27272a` hairline rules (zero heavy boxes or sidebars)
- One unified full-width stacked layout at EVERY terminal size (80 cols up to 220+ cols)
- Big 3-line `NYXUS SUXYN` ASCII art always shown (>=20 rows) flanked by a cosmic Starlight theme
  (~3 fps, ~0% CPU): a plum/violet ringed planet with an amber-gold ring & orbiting moon on the left,
  a twinkling starfield + crescent planet accent (`✦ · ✧ ◐`) on the right, and subtle shooting stars
  (`·─━✦` / `─━★`) streaking across the starfield track flanking `Model-Agnostic Agent Control Plane`
- 2-line flex status & locks strip (`LIVE=SHIP=GH`, `locks: NO-DELETE · FABLE · SYSTEM`, TTL, clock)
- Auto-fitting full-width `Roster` (2 cols at <85, 3 cols at 85-134, all 5 on ONE crisp row at >=135)
- Content-hugging full-width `Board` (~48% max height, zero dead space, untruncated titles) + 2-line
  word-safe plain-English inline inspector + full-width newest-first `Posts` taking remaining height
- Pinned `dock: bottom` bare `> message…` prompt + hotkey bar (`1 all · 2 board · 3 posts · ...`)

Talks exclusively over the Phase 1 UNIX domain socket via ControlPlaneClient.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    Input,
    Label,
    ListItem,
    ListView,
    Select,
    Static,
    TabbedContent,
    TabPane,
)

from .client import ControlPlaneClient
from .config import BoardConfig, resolve_config
from .errors import BoardError
from .timeutil import format_local_12h, format_remaining, parse_duration_seconds

MIN_ASCII_BANNER_HEIGHT = 20
TIGHT_HEIGHT = 25
SPACIOUS_HEIGHT = 38
ROSTER_3COL_MIN_WIDTH = 85
ROSTER_SINGLE_ROW_WIDTH = 135
MASCOT_WATCHER_MIN_WIDTH = 80
MASCOT_FPS_INTERVAL = 0.35  # ~2.85 fps, negligible CPU

ASCII_BANNER_LINES: tuple[str, ...] = (
    "█▄ █ █   █ ▀▄ ▄▀ █  █ ▄▀▀▀   ▄▀▀▀ █  █ ▀▄ ▄▀ █   █ █▄ █",
    "█ ▀█  ▀▄▀    █   █  █  ▀▀▄    ▀▀▄ █  █   █    ▀▄▀  █ ▀█",
    "█  █   █   ▄▀ ▀▄  ▀▀  ▀▀▀    ▀▀▀   ▀▀  ▄▀ ▀▄   █   █  █",
)

BANNER_SUBTITLE = "Model-Agnostic Agent Control Plane"
COMPACT_BANNER_TEXT = "N Y X U S   S U X Y N  ·  Agent Control Plane"

# 6 perimeter moon orbit slots around the 7x3 ringed planet (never overlap orb or ring!)
_PLANET_MOON_ORBIT: tuple[tuple[int, int], ...] = (
    (0, 6),  # upper-right
    (2, 6),  # lower-right
    (2, 5),  # bottom-right
    (2, 0),  # lower-left
    (0, 0),  # upper-left
    (0, 1),  # top-left
)


def _render_banner_with_planet(
    *,
    width: int,
    frame: int,
    active: bool,
    has_alerts: bool,
) -> str:
    """Render 3-line NYXUS SUXYN art flanked by a plum/violet ringed planet (left) & starlight crescent (right)."""
    if width < MASCOT_WATCHER_MIN_WIDTH:
        return "\n".join(f"[bold #f4f4f5]{line}[/]" for line in ASCII_BANNER_LINES)

    gap = "    " if width >= 96 else "  "

    # Left 7x3 pixel/Unicode ringed planet: deep plum/violet-indigo orb + tilted amber-gold/silver ring
    # Cols: 0 1 2 3 4 5 6
    # Row0: . . ▄ █ ▄ ╱ .
    # Row1: ─ ━ █ █ █ ━ ─
    # Row2: . ╱ ▀ █ ▀ . .
    grid: list[list[str]] = [
        [" ", " ", "[#a78bfa]▄[/]", "[#7c3aed]█[/]", "[#a78bfa]▄[/]", "[#fbbf24]╱[/]", " "],
        [
            "[#d4d4d8]─[/]",
            "[#fbbf24]━[/]",
            "[#7c3aed]█[/]",
            "[#6d28d9]█[/]",
            "[#7c3aed]█[/]",
            "[#fbbf24]━[/]",
            "[#d4d4d8]─[/]",
        ],
        [" ", "[#fbbf24]╱[/]", "[#5b21b6]▀[/]", "[#4c1d95]█[/]", "[#5b21b6]▀[/]", " ", " "],
    ]

    # Tiny orbiting moon dot cycling smoothly around the ringed planet when active (soft rest when idle)
    if active:
        mr, mc = _PLANET_MOON_ORBIT[(frame // 2) % len(_PLANET_MOON_ORBIT)]
        moon_col = "#fbbf24" if has_alerts else ("#e0e7ff" if frame % 2 == 0 else "#a5b4fc")
        moon_glyph = "•" if frame % 2 == 0 else "◦"
        grid[mr][mc] = f"[bold {moon_col}]{moon_glyph}[/]"
    else:
        grid[0][6] = "[#52525b]·[/]"

    planet_lines = tuple("".join(row) for row in grid)

    # Right 7x3 subtle twinkling starfield + tiny crescent/distant planet accent (`✦ · ✧ ◐`)
    tw = (frame // 3) % 4
    c_a = "#a5b4fc" if tw == 0 else "#3f3f46"
    c_b = "#d4d4d8" if tw == 1 else "#52525b"
    c_c = "#a5b4fc" if tw == 2 else "#3f3f46"
    c_d = "#d4d4d8" if tw == 3 else "#52525b"
    crescent_col = "#fbbf24" if has_alerts else ("#c4b5fd" if active else "#71717a")
    star_lines = (
        f" [{c_a}]✦[/] [#27272a]·[/] [{c_b}]✧[/] ",
        f"[#27272a]·[/]  [{crescent_col}]◐[/]  [#27272a]·[/]",
        f" [{c_d}]✧[/] [#27272a]·[/] [{c_c}]✦[/] ",
    )

    out_lines: list[str] = []
    for p_line, b_line, r_line in zip(planet_lines, ASCII_BANNER_LINES, star_lines):
        out_lines.append(f"{p_line}{gap}[bold #f4f4f5]{b_line}[/]{gap}{r_line}")
    return "\n".join(out_lines)


def _render_shooting_star_track(
    *,
    inner_width: int,
    frame: int,
    active: bool,
    has_alerts: bool,
) -> str:
    """Render subtle 1-line subtitle flanked by twinkling starfield & streaking shooting stars (`·─━✦` / `━★`)."""
    wing_w = min(22, (inner_width - len(BANNER_SUBTITLE) - 4) // 2)
    if wing_w < 5:
        return f"[#71717a]{BANNER_SUBTITLE}[/]"

    # Quiet twinkling base starfield across both wings
    left_cells: list[str] = [" "] * wing_w
    right_cells: list[str] = [" "] * wing_w
    twinkle = (frame // 4) % 3
    for idx, pos in enumerate(range(1, wing_w - 1, 5)):
        if idx % 2 == 0:
            left_cells[pos] = "[#27272a]·[/]"
            right_cells[wing_w - 1 - pos] = "[#27272a]·[/]"
        else:
            glyph = "✧" if (idx + twinkle) % 2 == 0 else "✦"
            col = "#52525b" if twinkle == (idx % 3) else "#3f3f46"
            left_cells[pos] = f"[{col}]{glyph}[/]"
            right_cells[wing_w - 1 - pos] = f"[{col}]{glyph}[/]"

    def _stamp_streak(cells: list[str], head_pos: int, head_glyph: str, head_col: str, streak_col: str) -> None:
        # 4-cell shooting star: · (tail-3), ─ (tail-2), ━ (tail-1), ✦/★ (head)
        parts = (
            (head_pos - 3, "[#3f3f46]·[/]"),
            (head_pos - 2, "[#6366f1]─[/]"),
            (head_pos - 1, f"[{streak_col}]━[/]"),
            (head_pos, f"[bold {head_col}]{head_glyph}[/]"),
        )
        for p, markup in parts:
            if 0 <= p < len(cells):
                cells[p] = markup

    # Active cadence: shooting star streaks across left wing, brief calm pause, then across right wing
    # Idle cadence: gentle slow starfield twinkle with a rare quiet streak every ~44 frames
    travel = wing_w + 3
    if active:
        pause = 4
        half = travel + pause
        phase = frame % (half * 2)
        if phase < travel:
            # Start visibly on-track at frame 0 (head_pos = phase + 3, wrapping cleanly)
            head_pos = (phase + 3) if (phase + 3) < travel else (phase + 3 - travel)
            streak_col = "#fbbf24" if has_alerts else "#a5b4fc"
            _stamp_streak(left_cells, head_pos, "✦", "#f4f4f5", streak_col)
        elif half <= phase < half + travel:
            head_pos = phase - half
            streak_col = "#fbbf24" if has_alerts else "#eab308"
            _stamp_streak(right_cells, head_pos, "★", "#fbbf24", streak_col)
    else:
        idle_cycle = travel + 28
        phase = frame % idle_cycle
        if 20 <= phase < 20 + travel:
            _stamp_streak(right_cells, phase - 20, "✦", "#a5b4fc", "#6366f1")

    return f"{''.join(left_cells)}  [#71717a]{BANNER_SUBTITLE}[/]  {''.join(right_cells)}"

URGENCY_ORDER: dict[str, int] = {
    "ALERT": 0,
    "HELD": 1,
    "STAGE_2_HEAD": 2,
    "STAGE_1_VERIFY": 3,
    "BUILDING": 4,
    "QUEUED": 5,
    "STAGED": 6,
    "LANDED": 7,
    "SUPERSEDED": 8,
}

STATE_TAGS: dict[str, tuple[str, str]] = {
    "ALERT": ("[ALERT]  ", "#f87171"),
    "HELD": ("[HELD]   ", "#fb923c"),
    "STAGE_2_HEAD": ("[STAGE 2]", "#a5b4fc"),
    "STAGE_1_VERIFY": ("[STAGE 1]", "#fbbf24"),
    "BUILDING": ("[BUILD]  ", "#38bdf8"),
    "QUEUED": ("[QUEUE]  ", "#94a3b8"),
    "STAGED": ("[STAGED] ", "#64748b"),
    "LANDED": ("[DONE]   ", "#4ade80"),
    "SUPERSEDED": ("[CLOSED] ", "#52525b"),
}

_BRACKET_RE = re.compile(r"(\\*)(\[)")


def _esc(text: Any) -> str:
    """Escape every `[` for Rich markup so literal tags like `[ALERT]` never get stripped."""
    return _BRACKET_RE.sub(lambda m: m.group(1) * 2 + r"\[", str(text))


def _short_sha(sha: str | None) -> str:
    return sha[:7] if sha else "none"


def _trunc(text: str, max_len: int) -> str:
    clean = " ".join(str(text or "").split())
    if max_len <= 1:
        return clean[: max(0, max_len)]
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _trunc_words(text: str, max_len: int) -> str:
    """Word-boundary truncation so prose/inspector lines never clip mid-word."""
    clean = " ".join(str(text or "").split())
    if max_len <= 1:
        return clean[: max(0, max_len)]
    if len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1]
    if " " in cut and cut.rfind(" ") >= max(4, max_len // 2):
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-·") + "…"


def _short_12h_clock(iso_ts: str | None) -> str:
    """Compact 12-hour time like '5:25 PM'."""
    full = format_local_12h(iso_ts)
    parts = full.split()
    if len(parts) >= 5:
        hms = parts[3].split(":")
        hm = f"{hms[0]}:{hms[1]}" if len(hms) >= 2 else parts[3]
        return f"{hm} {parts[4]}"
    return full


def _short_ttl(expires_at: str | None) -> str:
    rem = format_remaining(expires_at)
    if rem in {"—", "EXPIRED"}:
        return rem
    parts = rem.split()
    if len(parts) >= 2 and parts[0].endswith("m") and parts[1].endswith("s"):
        return parts[0]
    if len(parts) >= 3 and parts[0].endswith("h"):
        return f"{parts[0]} {parts[1]}"
    return rem


def _compact_model(model: str) -> str:
    """Shorten common model names gracefully for compact 2-line roster tiles."""
    low = model.lower()
    for key, short in (
        ("gemini-4-neon", "neon"),
        ("claude-3-7-sonnet", "sonnet-3.7"),
        ("claude-opus-4-6", "opus-4.6"),
        ("claude-3-5-haiku", "haiku-3.5"),
        ("gemini-2.5-flash", "flash-2.5"),
    ):
        if key in low:
            return short
    return _trunc(model, 12)


def _format_sync_compact(sync: dict[str, Any]) -> tuple[str, str]:
    """Return (plain_text, rich_markup) showing clear 3-way LIVE/SHIP/GH status."""
    if not sync:
        return ("SYNC pending", "[#71717a]SYNC pending[/]")
    live_s = _short_sha(sync.get("live_sha"))
    ship_s = _short_sha(sync.get("ship_sha"))
    rem_s = _short_sha(sync.get("remote_sha"))
    rem_cfg = bool(sync.get("remote_configured", True))

    if sync.get("in_sync"):
        if rem_cfg and live_s == ship_s == rem_s:
            txt = f"LIVE=SHIP=GH {ship_s}"
            return (txt, f"[#4ade80]LIVE=SHIP=GH[/] [#71717a]{ship_s}[/]")
        if not rem_cfg and live_s == ship_s:
            txt = f"LIVE=SHIP {ship_s}"
            return (txt, f"[#4ade80]LIVE=SHIP[/] [#71717a]{ship_s}[/]")
        # Tree-parity sync across distinct SHAs (e.g. live_subdir or scrubbed public mirror)
        txt = f"SYNC OK · ship {ship_s}"
        return (txt, f"[#4ade80]SYNC OK[/] [#52525b]·[/] [#71717a]ship {ship_s}[/]")

    # Highlight the exact diverged leg(s) in red/amber!
    live_ok = sync.get("live_vs_ship") in {"equal", "tree_equal"}
    rem_ok = sync.get("ship_vs_remote") in {"equal", "tree_equal", "no_remote"}
    parts_plain: list[str] = []
    parts_markup: list[str] = []
    if not live_ok:
        parts_plain.append(f"LIVE {live_s}≠SHIP {ship_s}")
        parts_markup.append(f"[#f87171]LIVE {live_s}[/][#fbbf24]≠[/][#71717a]SHIP {ship_s}[/]")
    else:
        parts_plain.append(f"LIVE=SHIP {ship_s}")
        parts_markup.append(f"[#4ade80]LIVE=SHIP[/] [#71717a]{ship_s}[/]")
    if rem_cfg and not rem_ok:
        parts_plain.append(f"GH {rem_s} DRIFT")
        parts_markup.append(f"[#fbbf24]≠ GH {rem_s}[/]")
    return (" ".join(parts_plain), " ".join(parts_markup))


def _format_alert_plain_english(alert: dict[str, Any]) -> tuple[str, str]:
    """Translate any drift/escalation alert into 2 plain-English lines (zero raw JSON)."""
    atype = str(alert.get("alert_type", "ALERT")).upper()
    det = alert.get("details") or {}
    sev = str(alert.get("severity", "warn")).lower()
    opened = _short_12h_clock(alert.get("created_at"))
    head_line = f"{alert['id']} · {atype.replace('_', ' ').title()} ({sev}, {opened})"

    if atype == "UNMERGED_BRANCH":
        br = det.get("branch") or "branch"
        ahead = det.get("ahead_commits", 1)
        sha = _short_sha(det.get("sha"))
        noun = "commit" if ahead == 1 else "commits"
        return (head_line, f"Branch '{br}' is {ahead} {noun} ahead of main ({sha}).")
    if atype == "3WAY_DRIFT":
        live_rel = det.get("live_vs_ship", "unknown")
        rem_rel = det.get("ship_vs_remote", "unknown")
        return (head_line, f"3-way drift: live is {live_rel} vs ship, ship is {rem_rel} vs remote.")
    if atype == "FORGOTTEN_STASH":
        cnt = det.get("count", 1)
        noun = "entry" if cnt == 1 else "entries"
        return (head_line, f"{cnt} forgotten git stash {noun} waiting in repository.")
    if atype == "DIRTY_WORKTREE":
        wt = Path(str(det.get("worktree_path", "worktree"))).name
        cnt = det.get("dirty_count", 1)
        noun = "change" if cnt == 1 else "changes"
        return (head_line, f"Worktree '{wt}' has {cnt} uncommitted {noun}.")
    if atype == "STALE_WORKTREE":
        wt = Path(str(det.get("worktree_path", "worktree"))).name
        return (head_line, f"Merged worktree '{wt}' has no open ticket and can be cleaned up.")
    if atype == "ORPHANED_SCRATCH":
        name = det.get("name") or Path(str(det.get("path", "scratch"))).name
        return (head_line, f"Scratch item '{name}' is not tied to any active task or ticket.")
    if atype == "HEALTH_FAILURE":
        cmd = det.get("command", "health probe")
        code = det.get("exit_code", 1)
        return (head_line, f"Health probe '{cmd}' exited with status {code}.")
    if atype == "STRIKE_ESCALATION":
        tid = det.get("task_id", "task")
        strikes = det.get("strike_count", 2)
        return (head_line, f"Task {tid} hit strike #{strikes} and locked out previous builder.")
    if atype == "STALLED_WORKER":
        agent = det.get("agent_id", "worker")
        tid = det.get("task_id", "task")
        return (head_line, f"Worker '{agent}' on {tid} appears stalled without heartbeat.")

    summary = str(alert.get("summary") or "Open alert requires review.")
    return (head_line, summary)


def _format_details_readable(details: dict[str, Any]) -> str:
    """Render alert details as plain key: value lines (no raw JSON braces)."""
    if not details:
        return "No additional details recorded."
    lines: list[str] = []
    for k, v in details.items():
        label = str(k).replace("_", " ")
        if isinstance(v, list):
            val = ", ".join(str(x) for x in v) if v else "none"
        elif isinstance(v, dict):
            val = ", ".join(f"{sk}={sv}" for sk, sv in v.items()) or "none"
        else:
            val = str(v)
        lines.append(f"  {label}: {val}")
    return "\n".join(lines)


def _style_post_body(body: str, *, task_id: str | None = None, max_len: int = 80) -> str:
    """Format a post body with AGY-style inline accents (@mentions, ✓ done, × alert)."""
    prefix_markup = ""
    rem_budget = max_len
    if task_id:
        tag = f"@{task_id} "
        prefix_markup += f"[#a5b4fc]{_esc(tag)}[/]"
        rem_budget = max(10, rem_budget - len(tag))

    upper = body.upper()
    if "LANDED" in upper or "STAGE 2 HEAD PASS" in upper or "STAGE 1 PASS" in upper:
        badge = "✓ done "
        prefix_markup += f"[#4ade80]{badge}[/]"
        rem_budget = max(10, rem_budget - len(badge))
    elif "FAIL" in upper or "STRIKE" in upper or "PREEMPTED" in upper:
        badge = "× alert "
        prefix_markup += f"[#f87171]{badge}[/]"
        rem_budget = max(10, rem_budget - len(badge))
    elif upper.startswith("[PROPOSAL "):
        badge = "✦ idea "
        prefix_markup += f"[#38bdf8]{badge}[/]"
        rem_budget = max(10, rem_budget - len(badge))

    trimmed = _trunc_words(body, rem_budget)
    if trimmed.startswith("@") and " " in trimmed:
        mention, rest = trimmed.split(" ", 1)
        return f"{prefix_markup}[#a5b4fc]{_esc(mention)}[/] [#e4e4e7]{_esc(rest)}[/]"
    return f"{prefix_markup}[#e4e4e7]{_esc(trimmed)}[/]"


class BoardRowItem(ListItem):
    """Single full-width urgency-ordered board row with dynamic `▸` selection cursor."""

    def __init__(self, *, kind: str, item_id: str, data: dict[str, Any], body_markup: str) -> None:
        self.kind = kind
        self.item_id = item_id
        self.row_data = data
        self._body_markup = body_markup
        self._cursor_active = False
        self._label = Static(f"  {body_markup}", markup=True, classes="row-text")
        super().__init__(self._label)

    def set_cursor(self, active: bool) -> None:
        if self._cursor_active == active:
            return
        self._cursor_active = active
        prefix = "[bold #a5b4fc]▸[/] " if active else "  "
        self._label.update(f"{prefix}{self._body_markup}")


class PostRowItem(ListItem):
    """Single-line AGY-style post row with dynamic `▸` selection cursor."""

    def __init__(self, *, msg: dict[str, Any], body_markup: str) -> None:
        self.msg_data = msg
        self._body_markup = body_markup
        self._cursor_active = False
        self._label = Static(f"  {body_markup}", markup=True, classes="row-text")
        super().__init__(self._label)

    def set_cursor(self, active: bool) -> None:
        if self._cursor_active == active:
            return
        self._cursor_active = active
        prefix = "[bold #a5b4fc]▸[/] " if active else "  "
        self._label.update(f"{prefix}{self._body_markup}")


class OwnerChallengeModal(ModalScreen[tuple[str, str] | None]):
    """Interactive Owner TTY 4-char server challenge confirmation dialog."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, action_label: str, challenge_id: str, expected_code: str) -> None:
        super().__init__()
        self.action_label = action_label
        self.challenge_id = challenge_id
        self.expected_code = expected_code

    def compose(self) -> ComposeResult:
        with Container(classes="modal-box modal-narrow"):
            yield Static("[#fbbf24]Owner TTY Confirmation[/]", classes="modal-title")
            yield Static(
                f"[#71717a]Action:[/] [#f4f4f5]{_esc(self.action_label)}[/]\n"
                f"[#71717a]Code:[/]   [bold #a5b4fc]{_esc(self.expected_code)}[/]\n"
                "[#71717a]Verified via kernel peer credentials + real TTY + single-use daemon challenge[/]"
            )
            yield Input(placeholder=f"Type {self.expected_code} and press Enter", id="challenge-input")
            yield Static("", id="challenge-error", classes="error-line")
            with Horizontal(classes="modal-actions"):
                yield Button("Confirm", id="btn-confirm", classes="btn-accent")
                yield Button("Cancel", id="btn-cancel", classes="btn-quiet")

    def on_mount(self) -> None:
        self.query_one("#challenge-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        typed = self.query_one("#challenge-input", Input).value.strip().upper()
        if typed != self.expected_code:
            self.query_one("#challenge-error", Static).update(
                f"[#f87171]Code mismatch — expected {_esc(self.expected_code)}[/]"
            )
            return
        self.dismiss((self.challenge_id, typed))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-confirm":
            self._submit()
        else:
            self.dismiss(None)

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit()


class TaskDetailModal(ModalScreen[tuple[str, str, dict[str, Any]] | None]):
    """Full inspector for a task, its scoped tickets, and Stage 1 / Stage 2 Rule 10 checks."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, task: dict[str, Any]) -> None:
        super().__init__()
        self.task_data = task

    def compose(self) -> ComposeResult:
        t = self.task_data
        tag_text, tag_color = STATE_TAGS.get(t["state"], (f"[{t['state']}]", "#94a3b8"))
        with Container(classes="modal-box modal-wide"):
            yield Static(
                f"[{tag_color}]{_esc(tag_text.strip())}[/] [bold #f4f4f5]{_esc(t['id'])}[/] "
                f"[#71717a]·[/] [#f4f4f5]{_esc(t['title'])}[/]",
                classes="modal-title",
            )
            with VerticalScroll(classes="modal-scroll"):
                locked_agents = ", ".join(t["locked_out_agents"]) if t["locked_out_agents"] else "none"
                locked_tiers = ", ".join(t["locked_out_tiers"]) if t["locked_out_tiers"] else "none"
                lines = [
                    f"[#71717a]Project:[/] {_esc(t['project_id'])}  [#71717a]Priority:[/] P{t['priority']}  "
                    f"[#71717a]Tier:[/] {_esc(t['effective_min_tier'])}  "
                    f"[#71717a]Specialist:[/] {_esc(t.get('specialist_tag') or 'none')}",
                    f"[#71717a]Cycle:[/] {t['cycle_number']}  [#71717a]Strikes:[/] {t['strike_count']}  "
                    f"[#71717a]Locked Agents:[/] {_esc(locked_agents)}  "
                    f"[#71717a]Locked Tiers:[/] {_esc(locked_tiers)}",
                    f"[#71717a]Updated:[/] {_esc(format_local_12h(t['updated_at']))}",
                    f"[#71717a]Description:[/] {_esc(t.get('description') or '—')}",
                    f"[#71717a]Evidence (Rule 9):[/] {_esc(t.get('reality_evidence') or '—')}",
                ]
                if t.get("target_paths"):
                    lines.append(f"[#71717a]Target Paths:[/] {_esc(', '.join(t['target_paths']))}")
                if t.get("hold_reason"):
                    lines.append(f"[#fb923c]Hold Reason:[/] {_esc(t['hold_reason'])}")
                if t.get("landed_commit_sha"):
                    lines.append(
                        f"[#4ade80]Landed:[/] {_esc(t['landed_commit_sha'][:12])} at "
                        f"{_esc(format_local_12h(t.get('landed_at')))} "
                        f"(live {_short_sha(t.get('sync_live_sha'))}, "
                        f"local {_short_sha(t.get('sync_local_sha'))}, "
                        f"github {_short_sha(t.get('sync_github_sha'))})"
                    )
                if t.get("close_evidence"):
                    lines.append(f"[#71717a]Close Evidence:[/] {_esc(t['close_evidence'])}")

                lines.append("")
                lines.append(f"[#a5b4fc]Tickets ({len(t.get('tickets', []))})[/]")
                if not t.get("tickets"):
                    lines.append("  [#71717a]None issued yet.[/]")
                for tk in t.get("tickets", []):
                    globs = ", ".join(tk["allowed_write_globs"]) if tk["allowed_write_globs"] else "read-only"
                    lines.append(
                        f"  • [#f4f4f5]{_esc(tk['id'])}[/] {_esc(tk['role'])} ({_esc(tk['status'])}) "
                        f"agent={_esc(tk.get('assigned_agent_id') or 'unclaimed')} "
                        f"model={_esc(tk.get('assigned_model') or tk['required_tier'])} "
                        f"sha={_esc((tk.get('commit_sha') or '-')[:12])}"
                    )
                    lines.append(
                        f"    [#71717a]worktree:[/] {_esc(tk['worktree_path'])}  "
                        f"[#71717a]write:[/] {_esc(globs)}"
                    )

                lines.append("")
                lines.append(f"[#a5b4fc]Verifications ({len(t.get('verifications', []))})[/]")
                if not t.get("verifications"):
                    lines.append("  [#71717a]None recorded yet.[/]")
                for v in t.get("verifications", []):
                    vcolor = "#4ade80" if v["verdict"] == "PASS" else "#f87171"
                    lines.append(
                        f"  • [#f4f4f5]{_esc(v['id'])}[/] Stage {v['stage']} [{vcolor}]{v['verdict']}[/] "
                        f"by {_esc(v['verifier_agent_id'])} ({_esc(v['verifier_model'])}) "
                        f"@ {_esc(v['diff_commit_sha'][:12])} · [#71717a]{_esc(format_local_12h(v['created_at']))}[/]"
                    )
                    lines.append(f"    [#d4d4d8]{_esc(v['summary'])}[/]")
                    for chk in v.get("checks", []):
                        lines.append(
                            f"    [#71717a]check:[/] {_esc(chk['command'])} -> exit {chk['exit_code']} "
                            f"[#71717a]{_esc(str(chk.get('output', ''))[:90])}[/]"
                        )

                yield Static("\n".join(lines))

            with Horizontal(classes="modal-actions"):
                if t["state"] == "HELD":
                    yield Button("Owner Unhold", id="btn-owner-unhold", classes="btn-accent")
                yield Button("Close [esc]", id="btn-close", classes="btn-quiet")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-owner-unhold":
            self.dismiss(
                (
                    f"unhold {self.task_data['id']}",
                    "unhold_task",
                    {
                        "task_id": self.task_data["id"],
                        "note": "Owner approved unhold via nyx-board UI",
                        "reset_lockouts": True,
                    },
                )
            )
        else:
            self.dismiss(None)


class AlertDetailModal(ModalScreen[tuple[str, str, dict[str, Any]] | None]):
    """Plain-English alert detail view with live Owner Resolve action."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, alert: dict[str, Any]) -> None:
        super().__init__()
        self.alert = alert

    def compose(self) -> ComposeResult:
        a = self.alert
        head_en, body_en = _format_alert_plain_english(a)
        readable_details = _format_details_readable(a.get("details") or {})
        with Container(classes="modal-box modal-wide"):
            yield Static(
                f"[#f87171]{_esc('[ALERT]')}[/] [bold #f4f4f5]{_esc(head_en)}[/]",
                classes="modal-title",
            )
            with VerticalScroll(classes="modal-scroll"):
                yield Static(
                    f"[#f4f4f5]{_esc(body_en)}[/]\n\n"
                    f"[#71717a]Summary:[/] {_esc(a['summary'])}\n"
                    f"[#71717a]Opened:[/]  {_esc(format_local_12h(a.get('created_at')))}\n\n"
                    f"[#a5b4fc]Details[/]\n[#d4d4d8]{_esc(readable_details)}[/]"
                )
            with Horizontal(classes="modal-actions"):
                yield Button("Resolve Alert (Owner)", id="btn-resolve", classes="btn-accent")
                yield Button("Close [esc]", id="btn-close", classes="btn-quiet")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-resolve":
            self.dismiss(
                (
                    f"resolve alert {self.alert['id']}",
                    "resolve_alert",
                    {"alert_id": self.alert["id"]},
                )
            )
        else:
            self.dismiss(None)


class PostDetailModal(ModalScreen[None]):
    """Full untruncated view of a selected board post."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, msg: dict[str, Any]) -> None:
        super().__init__()
        self.msg = msg

    def compose(self) -> ComposeResult:
        m = self.msg
        author = "coordinator" if m.get("author_role") == "head" else (
            "monitor" if m.get("author_role") == "system" else m["author_id"]
        )
        with Container(classes="modal-box modal-wide"):
            yield Static(
                f"[#a5b4fc]Post #{m['id']}[/] [#f4f4f5]{_esc(author)}[/] "
                f"[#71717a]· {_esc(m['author_id'])} · {_esc(format_local_12h(m.get('created_at')))}[/]",
                classes="modal-title",
            )
            with VerticalScroll(classes="modal-scroll"):
                meta = [
                    f"[#71717a]Role:[/] {_esc(m.get('author_role'))}  "
                    f"[#71717a]Model:[/] {_esc(m.get('model') or '—')}  "
                    f"[#71717a]Channel:[/] {_esc(m.get('channel'))}  "
                    f"[#71717a]Task:[/] {_esc(m.get('task_id') or 'none')}",
                    "",
                    f"[#f4f4f5]{_esc(m['body'])}[/]",
                ]
                yield Static("\n".join(meta))
            with Horizontal(classes="modal-actions"):
                yield Button("Close [esc]", id="btn-close", classes="btn-quiet")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)


class RulesModal(ModalScreen[None]):
    """Interactive House Constitution (12 curated rules) and Model Tier Ladder viewer (`r`)."""

    BINDINGS = [Binding("escape", "close", "Close"), Binding("r", "close", "Close")]

    def __init__(self, rules: list[dict[str, Any]], model_tiers: list[dict[str, Any]]) -> None:
        super().__init__()
        self.rules = rules
        self.model_tiers = model_tiers

    def compose(self) -> ComposeResult:
        with Container(classes="modal-box modal-wide"):
            yield Static("[bold #a5b4fc]House Constitution & Model Tier Ladder[/]", classes="modal-title")
            with TabbedContent():
                with TabPane(f"Rules ({len(self.rules)})", id="tab-rules"):
                    with VerticalScroll(classes="modal-scroll"):
                        rule_lines = []
                        for r in self.rules:
                            tag = "core" if r.get("immutable_core") else r["scope"]
                            enf = r["enforcement"]
                            enf_color = "#f87171" if enf == "hard" else "#fbbf24"
                            rule_lines.append(
                                f"[#71717a]{r['rule_number']:2d}.[/] [{enf_color}]{_esc(f'[{tag}/{enf}]')}[/] "
                                f"[bold #f4f4f5]{_esc(r['title'])}[/]\n    [#a1a1aa]{_esc(r['body'])}[/]\n"
                            )
                        yield Static("\n".join(rule_lines))
                with TabPane(f"Model Tiers ({len(self.model_tiers)})", id="tab-models"):
                    with VerticalScroll(classes="modal-scroll"):
                        tier_lines = [
                            "[#71717a]Ladder:[/] [#38bdf8]fast[/] < [#fbbf24]mid[/] < [#a5b4fc]flagship[/] "
                            "[#71717a](head = signed-in role · specialist = separate lock tag)[/]\n"
                        ]
                        for m in self.model_tiers:
                            tcol = {"fast": "#38bdf8", "mid": "#fbbf24", "flagship": "#a5b4fc"}.get(
                                m["tier"], "#f4f4f5"
                            )
                            tier_lines.append(
                                f"  [{tcol}]{m['tier']:8s}[/]  [#71717a]prio {m['priority']:3d}[/]  "
                                f"[#f4f4f5]{_esc(m['pattern']):18s}[/]  [#71717a]{_esc(m.get('notes') or '')}[/]"
                            )
                        yield Static("\n".join(tier_lines))
            with Horizontal(classes="modal-actions"):
                yield Button("Close [esc]", id="btn-close", classes="btn-quiet")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)


class ProjectPickerModal(ModalScreen[str | None]):
    """Modal project switcher (`p`)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, projects: list[dict[str, Any]], current_id: str | None) -> None:
        super().__init__()
        self.projects = projects
        self.current_id = current_id

    def compose(self) -> ComposeResult:
        with Container(classes="modal-box modal-narrow"):
            yield Static("[bold #a5b4fc]Switch Project[/]", classes="modal-title")
            with VerticalScroll(classes="modal-scroll"):
                for p in self.projects:
                    head = p.get("active_head")
                    head_lbl = f"coordinator {head['agent_id']}" if head else "no coordinator"
                    marker = "● " if p["id"] == self.current_id else "  "
                    yield Button(
                        f"{marker}{p['id']} — {p['name']} ({head_lbl})",
                        id=f"pick-proj-{p['id']}",
                        classes="picker-btn btn-accent" if p["id"] == self.current_id else "picker-btn btn-quiet",
                    )
            with Horizontal(classes="modal-actions"):
                yield Button("Cancel [esc]", id="btn-cancel", classes="btn-quiet")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("pick-proj-"):
            self.dismiss(bid[len("pick-proj-") :])
        else:
            self.dismiss(None)


def _proposal_card_markup(pr: dict[str, Any]) -> str:
    """Format a proposal card for IdeasModal / OwnerApprovalModal (zero raw JSON)."""
    is_vetted = pr["status"] == "HEAD_REVIEWED"
    st_col = "#fbbf24" if is_vetted else "#38bdf8"
    st_lbl = "[HEAD VETTED]" if is_vetted else "[NEW]"
    imp_col = {"high": "#f87171", "med": "#fbbf24", "low": "#94a3b8"}.get(pr.get("impact", "med"), "#94a3b8")
    area_s = f" · {_esc(pr['area'])}" if pr.get("area") else ""
    rel_s = f" · ref {_esc(pr['related_task_id'])}" if pr.get("related_task_id") else ""
    lines = [
        f"[{st_col}]{_esc(st_lbl)}[/] [#f4f4f5]{_esc(pr['id'])}[/] "
        f"[{imp_col}]{_esc(pr.get('impact', 'med'))}[/][#71717a]{area_s}{rel_s}[/]  "
        f"[bold #f4f4f5]{_esc(pr['title'])}[/]",
        f"[#71717a]by {_esc(pr['author_agent'])} ({_esc(pr['author_model'])}) · "
        f"{_esc(format_local_12h(pr['created_at']))}[/]",
        f"[#d4d4d8]{_esc(pr['rationale'])}[/]",
    ]
    if pr.get("head_note"):
        rec = pr.get("head_recommendation") or "reviewed"
        rec_col = "#4ade80" if rec == "bring_to_owner" else ("#fbbf24" if rec == "defer" else "#f87171")
        lines.append(
            f"[{rec_col}]Head ({_esc(rec)}):[/] [#e4e4e7]{_esc(pr['head_note'])}[/]"
        )
    return "\n".join(lines)


class IdeasModal(ModalScreen[tuple[str, str, dict[str, Any]] | None]):
    """Agent Recommendations / Proposals Inbox (`i`) — Owner Approve -> QUEUED, Defer, or Dismiss."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, *, project_id: str, proposals: list[dict[str, Any]]) -> None:
        super().__init__()
        self.project_id = project_id
        self.proposals = proposals

    def compose(self) -> ComposeResult:
        with Container(classes="modal-box modal-wide"):
            yield Static(
                f"[#a5b4fc]Agent Ideas & Proposals Inbox[/] [#71717a]· {_esc(self.project_id)} · "
                f"{len(self.proposals)} open[/]",
                classes="modal-title",
            )
            if self.proposals:
                with Horizontal(classes="ideas-defaults-row"):
                    yield Static("[#71717a]On Approve -> Priority:[/]", classes="ideas-opt-lbl")
                    yield Select(
                        [("P1 (urgent)", "P1"), ("P2 (normal)", "P2"), ("P3 (low)", "P3")],
                        value="P2",
                        id="idea-priority",
                        classes="ideas-opt-select",
                    )
                    yield Static("[#71717a]Tier:[/]", classes="ideas-opt-lbl")
                    yield Select(
                        [("fast", "fast"), ("mid", "mid"), ("flagship", "flagship")],
                        value="mid",
                        id="idea-tier",
                        classes="ideas-opt-select",
                    )
            with VerticalScroll(classes="modal-scroll"):
                if not self.proposals:
                    yield Static(
                        "[#71717a]No open agent proposals right now. Builders & verifiers can submit ideas "
                        "via `nyx-board propose` or MCP `board_propose` without leaving ticket scope.[/]"
                    )
                for idx, pr in enumerate(self.proposals):
                    with Vertical(classes="queue-row"):
                        yield Static(_proposal_card_markup(pr), classes="queue-info")
                        with Horizontal(classes="proposal-actions"):
                            yield Button("Approve -> Queue", id=f"idea-approve-{idx}", classes="btn-accent")
                            yield Button("Defer", id=f"idea-defer-{idx}", classes="btn-quiet")
                            yield Button("Dismiss", id=f"idea-dismiss-{idx}", classes="btn-danger")
            with Horizontal(classes="modal-actions"):
                yield Button("Close [esc]", id="btn-close", classes="btn-quiet")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "btn-close":
            self.dismiss(None)
            return

        prio = "P2"
        tier = "mid"
        if self.proposals:
            prio = str(self.query_one("#idea-priority", Select).value)
            tier = str(self.query_one("#idea-tier", Select).value)

        if bid.startswith("idea-approve-"):
            pr = self.proposals[int(bid[len("idea-approve-") :])]
            self.dismiss(
                (
                    f"approve proposal {pr['id']} -> QUEUED ({prio} {tier})",
                    "decide_proposal",
                    {
                        "proposal_id": pr["id"],
                        "decision": "approve",
                        "owner_note": "Approved via nyx-board UI Ideas inbox",
                        "priority": prio,
                        "model_tier": tier,
                    },
                )
            )
        elif bid.startswith("idea-defer-"):
            pr = self.proposals[int(bid[len("idea-defer-") :])]
            self.dismiss(
                (
                    f"defer proposal {pr['id']}",
                    "decide_proposal",
                    {
                        "proposal_id": pr["id"],
                        "decision": "defer",
                        "owner_note": "Deferred via nyx-board UI",
                    },
                )
            )
        elif bid.startswith("idea-dismiss-"):
            pr = self.proposals[int(bid[len("idea-dismiss-") :])]
            self.dismiss(
                (
                    f"dismiss proposal {pr['id']}",
                    "decide_proposal",
                    {
                        "proposal_id": pr["id"],
                        "decision": "dismiss",
                        "owner_note": "Dismissed via nyx-board UI",
                    },
                )
            )


class OwnerApprovalModal(ModalScreen[tuple[str, str, dict[str, Any]] | None]):
    """Interactive Owner Approval & Unlock Queue (`a`) backed by daemon Owner TTY challenge."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(
        self,
        *,
        project_id: str,
        tokens: list[dict[str, Any]],
        held_tasks: list[dict[str, Any]],
        open_alerts: list[dict[str, Any]],
        root_scripts: list[dict[str, Any]],
        reviewed_proposals: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.project_id = project_id
        self.tokens = tokens
        self.held_tasks = held_tasks
        self.open_alerts = open_alerts
        self.root_scripts = root_scripts
        self.reviewed_proposals = list(reviewed_proposals or [])

    def compose(self) -> ComposeResult:
        with Container(classes="modal-box modal-wide"):
            yield Static(
                f"[#a5b4fc]Owner Approval & Unlock Queue[/] [#71717a]· {_esc(self.project_id)}[/]",
                classes="modal-title",
            )
            with TabbedContent():
                with TabPane("Mint Token", id="tab-mint"):
                    with VerticalScroll(classes="modal-scroll"):
                        yield Label("Action type", classes="field-lbl")
                        yield Select(
                            [
                                ("unlock_path — Unlock a locked path/zone", "unlock_path"),
                                ("approve_delete — Approve file/branch deletion (Rule 5)", "approve_delete"),
                                ("waive_stage1_3party — Waive 3-party gate (trivial docs)", "waive_stage1_3party"),
                                ("reassign_specialist — Reassign specialist tag", "reassign_specialist"),
                                ("approve_system — Approve SYSTEM flagship change", "approve_system"),
                            ],
                            value="unlock_path",
                            id="mint-action",
                        )
                        yield Label("Target pattern(s) (comma-separated globs, paths, or ZONE:FABLE)", classes="field-lbl")
                        yield Input(placeholder="theme/bar.qml or ZONE:FABLE", id="mint-targets")
                        yield Label("Task ID (optional, binds token to 1 task)", classes="field-lbl")
                        yield Input(placeholder="T-0001", id="mint-task")
                        yield Label("TTL", classes="field-lbl")
                        yield Input(value="30m", id="mint-ttl")
                        yield Label("Reason (required)", classes="field-lbl")
                        yield Input(placeholder="Reason for unlock or approval", id="mint-reason")
                        yield Checkbox("Single-use token (bound to 1 ticket)", value=True, id="mint-single")
                        yield Static("", id="mint-error", classes="error-line")
                        yield Button("Mint Owner Unlock Token", id="btn-mint-submit", classes="btn-accent")

                with TabPane(f"Tokens ({len(self.tokens)})", id="tab-tokens"):
                    with VerticalScroll(classes="modal-scroll"):
                        if not self.tokens:
                            yield Static("[#71717a]No active unlock tokens.[/]")
                        for idx, tok in enumerate(self.tokens):
                            targets_s = ", ".join(tok["target_patterns"]) or "any"
                            with Horizontal(classes="queue-row"):
                                yield Static(
                                    f"[#f4f4f5]{_esc(tok['token'][:14])}…[/] [#38bdf8]{_esc(tok['action_type'])}[/] "
                                    f"task={_esc(tok.get('task_id') or 'any')} targets={_esc(targets_s)}\n"
                                    f"[#71717a]expires {_esc(format_local_12h(tok['expires_at']))} · {_esc(tok['reason'])}[/]",
                                    classes="queue-info",
                                )
                                yield Button("Revoke", id=f"rev-tok-{idx}", classes="btn-danger")

                with TabPane(
                    f"Held & Alerts ({len(self.held_tasks) + len(self.open_alerts)})",
                    id="tab-held-alerts",
                ):
                    with VerticalScroll(classes="modal-scroll"):
                        if not self.held_tasks and not self.open_alerts:
                            yield Static("[#4ade80]All clear — no held tasks or open alerts.[/]")
                        for idx, t in enumerate(self.held_tasks):
                            with Horizontal(classes="queue-row"):
                                yield Static(
                                    f"[#fb923c]{_esc('[HELD]')}[/] [#f4f4f5]{_esc(t['id'])}[/] {_esc(t['title'])}\n"
                                    f"[#71717a]{_esc(t.get('hold_reason') or 'Held')}[/]",
                                    classes="queue-info",
                                )
                                yield Button("Owner Unhold", id=f"unhold-t-{idx}", classes="btn-accent")
                        for idx, a in enumerate(self.open_alerts):
                            head_en, body_en = _format_alert_plain_english(a)
                            with Horizontal(classes="queue-row"):
                                yield Static(
                                    f"[#f87171]{_esc('[ALERT]')}[/] [#f4f4f5]{_esc(head_en)}[/]\n"
                                    f"[#71717a]{_esc(body_en)}[/]",
                                    classes="queue-info",
                                )
                                yield Button("Resolve", id=f"resolve-a-{idx}", classes="btn-accent")

                with TabPane(f"Proposals ({len(self.reviewed_proposals)})", id="tab-proposals"):
                    with VerticalScroll(classes="modal-scroll"):
                        if not self.reviewed_proposals:
                            yield Static(
                                "[#71717a]No Head-reviewed proposals waiting for Owner decision. Press `i` to inspect all ideas.[/]"
                            )
                        for idx, pr in enumerate(self.reviewed_proposals):
                            with Vertical(classes="queue-row"):
                                yield Static(_proposal_card_markup(pr), classes="queue-info")
                                with Horizontal(classes="proposal-actions"):
                                    yield Button("Approve -> Queue", id=f"approve-prp-{idx}", classes="btn-accent")
                                    yield Button("Defer", id=f"defer-prp-{idx}", classes="btn-quiet")
                                    yield Button("Dismiss", id=f"dismiss-prp-{idx}", classes="btn-danger")

                with TabPane(f"Root Scripts ({len(self.root_scripts)})", id="tab-root"):
                    with VerticalScroll(classes="modal-scroll"):
                        if not self.root_scripts:
                            yield Static("[#71717a]No staged Rule 7 root scripts.[/]")
                        for idx, rs in enumerate(self.root_scripts):
                            with Horizontal(classes="queue-row"):
                                yield Static(
                                    f"[#f4f4f5]{_esc(rs['id'])}[/] ({_esc(rs['status'])}) {_esc(rs['summary'])}\n"
                                    f"[#71717a]path: {_esc(rs['script_path'])} · sha256: {_esc(rs['sha256'][:16])}…[/]",
                                    classes="queue-info",
                                )
                                if rs["status"] == "STAGED":
                                    yield Button("Approve", id=f"approve-rs-{idx}", classes="btn-accent")
                                    yield Button("Reject", id=f"reject-rs-{idx}", classes="btn-danger")

            with Horizontal(classes="modal-actions"):
                yield Button("Close [esc]", id="btn-close", classes="btn-quiet")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "btn-close":
            self.dismiss(None)
            return

        if bid == "btn-mint-submit":
            action_type = str(self.query_one("#mint-action", Select).value)
            raw_targets = self.query_one("#mint-targets", Input).value.strip()
            targets = [p.strip() for p in raw_targets.split(",") if p.strip()]
            task_id = self.query_one("#mint-task", Input).value.strip() or None
            raw_ttl = self.query_one("#mint-ttl", Input).value.strip() or "30m"
            reason = self.query_one("#mint-reason", Input).value.strip()
            single_use = bool(self.query_one("#mint-single", Checkbox).value)

            err_box = self.query_one("#mint-error", Static)
            if not reason:
                err_box.update("[#f87171]Reason is required.[/]")
                return
            if action_type in {"unlock_path", "approve_delete", "approve_system"} and not targets:
                err_box.update(f"[#f87171]At least one target pattern is required for {action_type}.[/]")
                return
            try:
                ttl_sec = parse_duration_seconds(raw_ttl)
            except BoardError as exc:
                err_box.update(f"[#f87171]{_esc(exc.message)}[/]")
                return

            self.dismiss(
                (
                    f"mint {action_type} token",
                    "mint_unlock_token",
                    {
                        "project_id": self.project_id,
                        "action_type": action_type,
                        "target_patterns": targets,
                        "task_id": task_id,
                        "reason": reason,
                        "ttl_seconds": ttl_sec,
                        "single_use": single_use,
                    },
                )
            )
            return

        if bid.startswith("rev-tok-"):
            tok = self.tokens[int(bid[len("rev-tok-") :])]
            self.dismiss(
                (
                    f"revoke token {tok['token'][:12]}…",
                    "revoke_unlock_token",
                    {"token": tok["token"], "reason": "Revoked via nyx-board UI"},
                )
            )
        elif bid.startswith("unhold-t-"):
            t = self.held_tasks[int(bid[len("unhold-t-") :])]
            self.dismiss(
                (
                    f"unhold {t['id']}",
                    "unhold_task",
                    {"task_id": t["id"], "note": "Owner unheld via nyx-board UI", "reset_lockouts": True},
                )
            )
        elif bid.startswith("resolve-a-"):
            a = self.open_alerts[int(bid[len("resolve-a-") :])]
            self.dismiss(
                (
                    f"resolve alert {a['id']}",
                    "resolve_alert",
                    {"alert_id": a["id"]},
                )
            )
        elif bid.startswith("approve-prp-"):
            pr = self.reviewed_proposals[int(bid[len("approve-prp-") :])]
            self.dismiss(
                (
                    f"approve proposal {pr['id']} -> QUEUED",
                    "decide_proposal",
                    {
                        "proposal_id": pr["id"],
                        "decision": "approve",
                        "owner_note": "Approved via nyx-board UI Owner Queue",
                        "priority": "P2",
                        "model_tier": "mid",
                    },
                )
            )
        elif bid.startswith("defer-prp-"):
            pr = self.reviewed_proposals[int(bid[len("defer-prp-") :])]
            self.dismiss(
                (
                    f"defer proposal {pr['id']}",
                    "decide_proposal",
                    {
                        "proposal_id": pr["id"],
                        "decision": "defer",
                        "owner_note": "Deferred via nyx-board UI Owner Queue",
                    },
                )
            )
        elif bid.startswith("dismiss-prp-"):
            pr = self.reviewed_proposals[int(bid[len("dismiss-prp-") :])]
            self.dismiss(
                (
                    f"dismiss proposal {pr['id']}",
                    "decide_proposal",
                    {
                        "proposal_id": pr["id"],
                        "decision": "dismiss",
                        "owner_note": "Dismissed via nyx-board UI Owner Queue",
                    },
                )
            )
        elif bid.startswith("approve-rs-"):
            rs = self.root_scripts[int(bid[len("approve-rs-") :])]
            self.dismiss(
                (
                    f"approve root script {rs['id']}",
                    "decide_root_script",
                    {"script_id": rs["id"], "decision": "APPROVED", "note": "Approved via nyx-board UI"},
                )
            )
        elif bid.startswith("reject-rs-"):
            rs = self.root_scripts[int(bid[len("reject-rs-") :])]
            self.dismiss(
                (
                    f"reject root script {rs['id']}",
                    "decide_root_script",
                    {"script_id": rs["id"], "decision": "REJECTED", "note": "Rejected via nyx-board UI"},
                )
            )


class NyxusBoardApp(App[None]):
    """Solid-black AGY `/swarm`-style control board with crisp focus, full roster, newest-first Posts & lock clarity."""

    TITLE = "NYXUS SUXYN"

    CSS = """
    Screen {
        background: #000000;
        color: #f4f4f5;
    }

    * {
        scrollbar-size: 1 1;
        scrollbar-color: #27272a #000000;
        scrollbar-color-hover: #3f3f46 #000000;
        scrollbar-color-active: #52525b #000000;
        scrollbar-background: #000000;
        scrollbar-background-hover: #000000;
        scrollbar-background-active: #000000;
        scrollbar-corner-color: #000000;
    }

    /* Pinned Top Masthead: ALWAYS big 3-line ASCII art + cosmic mascots (>=20 rows) */
    #masthead {
        dock: top;
        border-bottom: solid #27272a;
        background: #000000;
    }

    #masthead.banner-spacious {
        height: 9;
        padding: 1 2 0 2;
    }

    #masthead.banner-standard {
        height: 8;
        padding: 1 2 0 2;
    }

    #masthead.banner-tight {
        height: 7;
        padding: 0 1;
    }

    #masthead.banner-spacious #banner-compact,
    #masthead.banner-standard #banner-compact,
    #masthead.banner-tight #banner-compact {
        display: none;
    }

    #masthead.banner-micro {
        height: 4;
        padding: 0 1;
    }

    #masthead.banner-micro #banner-art,
    #masthead.banner-micro #banner-sub {
        display: none;
    }

    #banner-art {
        height: 3;
        content-align: center middle;
        text-align: center;
        color: #f4f4f5;
        background: #000000;
    }

    #banner-sub {
        height: 1;
        content-align: center middle;
        text-align: center;
        color: #71717a;
        background: #000000;
    }

    #masthead.banner-spacious #banner-sub {
        margin-bottom: 1;
    }

    #banner-compact {
        height: 1;
        content-align: center middle;
        text-align: center;
        background: #000000;
    }

    #masthead-status-1, #masthead-status-2 {
        height: 1;
        background: #000000;
    }

    #status-1-left, #status-2-left {
        width: 1fr;
        height: 1;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    #status-1-right, #status-2-right {
        width: auto;
        height: 1;
        text-align: right;
        text-wrap: nowrap;
        padding-left: 1;
        background: #000000;
    }

    /* Pinned Bottom Prompt + Hotkey Bar (NEVER clips at any terminal size) */
    #bottom-dock {
        dock: bottom;
        height: 3;
        padding: 0 2;
        border-top: solid #27272a;
        background: #000000;
    }

    #bottom-dock.density-tight {
        padding: 0 1;
    }

    #feed-prompt-row {
        height: 1;
        background: #000000;
    }

    #feed-chevron {
        width: 2;
        height: 1;
        color: #a5b4fc;
        background: #000000;
    }

    #feed-input {
        width: 1fr;
        height: 1;
        border: none;
        padding: 0;
        background: #000000;
        color: #f4f4f5;
    }

    #feed-input:focus {
        border: none;
        background: #101014;
    }

    #keybind-footer {
        height: 1;
        color: #71717a;
        background: #000000;
        text-wrap: nowrap;
        overflow: hidden;
    }

    /* Unified Full-Width Stacked Workspace (AGY /swarm flow at EVERY width) */
    #workspace {
        height: 1fr;
        width: 100%;
        layout: vertical;
        background: #000000;
    }

    .pane-header {
        height: 1;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    /* Full-Width Auto-Fitting Roster (2 cols <85, 3 cols 85-134, 1 row >=135) */
    #agents-pane {
        width: 100%;
        height: auto;
        padding: 1 2 1 2;
        border-bottom: solid #27272a;
        background: #000000;
    }

    #workspace.density-compact #agents-pane {
        padding: 0 2;
    }

    #workspace.density-tight #agents-pane {
        padding: 0 1;
    }

    #roster-body {
        height: auto;
        background: #000000;
    }

    .roster-row-mini {
        height: 1;
        background: #000000;
    }

    .roster-row-compact {
        height: 2;
        margin-bottom: 0;
        background: #000000;
    }

    .roster-row-compact-spaced {
        height: 2;
        margin-bottom: 1;
        background: #000000;
    }

    .roster-row-tall {
        height: 3;
        margin-bottom: 1;
        background: #000000;
    }

    .roster-row-last {
        margin-bottom: 0;
    }

    .roster-tile-mini {
        width: 1fr;
        height: 1;
        padding: 0 1 0 0;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    .roster-tile-compact {
        width: 1fr;
        height: 2;
        padding: 0 1 0 0;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    .roster-tile-tall {
        width: 1fr;
        height: 3;
        padding: 0 2 0 0;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    /* Full-Width Board Pane — dynamically hugs tasks (~48% max height), zero dead black void */
    #board-pane {
        width: 100%;
        height: auto;
        padding: 1 2 0 2;
        border-bottom: solid #27272a;
        background: #000000;
    }

    #workspace.density-compact #board-pane {
        padding: 0 2;
    }

    #workspace.density-tight #board-pane {
        padding: 0 1;
    }

    #board-list {
        height: auto;
        background: #000000;
        border: none;
        padding: 0;
    }

    #posts-list {
        height: 1fr;
        background: #000000;
        border: none;
        padding: 0;
    }

    #board-list > ListItem, #posts-list > ListItem {
        height: 1;
        padding: 0;
        background: #000000;
        color: #f4f4f5;
    }

    #board-list > ListItem:hover, #posts-list > ListItem:hover {
        background: #101016;
    }

    #board-list > ListItem.--highlight, #posts-list > ListItem.--highlight {
        background: #0e0e14;
    }

    #board-list:focus > ListItem.--highlight, #posts-list:focus > ListItem.--highlight {
        background: #181822;
    }

    .row-text {
        height: 1;
        text-wrap: nowrap;
        overflow: hidden;
    }

    /* 2-Line Plain-English Inline Detail right beneath Board (and Posts when zoomed via `3`) */
    #detail-strip {
        height: 3;
        border-top: solid #27272a;
        background: #000000;
    }

    #posts-detail-strip {
        display: none;
        height: 3;
        border-top: solid #27272a;
        background: #000000;
    }

    #workspace.view-posts #posts-detail-strip {
        display: block;
    }

    #detail-row-1, #posts-detail-row-1 {
        height: 1;
        background: #000000;
    }

    #detail-line-1, #posts-detail-line-1 {
        width: 1fr;
        height: 1;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    #detail-hint-1, #posts-detail-hint-1 {
        width: auto;
        height: 1;
        text-align: right;
        text-wrap: nowrap;
        padding-left: 1;
        color: #52525b;
        background: #000000;
    }

    #detail-line-2, #posts-detail-line-2 {
        height: 1;
        text-wrap: nowrap;
        overflow: hidden;
        background: #000000;
    }

    /* Full-Width Newest-First Posts Pane — takes all remaining vertical height */
    #feed-pane {
        width: 100%;
        height: 1fr;
        padding: 1 2 0 2;
        background: #000000;
    }

    #workspace.density-compact #feed-pane {
        padding: 0 2;
    }

    #workspace.density-tight #feed-pane {
        padding: 0 1;
    }

    /* Quick View-Focus Overrides (`2` Board / `3` Posts) — placed LAST so they always win */
    #workspace.view-board #agents-pane,
    #workspace.view-board #feed-pane {
        display: none;
    }

    #workspace.view-board #board-pane {
        height: 1fr;
        max-height: 100%;
        border-bottom: none;
    }

    #workspace.view-board #board-list {
        height: 1fr;
        max-height: 100%;
    }

    #workspace.view-posts #agents-pane,
    #workspace.view-posts #board-pane {
        display: none;
    }

    #workspace.view-posts #feed-pane {
        height: 1fr;
        max-height: 100%;
        border-bottom: none;
    }

    /* Modals */
    ModalScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.80);
    }

    .modal-box {
        background: #09090d;
        border: solid #27272a;
        padding: 1 2;
        height: auto;
        max-height: 86%;
    }

    .modal-wide {
        width: 88%;
    }

    .modal-narrow {
        width: 64;
    }

    .modal-title {
        height: 1;
        margin-bottom: 1;
    }

    .modal-scroll {
        height: auto;
        max-height: 56%;
        margin-bottom: 1;
    }

    .modal-actions {
        height: 3;
        align-horizontal: right;
    }

    .modal-actions Button {
        margin-left: 1;
    }

    Button.btn-quiet {
        background: #141418;
        color: #d4d4d8;
        border: solid #27272a;
    }

    Button.btn-quiet:hover {
        background: #27272a;
        color: #f4f4f5;
    }

    Button.btn-accent {
        background: #141418;
        color: #a5b4fc;
        border: solid #3f3f46;
    }

    Button.btn-accent:hover {
        background: #27272a;
        color: #c7d2fe;
    }

    Button.btn-danger {
        background: #141418;
        color: #f87171;
        border: solid #3f3f46;
    }

    Button.btn-danger:hover {
        background: #27272a;
    }

    .picker-btn {
        width: 100%;
        margin-bottom: 1;
    }

    .field-lbl {
        color: #71717a;
        margin-top: 1;
    }

    .queue-row {
        height: auto;
        border: solid #27272a;
        padding: 0 1;
        margin-bottom: 1;
        background: #000000;
    }

    .queue-info {
        width: 1fr;
    }

    .ideas-defaults-row {
        height: 3;
        margin-bottom: 1;
        align-vertical: middle;
    }

    .ideas-opt-lbl {
        width: auto;
        padding: 1 1 0 0;
    }

    .ideas-opt-select {
        width: 22;
        margin-right: 2;
    }

    .proposal-actions {
        height: 3;
        margin-top: 1;
        align-horizontal: right;
    }

    .proposal-actions Button {
        margin-left: 1;
    }

    .error-line {
        height: 1;
        color: #f87171;
    }
    """

    BINDINGS = [
        Binding("1", "view_all", "All", show=False),
        Binding("2", "view_board", "Board", show=False),
        Binding("3", "view_posts", "Posts", show=False),
        Binding("tab", "switch_pane", "Switch Pane", priority=True),
        Binding("i", "show_ideas", "Ideas"),
        Binding("r", "show_rules", "Rules"),
        Binding("a", "show_approvals", "Approvals"),
        Binding("s", "run_reconcile", "Sync"),
        Binding("p", "pick_project", "Project"),
        Binding("m", "focus_feed", "Feed"),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("R", "refresh_now", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self,
        *,
        config: BoardConfig | None = None,
        project_id: str | None = None,
        refresh_seconds: float = 2.0,
        client: ControlPlaneClient | None = None,
        animate_mascots: bool = True,
    ) -> None:
        super().__init__()
        self.board_config = config or resolve_config()
        self.client = client or ControlPlaneClient(self.board_config, client_kind="tui")
        self.active_project_id = project_id
        self.refresh_seconds = refresh_seconds
        self.animate_mascots = animate_mascots
        self._projects: list[dict[str, Any]] = []
        self._boot_data: dict[str, Any] | None = None
        self._tasks: list[dict[str, Any]] = []
        self._tickets: list[dict[str, Any]] = []
        self._tokens: list[dict[str, Any]] = []
        self._root_scripts: list[dict[str, Any]] = []
        self._messages: list[dict[str, Any]] = []
        self._task_detail_cache: dict[str, dict[str, Any]] = {}
        self._last_board_sig: str = ""
        self._last_posts_sig: str = ""
        self._selected_key: tuple[str, str] | None = None
        self._active_pane: str = "board"  # "board" or "posts"
        self._view_mode: str = "all"  # "all" | "board" | "posts"
        self._banner_mode: str | None = None  # "spacious" | "standard" | "tight" | "micro"
        self._density_mode: str | None = None  # "spacious" | "compact" | "tight"
        self._cur_width: int = 95
        self._cur_height: int = 30
        self._mascot_frame: int = 0
        self._last_roster_height: int = 6

    def compose(self) -> ComposeResult:
        compact_markup = "[bold #f4f4f5]N Y X U S   S U X Y N[/]  [#52525b]·[/]  [#71717a]Agent Control Plane[/]"
        with Vertical(id="masthead", classes="banner-standard"):
            yield Static("", id="banner-art")
            yield Static("", id="banner-sub")
            yield Static(compact_markup, id="banner-compact")
            with Horizontal(id="masthead-status-1"):
                yield Static("[#71717a]connecting to nyx-board-daemon…[/]", id="status-1-left")
                yield Static("", id="status-1-right")
            with Horizontal(id="masthead-status-2"):
                yield Static("", id="status-2-left")
                yield Static("", id="status-2-right")

        with Vertical(id="bottom-dock"):
            with Horizontal(id="feed-prompt-row"):
                yield Static(">", id="feed-chevron")
                yield Input(
                    placeholder="message…  (enter to post owner note · esc to return to board)",
                    id="feed-input",
                )
            yield Static("", id="keybind-footer")

        with Container(id="workspace", classes="view-all density-compact"):
            with Vertical(id="agents-pane"):
                yield Static("[#a5b4fc]Roster[/]", id="roster-header", classes="pane-header")
                yield VerticalScroll(id="roster-body")

            with Vertical(id="board-pane"):
                yield Static("[bold #a5b4fc]● Board[/]", id="board-header", classes="pane-header")
                yield ListView(id="board-list")
                with Vertical(id="detail-strip"):
                    with Horizontal(id="detail-row-1"):
                        yield Static("[#71717a]Select a row with ↑↓ or click to inspect[/]", id="detail-line-1")
                        yield Static("", id="detail-hint-1")
                    yield Static("", id="detail-line-2")

            with Vertical(id="feed-pane"):
                yield Static("[#71717a]○ Posts[/]", id="feed-header", classes="pane-header")
                yield ListView(id="posts-list")
                with Vertical(id="posts-detail-strip"):
                    with Horizontal(id="posts-detail-row-1"):
                        yield Static("[#71717a]Select a post with ↑↓ or press Enter[/]", id="posts-detail-line-1")
                        yield Static("", id="posts-detail-hint-1")
                    yield Static("", id="posts-detail-line-2")

    def on_mount(self) -> None:
        self._apply_responsive_layout(self.size.width, self.size.height)
        self._render_footer()
        self._render_mascots()
        self.refresh_board(force=True)
        self.query_one("#board-list", ListView).focus()
        self._set_active_pane("board")
        if self.refresh_seconds > 0:
            self.set_interval(self.refresh_seconds, self._tick_refresh)
        if self.animate_mascots:
            self.set_interval(MASCOT_FPS_INTERVAL, self._tick_mascots)

    def _is_swarm_active(self) -> bool:
        if any(tk.get("status") == "ACTIVE" for tk in self._tickets):
            return True
        return any(t.get("state") == "BUILDING" for t in self._tasks)

    def _has_open_alerts(self) -> bool:
        return bool(self._boot_data and (self._boot_data.get("open_alerts") or []))

    def _render_mascots(self) -> None:
        if self._banner_mode == "micro":
            return
        active = self._is_swarm_active()
        has_alerts = self._has_open_alerts()
        inner_w = max(40, self._cur_width - self._hpad())
        self.query_one("#banner-art", Static).update(
            _render_banner_with_planet(
                width=self._cur_width,
                frame=self._mascot_frame,
                active=active,
                has_alerts=has_alerts,
            )
        )
        self.query_one("#banner-sub", Static).update(
            _render_shooting_star_track(
                inner_width=inner_w,
                frame=self._mascot_frame,
                active=active,
                has_alerts=has_alerts,
            )
        )

    def advance_mascot_frame(self) -> None:
        """Advance cosmic ringed planet moon + starlight crescent + shooting stars by 1 tick (~3 fps)."""
        self._mascot_frame = (self._mascot_frame + 1) % 4096
        self._render_mascots()

    def _tick_mascots(self) -> None:
        if len(self.screen_stack) == 1:
            self.advance_mascot_frame()

    def _apply_responsive_layout(self, width: int, height: int) -> None:
        self._cur_width = max(40, width)
        self._cur_height = max(14, height)

        # Big 3-line NYXUS SUXYN art ALWAYS visible at >=20 rows; only collapses to 1 line if <20 rows
        if height < MIN_ASCII_BANNER_HEIGHT:
            want_banner = "micro"
        elif height <= TIGHT_HEIGHT:
            want_banner = "tight"
        elif height >= SPACIOUS_HEIGHT:
            want_banner = "spacious"
        else:
            want_banner = "standard"

        if self._banner_mode != want_banner:
            self._banner_mode = want_banner
            mh = self.query_one("#masthead", Vertical)
            mh.remove_class("banner-spacious", "banner-standard", "banner-tight", "banner-micro")
            mh.add_class(f"banner-{want_banner}")

        if height <= TIGHT_HEIGHT:
            want_density = "tight"
        elif height >= SPACIOUS_HEIGHT:
            want_density = "spacious"
        else:
            want_density = "compact"

        if self._density_mode != want_density:
            self._density_mode = want_density
            ws = self.query_one("#workspace", Container)
            ws.remove_class("density-spacious", "density-compact", "density-tight")
            ws.add_class(f"density-{want_density}")
            self.query_one("#bottom-dock", Vertical).set_class(want_density == "tight", "density-tight")

    def _render_footer(self) -> None:
        def _mode_chip(key: str, label: str, active: bool) -> str:
            if active:
                return f"[bold #a5b4fc]{key}[/] [bold #f4f4f5]{label}[/]"
            return f"[#a5b4fc]{key}[/] [#71717a]{label}[/]"

        narrow_footer = self._cur_width < 92
        chips = " · ".join(
            [
                _mode_chip("1", "all", self._view_mode == "all"),
                _mode_chip("2", "brd" if narrow_footer else "board", self._view_mode == "board"),
                _mode_chip("3", "pst" if narrow_footer else "posts", self._view_mode == "posts"),
            ]
        )
        if narrow_footer:
            txt = (
                f"{chips} · [#a5b4fc]i[/] ideas · [#a5b4fc]r[/] rules · "
                "[#a5b4fc]a[/] appr · [#a5b4fc]s[/] sync · [#a5b4fc]p[/] proj · [#a5b4fc]q[/] quit"
            )
        else:
            txt = (
                f"{chips} · [#a5b4fc]tab[/] · [#a5b4fc]i[/] ideas · [#a5b4fc]r[/] rules · "
                "[#a5b4fc]a[/] approve · [#a5b4fc]s[/] sync · [#a5b4fc]p[/] proj · [#a5b4fc]q[/] quit"
            )
        self.query_one("#keybind-footer", Static).update(txt)

    def _masthead_height(self) -> int:
        return {"spacious": 9, "standard": 8, "tight": 7, "micro": 4}.get(self._banner_mode or "standard", 8)

    def _sync_board_list_height(self, row_count: int | None = None) -> None:
        """Dynamically hug Board list to its rows (up to ~48% of workspace) so detail strip never clips or floats."""
        lv = self.query_one("#board-list", ListView)
        if self._view_mode == "board":
            lv.styles.height = "1fr"
            lv.styles.max_height = None
            return

        count = len(lv.children) if row_count is None else row_count
        ws_h = max(8, self._cur_height - self._masthead_height() - 3)
        rem_h = max(6, ws_h - self._last_roster_height)
        chrome = 6 if self._density_mode == "spacious" else 5  # (top_pad?) + header + 3 detail + border
        min_posts = 2 if self._density_mode == "tight" else (4 if self._density_mode == "compact" else 6)

        if self._density_mode == "tight":
            max_pane_h = max(chrome + 1, rem_h - min_posts)
        else:
            pct_cap = int(ws_h * 0.48)
            max_pane_h = max(chrome + 2, min(rem_h - min_posts, pct_cap))

        max_list_rows = max(1, max_pane_h - chrome)
        lv.styles.height = max(1, min(max(1, count), max_list_rows))
        lv.styles.max_height = max_list_rows

    def _set_view_mode(self, mode: str) -> None:
        if mode not in {"all", "board", "posts"}:
            return
        self._view_mode = mode
        ws = self.query_one("#workspace", Container)
        ws.remove_class("view-all", "view-board", "view-posts")
        ws.add_class(f"view-{mode}")
        self._render_footer()
        if mode == "board":
            self.query_one("#board-list", ListView).focus()
            self._set_active_pane("board")
        elif mode == "posts":
            self.query_one("#posts-list", ListView).focus()
            self._set_active_pane("posts")
        else:
            target = "#posts-list" if self._active_pane == "posts" else "#board-list"
            self.query_one(target, ListView).focus()
            self._set_active_pane(self._active_pane)
        if self._boot_data is not None:
            self._render_board_rows(self._boot_data, self._tasks, self._tickets, force=True)
            self._render_posts(self._messages, force=True)
            self._refresh_cursors_and_pane_headers()
        else:
            self._sync_board_list_height()

    def on_resize(self, event: Any) -> None:
        sz = getattr(event, "size", None) or self.size
        self._apply_responsive_layout(sz.width, sz.height)
        self._render_footer()
        self._render_mascots()
        if self._boot_data is not None:
            self._render_masthead(self._boot_data)
            self._render_roster(self._boot_data, self._tasks, self._tickets)
            self._render_board_rows(self._boot_data, self._tasks, self._tickets, force=True)
            self._render_posts(self._messages, force=True)
            self._refresh_cursors_and_pane_headers()
        else:
            self._sync_board_list_height()

    def _tick_refresh(self) -> None:
        self.refresh_board(force=False)

    def _hpad(self) -> int:
        return 2 if self._density_mode == "tight" else 4

    def _board_pane_width(self) -> int:
        # Reserve 2 cols for scrollbar gutter + margin so scrollbar never touches trailing SHAs
        return max(66, self._cur_width - self._hpad() - 2)

    def _roster_pane_width(self) -> int:
        return max(68, self._cur_width - self._hpad())

    def _sync_cursors(self) -> None:
        board_lv = self.query_one("#board-list", ListView)
        posts_lv = self.query_one("#posts-list", ListView)
        board_active = self._active_pane == "board"
        posts_active = self._active_pane == "posts"

        for idx, item in enumerate(board_lv.children):
            if isinstance(item, BoardRowItem):
                item.set_cursor(board_active and idx == board_lv.index)
        for idx, item in enumerate(posts_lv.children):
            if isinstance(item, PostRowItem):
                item.set_cursor(posts_active and idx == posts_lv.index)

    def _render_pane_headers(self) -> None:
        if self._boot_data is None:
            return
        alerts = self._boot_data.get("open_alerts") or []
        total_t = len(self._tasks)
        done_cnt = sum(1 for t in self._tasks if t["state"] == "LANDED")
        held_cnt = sum(1 for t in self._tasks if t["state"] == "HELD")
        slots = min(total_t, 6) if total_t else 6
        filled = round((done_cnt / total_t) * slots) if total_t else 0
        mini_bar = f"[#4ade80]{'■' * filled}[/][#27272a]{'■' * (slots - filled)}[/]"
        header_bits = [f"{done_cnt} of {total_t} done"]
        if held_cnt:
            header_bits.append(f"[#fb923c]{held_cnt} held[/]")
        if alerts:
            header_bits.append(f"[#f87171]{len(alerts)} alert(s)[/]")

        if self._active_pane == "board":
            b_title = "[bold #a5b4fc]● Board[/]"
        else:
            b_title = "[#71717a]○ Board[/]"
        self.query_one("#board-header", Static).update(
            f"{b_title} [#52525b]·[/] [#71717a]{' · '.join(header_bits)}[/]  {mini_bar}"
        )

        total_m = len(self._messages)
        if self._active_pane == "posts":
            p_title = "[bold #a5b4fc]● Posts[/]"
            p_hint = "newest first"
        else:
            p_title = "[#71717a]○ Posts[/]"
            p_hint = "newest first · tab to focus"
        self.query_one("#feed-header", Static).update(
            f"{p_title} [#52525b]·[/] [#71717a]{total_m} total · {p_hint}[/]"
        )

    def _refresh_cursors_and_pane_headers(self) -> None:
        self._render_pane_headers()
        self._sync_cursors()

    def _set_active_pane(self, pane: str) -> None:
        self._active_pane = pane
        self._refresh_cursors_and_pane_headers()
        if pane == "posts":
            posts_lv = self.query_one("#posts-list", ListView)
            if isinstance(posts_lv.highlighted_child, PostRowItem):
                self._update_detail_for_post(posts_lv.highlighted_child.msg_data)
        else:
            board_lv = self.query_one("#board-list", ListView)
            if isinstance(board_lv.highlighted_child, BoardRowItem):
                self._update_detail_for_board(board_lv.highlighted_child)

    def refresh_board(self, *, force: bool = False) -> None:
        try:
            self._projects = self.client.call("list_projects")
        except BoardError as exc:
            self.query_one("#status-1-left", Static).update(f"[#f87171]daemon error: {_esc(exc.message)}[/]")
            return

        if not self._projects:
            self._boot_data = None
            self._tasks = []
            self._tickets = []
            self._messages = []
            self.query_one("#status-1-left", Static).update(
                "[#71717a]No projects registered — run: nyx-board project create <id> --name <name> --repo <path>[/]"
            )
            self.query_one("#status-1-right", Static).update("")
            self.query_one("#status-2-left", Static).update("")
            self.query_one("#status-2-right", Static).update("")
            return

        project_ids = [p["id"] for p in self._projects]
        if self.active_project_id not in project_ids:
            self.active_project_id = project_ids[0]
            self._last_board_sig = ""
            self._last_posts_sig = ""
            self._selected_key = None
            self._task_detail_cache.clear()

        assert self.active_project_id is not None
        try:
            boot_data = self.client.call("boot", {"project_id": self.active_project_id})
            tasks = self.client.call("list_tasks", {"project_id": self.active_project_id})
            tickets = self.client.call("list_tickets", {"project_id": self.active_project_id})
            messages = self.client.call(
                "list_messages", {"project_id": self.active_project_id, "limit": 40}
            )
            tokens = self.client.call(
                "list_unlock_tokens", {"project_id": self.active_project_id, "active_only": True}
            )
            root_scripts = self.client.call(
                "list_root_scripts", {"project_id": self.active_project_id}
            )
        except BoardError as exc:
            self.notify(f"Refresh error: {exc.message}", severity="error")
            return

        self._boot_data = boot_data
        self._tasks = tasks
        self._tickets = tickets
        self._messages = messages
        self._tokens = tokens
        self._root_scripts = root_scripts
        if force:
            self._task_detail_cache.clear()

        self._render_mascots()
        self._render_masthead(boot_data)
        self._render_roster(boot_data, tasks, tickets)
        self._render_board_rows(boot_data, tasks, tickets, force=force)
        self._render_posts(messages, force=force)
        self._refresh_cursors_and_pane_headers()

    def _render_masthead(self, boot_data: dict[str, Any]) -> None:
        proj = boot_data["project"]
        head = boot_data.get("active_head")
        clock = _short_12h_clock(boot_data.get("server_time_utc"))
        machine = proj.get("target_machine") or "any"
        total_w = max(72, self._cur_width - self._hpad())
        tight_hdr = self._cur_width < 88

        # Status Line 1: Project + 3-Way Sync (left) | coordinator TTL + alerts + 12h clock (right)
        open_alerts_cnt = len(boot_data.get("open_alerts") or [])
        alert_col = "#f87171" if open_alerts_cnt else "#52525b"
        alr_lbl = "alr" if tight_hdr else "alerts"
        if head:
            ttl = _short_ttl(head["expires_at"])
            ttl_col = "#4ade80" if ttl != "EXPIRED" and not ttl.startswith(("0m", "1m", "2m", "3m", "4m")) else "#fbbf24"
            if ttl == "EXPIRED":
                ttl_col = "#f87171"
            coord_lbl = "coord" if tight_hdr else "coordinator"
            r1_plain = f"{coord_lbl} ({ttl}) · {alr_lbl} {open_alerts_cnt} · {clock}"
            r1_markup = (
                f"[#eab308]{coord_lbl}[/] [{ttl_col}]({_esc(ttl)})[/] "
                f"[#52525b]·[/] [#71717a]{alr_lbl}[/] [{alert_col}]{open_alerts_cnt}[/] "
                f"[#52525b]·[/] [#52525b]{_esc(clock)}[/]"
            )
        else:
            coord_lbl = "coord offline" if tight_hdr else "coordinator offline"
            r1_plain = f"{coord_lbl} · {alr_lbl} {open_alerts_cnt} · {clock}"
            r1_markup = (
                f"[#f87171]{coord_lbl}[/] "
                f"[#52525b]·[/] [#71717a]{alr_lbl}[/] [{alert_col}]{open_alerts_cnt}[/] "
                f"[#52525b]·[/] [#52525b]{_esc(clock)}[/]"
            )

        sync_plain, sync_markup = _format_sync_compact(proj.get("last_sync") or {})
        l1_budget = max(22, total_w - len(r1_plain) - 2)
        proj_budget = max(10, l1_budget - len(sync_plain) - 4)
        full_proj = f"{proj['name']} ({machine})"
        if len(full_proj) <= proj_budget:
            proj_label = full_proj
        elif len(proj["name"]) <= proj_budget:
            proj_label = proj["name"]
        else:
            proj_label = _trunc_words(proj["name"], proj_budget)
        l1_markup = f"[bold #a5b4fc]{_esc(proj_label)}[/] [#52525b]·[/] {sync_markup}"

        # Status Line 2: Explicit armed lock badges (always visible at every width!) | unlock/sync meta
        locks = boot_data.get("locks") or []
        zones = sorted({str(l["zone"]).upper() for l in locks})
        lock_parts = ["[#f87171]NO-DELETE[/]"] + [f"[#fbbf24]{_esc(z)}[/]" for z in zones]
        l2_markup = "[#71717a]locks:[/] " + " [#52525b]·[/] ".join(lock_parts)

        open_props = boot_data.get("open_proposals") or []
        ideas_cnt = len(open_props)
        has_vetted = any(p.get("status") == "HEAD_REVIEWED" for p in open_props)
        if ideas_cnt == 0:
            ideas_txt = "[#52525b]ideas 0[/]"
        elif has_vetted:
            ideas_txt = f"[#fbbf24]ideas {ideas_cnt}[/]"
        else:
            ideas_txt = f"[#38bdf8]ideas {ideas_cnt}[/]"

        tok_cnt = len(self._tokens)
        tok_txt = f"[#fbbf24]{tok_cnt} unlock(s)[/]" if tok_cnt else "[#52525b]0 unlocks[/]"
        rec_ts = _short_12h_clock(proj.get("last_reconciled_at")) if proj.get("last_reconciled_at") else "unsynced"
        r2_markup = f"{ideas_txt} [#52525b]·[/] {tok_txt} [#52525b]· synced {_esc(rec_ts)}[/]"

        self.query_one("#status-1-left", Static).update(l1_markup)
        self.query_one("#status-1-right", Static).update(r1_markup)
        self.query_one("#status-2-left", Static).update(l2_markup)
        self.query_one("#status-2-right", Static).update(r2_markup)

    def _render_roster(
        self,
        boot_data: dict[str, Any],
        tasks: list[dict[str, Any]],
        tickets: list[dict[str, Any]],
    ) -> None:
        """Render ALL roster members cleanly (up to 6 visible without scroll in narrow 3x2 compact tiles)."""
        task_by_id = {t["id"]: t for t in tasks}
        proj = boot_data["project"]
        sync = proj.get("last_sync") or {}
        open_alerts = boot_data.get("open_alerts") or []

        members: list[dict[str, str]] = []
        active_cnt = 0
        waiting_cnt = 0
        failed_cnt = 0

        # 1. Coordinator (signed-in Head agent)
        head = boot_data.get("active_head")
        if head:
            active_cnt += 1
            ttl = _short_ttl(head["expires_at"])
            members.append(
                {
                    "name": "coordinator ♛",
                    "name_color": "#eab308",
                    "tier": str(head["model_tier"]),
                    "status": f"● active {ttl}",
                    "status_color": "#4ade80",
                    "model_short": _compact_model(head["model"]),
                    "sub_full": f"{head['model']} ({head['model_tier']})",
                }
            )
        else:
            waiting_cnt += 1
            members.append(
                {
                    "name": "coordinator ♛",
                    "name_color": "#71717a",
                    "tier": "—",
                    "status": "○ offline",
                    "status_color": "#f87171",
                    "model_short": "claim-head",
                    "sub_full": "no active head lease",
                }
            )

        # 2. Monitor (control-plane reconciler & drift watcher)
        if not sync:
            mon_status, mon_col = "○ waiting", "#71717a"
            waiting_cnt += 1
        elif open_alerts:
            mon_status, mon_col = f"● watch {len(open_alerts)} alr", "#fb923c"
            active_cnt += 1
        else:
            mon_status, mon_col = "● SYNC OK", "#4ade80"
            active_cnt += 1
        rec_time = _short_12h_clock(proj.get("last_reconciled_at")) if proj.get("last_reconciled_at") else "idle"
        members.append(
            {
                "name": "monitor",
                "name_color": "#fb923c",
                "tier": "watch",
                "status": mon_status,
                "status_color": mon_col,
                "model_short": rec_time,
                "sub_full": f"reconciler · {rec_time}",
            }
        )

        # 3. Active / Staged / Waiting Builders & Verifiers
        status_rank = {"ACTIVE": 0, "SUBMITTED": 1, "ISSUED": 2, "FAILED": 3}
        seen_agents: set[str] = set()
        worker_palette = ("#38bdf8", "#86efac", "#c084fc", "#fdba74")
        sorted_tks = sorted(
            [tk for tk in tickets if tk["status"] in status_rank],
            key=lambda tk: (status_rank[tk["status"]], tk["created_at"]),
        )
        for idx, tk in enumerate(sorted_tks):
            agent_name = tk.get("assigned_agent_id") or f"unclaimed-{tk['role']}"
            if agent_name in seen_agents:
                continue
            seen_agents.add(agent_name)
            st = tk["status"]
            role = tk["role"]
            tid = tk["task_id"]
            t_obj = task_by_id.get(tid)
            spec = f" [{t_obj['specialist_tag']}]" if t_obj and t_obj.get("specialist_tag") else ""
            if st == "ACTIVE" and role == "builder":
                active_cnt += 1
                s_txt, s_col = f"● work {tid}", "#38bdf8"
            elif st == "ACTIVE" and role == "verifier":
                active_cnt += 1
                s_txt, s_col = f"● verify {tid}", "#a5b4fc"
            elif st == "SUBMITTED":
                waiting_cnt += 1
                s_txt, s_col = f"✓ staged {tid}", "#fbbf24"
            elif st == "ISSUED":
                waiting_cnt += 1
                s_txt, s_col = f"○ wait {tid}", "#71717a"
            else:
                failed_cnt += 1
                s_txt, s_col = f"× fail {tid}", "#f87171"

            model = tk.get("assigned_model") or tk.get("allowed_model") or tk["required_tier"]
            tier = tk.get("assigned_tier") or tk["required_tier"]
            members.append(
                {
                    "name": f"{agent_name}{spec}",
                    "name_color": worker_palette[idx % len(worker_palette)],
                    "tier": str(tier)[:4],
                    "status": s_txt,
                    "status_color": s_col,
                    "model_short": _compact_model(model),
                    "sub_full": f"{model} ({tier})",
                }
            )

        bits = [f"{len(members)} members"]
        if active_cnt:
            bits.append(f"[#4ade80]{active_cnt} active[/]")
        if waiting_cnt:
            bits.append(f"{waiting_cnt} waiting")
        if failed_cnt:
            bits.append(f"[#f87171]{failed_cnt} failed[/]")
        self.query_one("#roster-header", Static).update(
            f"[#a5b4fc]Roster[/] [#52525b]·[/] [#71717a]{', '.join(bits)}[/]"
        )

        # Full-width auto-fitting Roster columns:
        # - < 85 cols: 2 cols (1-line ultra-crisp tiles at <=25 rows, 2-line tiles at >=26 rows)
        # - 85..134 cols: 3 cols (3-line AGY tiles at >=38 rows, 2-line tiles at <38 rows)
        # - >= 135 cols: ALL members on ONE single crisp horizontal row (up to 6 cols, 3-line AGY tiles)
        if self._cur_width >= ROSTER_SINGLE_ROW_WIDTH:
            cols_per_row = min(6, max(5, len(members)))
        elif self._cur_width >= ROSTER_3COL_MIN_WIDTH:
            cols_per_row = 3
        else:
            cols_per_row = 2

        use_mini = self._density_mode == "tight"
        use_tall = (not use_mini) and (self._cur_height >= SPACIOUS_HEIGHT)
        spaced_compact = (not use_mini) and (not use_tall) and (self._cur_height >= 32)
        tile_w = max(16, (self._roster_pane_width() // cols_per_row) - 1)

        body = self.query_one("#roster-body", VerticalScroll)
        body.remove_children()
        chunks = [members[start : start + cols_per_row] for start in range(0, len(members), cols_per_row)]

        for row_idx, chunk in enumerate(chunks):
            row_widgets: list[Static] = []
            for m in chunk:
                if use_mini:
                    # Single-line crisp tile for 80x24: aligned name + status + compact model
                    st_short = m["status"]
                    name_col = 14
                    rem_after_name = max(8, tile_w - name_col - 1)
                    if len(st_short) + 1 + len(m["model_short"]) <= rem_after_name:
                        tail = f"[{m['status_color']}]{_esc(st_short)}[/] [#52525b]{_esc(m['model_short'])}[/]"
                    else:
                        tail = f"[{m['status_color']}]{_esc(_trunc(st_short, rem_after_name))}[/]"
                    line = f"[bold {m['name_color']}]{_esc(_trunc(m['name'], name_col).ljust(name_col))}[/] {tail}"
                    row_widgets.append(Static(line, markup=True, classes="roster-tile-mini"))
                elif use_tall:
                    l1 = f"[bold {m['name_color']}]{_esc(_trunc(m['name'], tile_w))}[/]"
                    l2 = f"[{m['status_color']}]{_esc(_trunc(m['status'], tile_w))}[/]"
                    sub_txt = m["sub_full"]
                    if len(sub_txt) > tile_w:
                        sub_txt = f"{m['model_short']} ({m['tier']})"
                    l3 = f"[#52525b]{_esc(_trunc(sub_txt, tile_w))}[/]"
                    row_widgets.append(Static(f"{l1}\n{l2}\n{l3}", markup=True, classes="roster-tile-tall"))
                else:
                    name_b = max(10, tile_w - len(m["tier"]) - 2)
                    l1 = (
                        f"[bold {m['name_color']}]{_esc(_trunc(m['name'], name_b))}[/] "
                        f"[#52525b]{_esc(m['tier'])}[/]"
                    )
                    st_b = max(10, tile_w - len(m["model_short"]) - 2)
                    l2 = (
                        f"[{m['status_color']}]{_esc(_trunc(m['status'], st_b))}[/] "
                        f"[#52525b]{_esc(m['model_short'])}[/]"
                    )
                    row_widgets.append(Static(f"{l1}\n{l2}", markup=True, classes="roster-tile-compact"))

            tile_cls = "roster-tile-mini" if use_mini else ("roster-tile-tall" if use_tall else "roster-tile-compact")
            while len(row_widgets) < cols_per_row:
                row_widgets.append(Static("", classes=tile_cls))

            if use_mini:
                base_cls = "roster-row-mini"
            elif use_tall:
                base_cls = "roster-row-tall"
            else:
                base_cls = "roster-row-compact-spaced" if spaced_compact else "roster-row-compact"
            row_cls = f"{base_cls} roster-row-last" if row_idx == len(chunks) - 1 else base_cls
            body.mount(Horizontal(*row_widgets, classes=row_cls))

        # Track exact Roster height so Board caps accurately without leaving dead black gaps
        num_rows = max(1, len(chunks))
        row_h = 1 if use_mini else (3 if use_tall else 2)
        gap_h = (num_rows - 1) if (use_tall or spaced_compact) else 0
        pad_v = 2 if self._density_mode == "spacious" else 0
        self._last_roster_height = pad_v + 1 + (num_rows * row_h) + gap_h + 1

    def _format_board_row_body(
        self,
        *,
        kind: str,
        data: dict[str, Any],
        tickets_by_task: dict[str, list[dict[str, Any]]],
    ) -> str:
        # Subtract 2 chars for leading `▸ ` cursor
        width = self._board_pane_width() - 2

        if kind == "alert":
            tag, color = STATE_TAGS["ALERT"]
            aid = str(data["id"]).ljust(8)
            sev = str(data.get("severity", "warn")).lower()[:4].ljust(4)
            _, plain_body = _format_alert_plain_english(data)
            summary = _trunc_words(plain_body, max(16, width - 24))
            return (
                f"[{color}]{_esc(tag)}[/] "
                f"[#d4d4d8]{_esc(aid)}[/] "
                f"[{color}]{_esc(sev)}[/] "
                f"[#f4f4f5]{_esc(summary)}[/]"
            )

        state = data["state"]
        tag, color = STATE_TAGS.get(state, (f"[{state[:7]}]", "#94a3b8"))
        tid = str(data["id"]).ljust(6)
        prio = f"P{data['priority']}"
        show_tier = width >= 74
        tier = str(data["effective_min_tier"])[:4].ljust(4)

        tks = tickets_by_task.get(data["id"], [])
        if data.get("landed_commit_sha"):
            right_meta = f"@{data['landed_commit_sha'][:7]}"
        else:
            active_tk = next((tk for tk in tks if tk["status"] in {"ACTIVE", "SUBMITTED"}), None)
            if active_tk and active_tk.get("commit_sha"):
                right_meta = f"@{active_tk['commit_sha'][:7]}"
            elif active_tk and active_tk.get("assigned_agent_id"):
                max_agent = 18 if width >= 82 else (13 if width >= 70 else 10)
                right_meta = f"@{_trunc(active_tk['assigned_agent_id'], max_agent)}"
            elif data.get("requires_owner_escalation"):
                right_meta = "owner-esc"
            else:
                right_meta = "open" if width >= 80 else "—"

        spec_plain = f" [{data['specialist_tag']}]" if data.get("specialist_tag") else ""
        strike_plain = f" !{data['strike_count']}" if data.get("strike_count") else ""
        extra_plain = spec_plain + strike_plain

        meta_col_len = (2 + 1 + 4) if show_tier else 2
        # Tight fixed column math so every row's right metadata aligns to the exact same column!
        fixed_cols = 9 + 1 + 6 + 1 + meta_col_len + 1 + len(right_meta) + 1 + len(extra_plain)
        title_budget = max(12, width - fixed_cols)
        title_txt = _trunc_words(data["title"], title_budget)
        pad_len = max(1, (width - fixed_cols) - len(title_txt) + 1)
        padding = " " * pad_len

        meta_markup = f"[#52525b]{prio} {_esc(tier)}[/]" if show_tier else f"[#52525b]{prio}[/]"
        extra_markup = f" [#a5b4fc]{_esc(extra_plain.strip())}[/]" if extra_plain else ""
        return (
            f"[{color}]{_esc(tag)}[/] "
            f"[#d4d4d8]{_esc(tid)}[/] "
            f"{meta_markup} "
            f"[#f4f4f5]{_esc(title_txt)}[/]{extra_markup}{padding}"
            f"[#52525b]{_esc(right_meta)}[/]"
        )

    def _render_board_rows(
        self,
        boot_data: dict[str, Any],
        tasks: list[dict[str, Any]],
        tickets: list[dict[str, Any]],
        *,
        force: bool = False,
    ) -> None:
        alerts = boot_data.get("open_alerts") or []
        tickets_by_task: dict[str, list[dict[str, Any]]] = {}
        for tk in tickets:
            tickets_by_task.setdefault(tk["task_id"], []).append(tk)

        ordered_entries: list[tuple[str, str, dict[str, Any]]] = []
        for a in alerts:
            ordered_entries.append(("alert", a["id"], a))

        sorted_tasks = sorted(
            tasks,
            key=lambda t: (
                URGENCY_ORDER.get(t["state"], 99),
                int(t["priority"]),
                t["created_at"],
            ),
        )
        for t in sorted_tasks:
            ordered_entries.append(("task", t["id"], t))

        sig = json.dumps(
            {
                "width": self._board_pane_width(),
                "alerts": [(a["id"], a["severity"], a["summary"]) for a in alerts],
                "tasks": [
                    (
                        t["id"],
                        t["state"],
                        t["updated_at"],
                        t["strike_count"],
                        t["requires_owner_escalation"],
                        t.get("landed_commit_sha"),
                    )
                    for t in sorted_tasks
                ],
                "tickets": [(tk["id"], tk["status"], tk.get("assigned_agent_id"), tk.get("commit_sha")) for tk in tickets],
            },
            sort_keys=True,
        )
        if not force and sig == self._last_board_sig:
            return
        self._last_board_sig = sig

        lv = self.query_one("#board-list", ListView)
        lv.clear()

        if not ordered_entries:
            self._selected_key = None
            self._sync_board_list_height(row_count=0)
            if self._active_pane == "board":
                self._update_detail_for_board(None)
            return

        target_index = 0
        for idx, (kind, item_id, data) in enumerate(ordered_entries):
            body_markup = self._format_board_row_body(
                kind=kind,
                data=data,
                tickets_by_task=tickets_by_task,
            )
            lv.append(BoardRowItem(kind=kind, item_id=item_id, data=data, body_markup=body_markup))
            if self._selected_key == (kind, item_id):
                target_index = idx

        self._sync_board_list_height(row_count=len(ordered_entries))
        lv.index = target_index
        chosen_kind, chosen_id, chosen_data = ordered_entries[target_index]
        self._selected_key = (chosen_kind, chosen_id)
        if self._active_pane == "board":
            self._update_detail_for_board(
                BoardRowItem(kind=chosen_kind, item_id=chosen_id, data=chosen_data, body_markup="")
            )

    def _update_detail_for_board(self, row: BoardRowItem | None) -> None:
        """Render 2 word-safe plain-English lines with action hints right-aligned on Line 1."""
        l1 = self.query_one("#detail-line-1", Static)
        h1 = self.query_one("#detail-hint-1", Static)
        l2 = self.query_one("#detail-line-2", Static)
        width = self._board_pane_width()

        if row is None:
            l1.update("[#71717a]No tasks or alerts on this board yet.[/]")
            h1.update("")
            l2.update("")
            return

        if row.kind == "alert":
            head_en, body_en = _format_alert_plain_english(row.row_data)
            hint_plain = "[Enter] inspect · [a] resolve"
            l1_budget = max(16, width - len(hint_plain) - 2)
            l1.update(f"[#f87171]{_esc(_trunc_words(head_en, l1_budget))}[/]")
            h1.update(f"[#52525b]{_esc(hint_plain)}[/]")
            l2.update(f"[#d4d4d8]{_esc(_trunc_words(body_en, width))}[/]")
            return

        tid = row.item_id
        full = self._task_detail_cache.get(tid)
        if full is None:
            try:
                full = self.client.call("get_task", {"task_id": tid})
                self._task_detail_cache[tid] = full
            except BoardError:
                full = row.row_data

        tag_txt, tag_col = STATE_TAGS.get(full["state"], (full["state"], "#94a3b8"))
        spec_s = f" · {full['specialist_tag']}" if full.get("specialist_tag") else ""
        latest_tk = (full.get("tickets") or [None])[-1]
        wt_short = f" · {Path(latest_tk['worktree_path']).name}" if latest_tk else ""

        hint_plain = "[Enter] inspect · [a] approve" if full["state"] == "HELD" else "[Enter] inspect"
        l1_budget = max(16, width - len(hint_plain) - len(tag_txt.strip()) - 3)
        head_summary = f"{full['id']} · P{full['priority']} {full['effective_min_tier']}{spec_s}{wt_short}"
        l1.update(f"[{tag_col}]{_esc(tag_txt.strip())}[/] [#f4f4f5]{_esc(_trunc_words(head_summary, l1_budget))}[/]")
        h1.update(f"[#52525b]{_esc(hint_plain)}[/]")

        verifications = full.get("verifications") or []
        if full.get("hold_reason"):
            l2.update(f"[#fb923c]{_esc(_trunc_words('Held: ' + full['hold_reason'], width))}[/]")
        elif verifications:
            v = verifications[-1]
            vcol = "#4ade80" if v["verdict"] == "PASS" else "#f87171"
            lead = f"Stage {v['stage']} {v['verdict']}"
            rest = f"by {v['verifier_agent_id']} ({v['verifier_model']}) @ {v['diff_commit_sha'][:7]} — {v['summary']}"
            l2.update(f"[{vcol}]{lead}[/] [#d4d4d8]{_esc(_trunc_words(rest, max(16, width - len(lead) - 1)))}[/]")
        elif full.get("landed_commit_sha"):
            line2_txt = f"Landed @{full['landed_commit_sha'][:7]} ({_short_12h_clock(full.get('landed_at'))}) — {full.get('reality_evidence') or 'verified'}"
            l2.update(f"[#4ade80]{_esc(_trunc_words(line2_txt, width))}[/]")
        else:
            ev = full.get("reality_evidence") or full.get("description") or "Awaiting build ticket"
            l2.update(f"[#a1a1aa]{_esc(_trunc_words('Evidence: ' + ev, width))}[/]")

    def _update_detail_for_post(self, msg: dict[str, Any]) -> None:
        """Show the selected post's full message cleanly with right-aligned action hint on Line 1."""
        width = self._board_pane_width()
        author = "coordinator" if msg.get("author_role") == "head" else (
            "monitor" if msg.get("author_role") == "system" else msg["author_id"]
        )
        hint_plain = "[Enter] full post"
        head = f"Post #{msg['id']} · {author} · {_short_12h_clock(msg.get('created_at'))}"
        line1_m = f"[#a5b4fc]{_esc(_trunc_words(head, max(16, width - len(hint_plain) - 2)))}[/]"
        hint_m = f"[#52525b]{_esc(hint_plain)}[/]"
        line2_m = f"[#e4e4e7]{_esc(_trunc_words(msg.get('body', ''), width))}[/]"

        for lid, hid, l2id in (
            ("#detail-line-1", "#detail-hint-1", "#detail-line-2"),
            ("#posts-detail-line-1", "#posts-detail-hint-1", "#posts-detail-line-2"),
        ):
            self.query_one(lid, Static).update(line1_m)
            self.query_one(hid, Static).update(hint_m)
            self.query_one(l2id, Static).update(line2_m)

    def _render_posts(self, messages: list[dict[str, Any]], *, force: bool = False) -> None:
        """Render newest-first AGY single-line Posts table filling full remaining 1fr width."""
        width = self._board_pane_width() - 2
        newest_first = list(reversed(messages[-30:]))

        sig = json.dumps(
            {"w": width, "msgs": [(m["id"], m["body"]) for m in newest_first]},
            sort_keys=True,
        )
        if not force and sig == self._last_posts_sig:
            return
        self._last_posts_sig = sig

        plv = self.query_one("#posts-list", ListView)
        prev_idx = plv.index if plv.index is not None else 0
        plv.clear()

        author_names: list[str] = []
        for m in newest_first:
            role = str(m.get("author_role", "system"))
            if role == "head":
                author_names.append("coordinator")
            elif role == "system":
                author_names.append("monitor")
            elif role == "owner":
                author_names.append("owner")
            else:
                author_names.append(m["author_id"])
        max_sender = 15 if width >= 76 else 12
        sender_w = min(max_sender, max((len(a) for a in author_names), default=11))
        sender_w = max(11, sender_w)

        for idx, (m, display_author) in enumerate(zip(newest_first, author_names)):
            is_newest = idx == 0
            seq = f"#{m['id']}".ljust(4)
            ts = _short_12h_clock(m.get("created_at")).rjust(7)
            role = str(m.get("author_role", "system"))
            if role == "head":
                a_col = "#a5b4fc" if is_newest else "#d4d4d8"
            elif role == "system":
                a_col = "#fb923c"
            elif role == "owner":
                a_col = "#eab308"
            else:
                a_col = "#f4f4f5"

            author_s = _trunc(display_author, sender_w).ljust(sender_w)
            body_budget = max(16, width - (4 + 1 + 7 + 1 + sender_w + 1))
            body_markup = _style_post_body(
                m["body"], task_id=m.get("task_id"), max_len=body_budget
            )
            seq_col = "#a5b4fc" if is_newest else "#71717a"
            body_line = (
                f"[{seq_col}]{_esc(seq)}[/] "
                f"[#52525b]{_esc(ts)}[/] "
                f"[bold {a_col}]{_esc(author_s)}[/] "
                f"{body_markup}"
            )
            plv.append(PostRowItem(msg=m, body_markup=body_line))

        if newest_first:
            plv.index = min(prev_idx, len(newest_first) - 1) if not force else 0

    # ------------------------------------------------------------------
    # Owner TTY Challenge Bridge (same daemon peer-credential + TTY gate, Linux and macOS)
    # ------------------------------------------------------------------

    def execute_owner_action(self, action_label: str, method: str, params: dict[str, Any]) -> None:
        try:
            challenge = self.client.call(
                "request_owner_challenge",
                {"action": action_label},
                claim_owner_tty=True,
                client_kind_override="cli_owner_tty",
            )
        except BoardError as exc:
            self.notify(f"Owner TTY verification failed: {exc.message}", severity="error")
            return

        def _after_challenge(res: tuple[str, str] | None) -> None:
            if res is None:
                self.notify(f"Cancelled: {action_label}", severity="information")
                return
            cid, typed_code = res
            try:
                out = self.client.call(
                    method,
                    params,
                    claim_owner_tty=True,
                    client_kind_override="cli_owner_tty",
                    owner_challenge_id=cid,
                    owner_challenge_code=typed_code,
                )
            except BoardError as exc:
                self.notify(f"Error [{exc.code}]: {exc.message}", severity="error")
                return

            if method == "mint_unlock_token" and isinstance(out, dict):
                self.notify(
                    f"Minted unlock token: {out['token']} (exp {format_local_12h(out['expires_at'])})",
                    severity="information",
                    timeout=10,
                )
            elif method == "decide_proposal" and isinstance(out, dict) and out.get("promoted_task_id"):
                self.notify(
                    f"Approved {out['id']} -> queued as {out['promoted_task_id']}",
                    severity="information",
                    timeout=6,
                )
            else:
                self.notify(f"Completed: {action_label}", severity="information")
            self.refresh_board(force=True)

        self.push_screen(
            OwnerChallengeModal(action_label, challenge["challenge_id"], challenge["code"]),
            _after_challenge,
        )

    def _handle_modal_owner_action(
        self, action: tuple[str, str, dict[str, Any]] | None
    ) -> None:
        if action is None:
            return
        label, method, params = action
        self.execute_owner_action(label, method, params)

    # ------------------------------------------------------------------
    # Pane Switching, Row Selection, Keyboard Actions & Feed Composer
    # ------------------------------------------------------------------

    def on_descendant_focus(self, event: Any) -> None:
        widget = getattr(event, "widget", None)
        if widget is None:
            return
        wid = getattr(widget, "id", None)
        if wid == "board-list":
            self._set_active_pane("board")
        elif wid == "posts-list":
            self._set_active_pane("posts")

    def action_view_all(self) -> None:
        if len(self.screen_stack) > 1 or isinstance(self.focused, Input):
            return
        self._set_view_mode("all")

    def action_view_board(self) -> None:
        if len(self.screen_stack) > 1 or isinstance(self.focused, Input):
            return
        self._set_view_mode("board")

    def action_view_posts(self) -> None:
        if len(self.screen_stack) > 1 or isinstance(self.focused, Input):
            return
        self._set_view_mode("posts")

    def action_switch_pane(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self._view_mode == "board":
            self._set_view_mode("posts")
            return
        if self._view_mode == "posts":
            self._set_view_mode("board")
            return
        board_lv = self.query_one("#board-list", ListView)
        posts_lv = self.query_one("#posts-list", ListView)
        if self._active_pane == "board":
            posts_lv.focus()
            self._set_active_pane("posts")
        else:
            board_lv.focus()
            self._set_active_pane("board")

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, BoardRowItem):
            self._selected_key = (event.item.kind, event.item.item_id)
            if self._active_pane == "board":
                self._update_detail_for_board(event.item)
            self._sync_cursors()
        elif isinstance(event.item, PostRowItem):
            if self._active_pane == "posts":
                self._update_detail_for_post(event.item.msg_data)
            self._sync_cursors()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, PostRowItem):
            self._set_active_pane("posts")
            self._update_detail_for_post(event.item.msg_data)
            self.push_screen(PostDetailModal(event.item.msg_data))
            return
        if not isinstance(event.item, BoardRowItem):
            return
        self._set_active_pane("board")
        self._selected_key = (event.item.kind, event.item.item_id)
        self._update_detail_for_board(event.item)
        if event.item.kind == "alert":
            self.push_screen(AlertDetailModal(event.item.row_data), self._handle_modal_owner_action)
        else:
            try:
                full_task = self.client.call("get_task", {"task_id": event.item.item_id})
                self._task_detail_cache[event.item.item_id] = full_task
            except BoardError as exc:
                self.notify(f"Failed loading task: {exc.message}", severity="error")
                return
            self.push_screen(TaskDetailModal(full_task), self._handle_modal_owner_action)

    def action_cursor_down(self) -> None:
        if isinstance(self.focused, ListView):
            self.focused.action_cursor_down()

    def action_cursor_up(self) -> None:
        if isinstance(self.focused, ListView):
            self.focused.action_cursor_up()

    def action_refresh_now(self) -> None:
        self.refresh_board(force=True)
        self.notify("Board refreshed", timeout=2)

    def action_focus_feed(self) -> None:
        self.query_one("#feed-input", Input).focus()

    def on_key(self, event: Any) -> None:
        if event.key == "escape" and self.focused is self.query_one("#feed-input", Input):
            if self._view_mode == "posts":
                self.query_one("#posts-list", ListView).focus()
                self._set_active_pane("posts")
            else:
                self.query_one("#board-list", ListView).focus()
                self._set_active_pane("board")

    def action_show_rules(self) -> None:
        if not self._boot_data:
            self.notify("No active project loaded yet.", severity="warning")
            return
        self.push_screen(
            RulesModal(
                self._boot_data.get("rules") or [],
                self._boot_data.get("model_tiers") or [],
            )
        )

    def action_show_ideas(self) -> None:
        if not self.active_project_id:
            self.notify("No active project loaded yet.", severity="warning")
            return
        try:
            open_proposals = self.client.call(
                "list_proposals", {"project_id": self.active_project_id, "status": "OPEN"}
            )
        except BoardError as exc:
            self.notify(f"Failed loading proposals: {exc.message}", severity="error")
            return
        self.push_screen(
            IdeasModal(project_id=self.active_project_id, proposals=open_proposals),
            self._handle_modal_owner_action,
        )

    def action_show_approvals(self) -> None:
        if not self.active_project_id:
            self.notify("No active project loaded yet.", severity="warning")
            return
        try:
            tokens = self.client.call(
                "list_unlock_tokens", {"project_id": self.active_project_id, "active_only": True}
            )
            alerts = self.client.call(
                "list_alerts", {"project_id": self.active_project_id, "status": "OPEN"}
            )
            root_scripts = self.client.call(
                "list_root_scripts", {"project_id": self.active_project_id}
            )
            reviewed_proposals = self.client.call(
                "list_proposals", {"project_id": self.active_project_id, "status": "HEAD_REVIEWED"}
            )
        except BoardError as exc:
            self.notify(f"Failed loading owner queue: {exc.message}", severity="error")
            return

        held_tasks = [t for t in self._tasks if t["state"] == "HELD"]
        self.push_screen(
            OwnerApprovalModal(
                project_id=self.active_project_id,
                tokens=tokens,
                held_tasks=held_tasks,
                open_alerts=alerts,
                root_scripts=root_scripts,
                reviewed_proposals=reviewed_proposals,
            ),
            self._handle_modal_owner_action,
        )

    def action_pick_project(self) -> None:
        if not self._projects:
            self.notify("No projects registered.", severity="warning")
            return

        def _picked(proj_id: str | None) -> None:
            if proj_id and proj_id != self.active_project_id:
                self.active_project_id = proj_id
                self._last_board_sig = ""
                self._last_posts_sig = ""
                self._selected_key = None
                self._task_detail_cache.clear()
                self.refresh_board(force=True)
                self.notify(f"Switched to project {proj_id}", timeout=2)

        self.push_screen(ProjectPickerModal(self._projects, self.active_project_id), _picked)

    def action_run_reconcile(self) -> None:
        if not self.active_project_id:
            self.notify("No active project loaded yet.", severity="warning")
            return
        try:
            rep = self.client.call(
                "reconcile_project",
                {"project_id": self.active_project_id, "run_health": True, "render_snapshots": True},
            )
        except BoardError as exc:
            self.notify(f"Reconcile failed: {exc.message}", severity="error")
            return
        sync_lbl = "SYNC OK" if rep["sync"].get("in_sync") else "SYNC DRIFT"
        self.notify(
            f"Reconciled {self.active_project_id}: {sync_lbl} "
            f"(+{len(rep['opened_alerts'])} opened, -{len(rep['auto_resolved_alerts'])} resolved)",
            timeout=4,
        )
        self.refresh_board(force=True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "feed-input" or not self.active_project_id:
            return
        text = event.input.value.strip()
        if not text:
            return
        event.input.value = ""
        self.query_one("#board-list", ListView).focus()
        self._set_active_pane("board")
        self.execute_owner_action(
            "post Owner note to board feed",
            "post_message",
            {
                "project_id": self.active_project_id,
                "author_role": "owner",
                "author_id": "owner",
                "channel": "owner",
                "body": text,
            },
        )


def launch_tui(
    *,
    config: BoardConfig | None = None,
    project_id: str | None = None,
    refresh_seconds: float = 2.0,
) -> int:
    app = NyxusBoardApp(
        config=config,
        project_id=project_id,
        refresh_seconds=refresh_seconds,
    )
    app.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="nyx-board-ui", description="Launch the live Textual Control Board TUI.")
    p.add_argument("--home", help="Control-plane home directory")
    p.add_argument("--db", help="Path to SQLite board.db")
    p.add_argument("--socket", help="Path to UNIX domain socket")
    p.add_argument("--no-autostart", action="store_true")
    p.add_argument("--project", help="Initial project ID to open")
    p.add_argument("--refresh", type=float, default=2.0, help="Auto-refresh interval in seconds (default 2.0)")
    args = p.parse_args(argv)
    cfg = resolve_config(
        home_dir=args.home,
        db_path=args.db,
        socket_path=args.socket,
        auto_start_daemon=False if args.no_autostart else None,
    )
    return launch_tui(config=cfg, project_id=args.project, refresh_seconds=args.refresh)


if __name__ == "__main__":
    raise SystemExit(main())
