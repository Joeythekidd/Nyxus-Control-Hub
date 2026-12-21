"""The data panels. Each one is a function that draws into a View.

Nothing here fetches anything: panels are handed the latest board snapshot
and vitals snapshot and only lay them out.
"""

from __future__ import annotations

import time

from . import theme as T
from .canvas import View
from .textutil import ago, clock, countdown, fit

EIGHTHS = " ▏▎▍▌▋▊▉█"
SPARK = "▁▂▃▄▅▆▇█"

# 3×3 box-drawing numerals for the lease countdown: readable across a room.
_BIG = {
    "0": ("┏━┓", "┃ ┃", "┗━┛"),
    "1": (" ╻ ", " ┃ ", " ╹ "),
    "2": ("╺━┓", "┏━┛", "┗━╸"),
    "3": ("╺━┓", "╺━┫", "╺━┛"),
    "4": ("╻ ╻", "┗━┫", "  ╹"),
    "5": ("┏━╸", "┗━┓", "╺━┛"),
    "6": ("┏━╸", "┣━┓", "┗━┛"),
    "7": ("╺━┓", "  ┃", "  ╹"),
    "8": ("┏━┓", "┣━┫", "┗━┛"),
    "9": ("┏━┓", "┗━┫", "╺━┛"),
    ":": (" ", "╏", " "),
}


def big_width(s: str) -> int:
    return sum(len(_BIG[ch][0]) for ch in s if ch in _BIG) + max(0, len(s) - 1)


def big_text(v: View, x: int, y: int, s: str, fg: int) -> None:
    for ch in s:
        g = _BIG.get(ch)
        if not g:
            continue
        for r in range(3):
            v.text(x, y + r, g[r], fg, bold=True)
        x += len(g[0]) + 1


def panel(c: View, x: int, y: int, w: int, h: int, title: str, right: str = "", right_fg: int = T.MUTED) -> View:
    """A pane of plum glass: gradient fill, thin edge, title set in the rim.

    Returns the View of the interior, padded one column in from the edge.
    """
    if w < 6 or h < 3:
        return c.sub(x, y, 0, 0)
    rowbg = []
    for r in range(h):
        t = r / max(1, h - 1)
        bg = T.mix(T.GLASS_HI, T.GLASS_LO, t)
        edge = T.mix(T.EDGE_HI, T.EDGE_LO, t)
        rowbg.append(bg)
        if r == 0:
            c.text(x, y, "╭" + "─" * (w - 2) + "╮", edge, bg)
        elif r == h - 1:
            c.text(x, y + r, "╰" + "─" * (w - 2) + "╯", edge, bg)
        else:
            c.put(x, y + r, "│", edge, bg)
            c.fill(x + 1, y + r, w - 2, 1, bg)
            c.put(x + w - 1, y + r, "│", edge, bg)
    title = fit(title, w - 8)
    c.text(x + 2, y, f" {title} ", T.WHITE, bold=True)
    if right and len(right) + len(title) + 10 <= w:
        c.rtext(x + w - 3, y, f" {right} ", right_fg)
    return View(c._c, c.x0 + x + 2, c.y0 + y + 1, w - 4, h - 2, rowbg[1:h - 1])


def bar(v: View, x: int, y: int, w: int, frac: float, fg: int, track: int = T.TRACK) -> None:
    """A solid bar with an eighth-cell leading edge, on a solid track."""
    if w <= 0:
        return
    frac = 0.0 if frac != frac else max(0.0, min(1.0, frac))
    eighths = int(frac * w * 8 + 0.5)
    full, rem = divmod(eighths, 8)
    for i in range(w):
        ch = "█" if i < full else (EIGHTHS[rem] if i == full and rem else " ")
        v.put(x + i, y, ch, fg, track)


def spark(v: View, x: int, y: int, w: int, hist: list, top: float = 100.0) -> None:
    """History as a sparkline, newest sample at the right edge."""
    vals = hist[-w:]
    x += w - len(vals)
    for i, val in enumerate(vals):
        f = max(0.0, min(1.0, val / top))
        v.put(x + i, y, SPARK[min(7, int(f * 7.999))], T.ramp(0.35 + 0.65 * f))


# ── header / footer ──────────────────────────────────────────────────
def draw_header(c: View, snap: dict, now: float) -> None:
    w = c.w
    c.fill(0, 0, w, 2, T.OBSIDIAN)
    x = c.text(2, 0, "N Y X U S", T.WHITE, bold=True)
    x = c.text(x + 3, 0, "C O N T R O L   B O A R D", T.INK)
    where = "  ·  ".join(p for p in (snap.get("project"), snap.get("machine")) if p)
    if where and x + 6 + len(where) < w - 46:
        c.text(x + 5, 0, where, T.MUTED)

    lt = time.localtime(now)
    c.rtext(w - 3, 0, clock(now, seconds=True), T.WHITE, bold=True)
    # The clock's width changes at 10 and 1 o'clock; anchor the date to a
    # fixed column so it does not shuffle sideways when that happens.
    date_end = w - 3 - 11 - 3
    date_x = c.rtext(date_end, 0, time.strftime("%a %b ", lt) + str(lt.tm_mday), T.INK)
    age = now - snap["fetched"] if snap.get("fetched") else None
    if snap.get("ok") and age is not None and age < 20:
        c.rtext(date_x - 4, 0, "● LIVE", T.WHITE)
    elif snap.get("fetched"):
        c.rtext(date_x - 4, 0, f"○ STALE {ago(age)}", T.ROSE)
    else:
        c.rtext(date_x - 4, 0, "○ OFFLINE", T.ROSE)

    # A hairline that is brightest in the middle and dissolves at the ends.
    for i in range(w):
        d = abs(i - (w - 1) / 2) / (w / 2)
        c.put(i, 1, "─", T.mix(T.PLUM, T.OBSIDIAN, d ** 1.6))


def draw_footer(c: View, y: int, snap: dict, scenes: list, active: int, now: float, note: str = "",
                hide_key: bool = False) -> None:
    w = c.w
    c.fill(0, y, w, 1, T.OBSIDIAN)
    x = 2
    scenes = scenes[:9]
    # The scene names are the first thing to give way: the keys and the
    # status on the right (above all an error) always keep their room.
    keys = 46 + (9 if hide_key else 0)
    right_min = min(len(note) + 2, 46) if note else 14
    full = sum(len(str(i + 1)) + 1 + len(t) + 3 for i, t in enumerate(scenes))
    if full <= w - 2 - keys - right_min - 3:
        for i, title in enumerate(scenes):
            on = i == active
            x = c.text(x, y, str(i + 1), T.WHITE if on else T.MUTED, bold=on)
            x = c.text(x + 1, y, title, T.INK if on else T.FAINT) + 3
    elif scenes:
        x = c.text(x, y, f"1-{len(scenes)}", T.MUTED)
        x = c.text(x + 1, y, "scenes", T.FAINT) + 3
        if 0 <= active < len(scenes):
            x = c.text(x, y, str(active + 1), T.WHITE, bold=True)
            x = c.text(x + 1, y, scenes[active], T.INK) + 3
    x = c.text(x, y, "C", T.MUTED)
    x = c.text(x + 1, y, "cycle", T.FAINT) + 3
    x = c.text(x, y, "O", T.MUTED)
    x = c.text(x + 1, y, "library", T.FAINT) + 3
    x = c.text(x, y, "V", T.MUTED)
    x = c.text(x + 1, y, "cockpit", T.FAINT) + 3
    if hide_key:
        x = c.text(x, y, "H", T.MUTED)
        x = c.text(x + 1, y, "hide", T.FAINT) + 3
    x = c.text(x, y, "Q", T.MUTED)
    x = c.text(x + 1, y, "quit", T.FAINT)
    room = w - 3 - x - 4   # what is left for the status on the right
    if note:
        right, fg = fit(note, room), T.ROSE
    elif snap.get("ok") and snap.get("fetched"):
        right, fg = f"read-only  ·  board synced {ago(now - snap['fetched'])} ago", T.FAINT
        if len(right) > room:
            right = f"synced {ago(now - snap['fetched'])} ago"
    elif snap.get("error"):
        right, fg = fit(snap["error"], room), T.ROSE
    else:
        right, fg = "", T.FAINT
    if right and len(right) <= room:
        c.rtext(w - 3, y, right, fg)


# ── head ─────────────────────────────────────────────────────────────
def draw_head(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    head = snap.get("head")
    if not head:
        v = panel(c, x, y, w, h, "HEAD", "vacant", T.ROSE)
        msg = "connecting to the board…" if not snap.get("fetched") else "No active Head. The board is unclaimed."
        v.text(0, max(0, v.h // 2 - 1), fit(msg, v.w), T.MUTED)
        return
    left = (head["expires"] or now) - now
    urgent = left < 600
    hot = T.ROSE if urgent else T.WHITE
    v = panel(c, x, y, w, h, "HEAD", head["lease"] + "  ·  " + head["status"], T.MUTED)

    digits = countdown(left) if left > 0 else "00:00"
    dw = big_width(digits)
    room = v.w - dw - 3
    v.text(0, 0, "●", hot)
    v.text(2, 0, fit(head["agent"], room - 2), T.WHITE, bold=True)
    v.text(2, 1, fit(f"{head['model']}  ·  {head['tier']} tier", room - 2), T.INK)
    beat = f"heartbeat {ago(now - head['heartbeat'])} ago" if head["heartbeat"] else ""
    since = f"since {clock(head['claimed'])}"
    line = f"{beat}  ·  {since}" if beat and len(beat) + len(since) + 5 <= room - 2 else (beat or since)
    v.text(2, 2, fit(line, room - 2), T.MUTED)
    big_text(v, v.w - dw, 0, digits, hot)

    if v.h >= 5:
        by = v.h - 2
        label = "LEASE EXPIRED" if left <= 0 else f"expires {clock(head['expires'])}"
        v.text(0, by, "LEASE", T.MUTED)
        v.rtext(v.w - 1, by, label, T.ROSE if urgent else T.MUTED)
        bar(v, 0, by + 1, v.w, left / head["ttl"] if head["ttl"] else 0, hot)


# ── pipeline ─────────────────────────────────────────────────────────
_STAGES = [
    ("LANDED", "landed", T.WHITE),
    ("STAGE_2_HEAD", "head", T.ROSE),
    ("STAGE_1_VERIFY", "verify", 0xE08AB5),
    ("BUILDING", "building", T.BRIGHT),
    ("QUEUED", "queued", 0x8A1856),
    ("HELD", "held", T.FAINT),
]


def draw_pipeline(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    counts = snap.get("counts") or {}
    total = sum(counts.get(k, 0) for k, _, _ in _STAGES)
    landed = counts.get("LANDED", 0)
    pct = f"{100 * landed / total:.0f}% landed" if total else ""
    v = panel(c, x, y, w, h, "PIPELINE", pct, T.WHITE)
    if not total:
        v.text(0, 0, "no tasks on the board yet" if snap.get("fetched") else "…", T.MUTED)
        return

    # One segment per stage, in pipeline order from done to not started.
    # Any stage with work in it gets at least one cell so it stays visible.
    bw = v.w
    widths = [max(1, round(bw * counts.get(k, 0) / total)) if counts.get(k, 0) else 0 for k, _, _ in _STAGES]
    while sum(widths) > bw:
        widths[widths.index(max(widths))] -= 1
    while sum(widths) < bw:
        widths[widths.index(max(widths))] += 1
    bx = 0
    for (key, _, col), sw in zip(_STAGES, widths):
        for i in range(sw):
            v.put(bx + i, 0, "█", col, T.TRACK)
        bx += sw

    v.text(0, 1, f"{landed} of {total} tasks landed", T.INK)
    v.rtext(v.w - 1, 1, f"{total - landed} to go" if total > landed else "all landed", T.MUTED)

    # Every stage that is not "landed", always in the same place, so the
    # eye learns where to look. Zeroes recede.
    if v.h >= 3:
        stages = [(k, lab, col) for k, lab, col in _STAGES if k != "LANDED"][::-1]
        chips = v.w >= sum(len(lab) + 5 for _, lab, _ in stages) + 2 * (len(stages) - 1)
        lx = 0
        for key, label, col in stages:
            n = counts.get(key, 0)
            if lx + len(label) + len(str(n)) + (3 if chips else 1) > v.w:
                break
            if chips:
                v.put(lx, 2, "■", col)
                lx += 2
            lx = v.text(lx, 2, label, T.MUTED if n else T.FAINT)
            lx = v.text(lx + 1, 2, str(n), T.WHITE if n else T.FAINT, bold=bool(n)) + 2
    if v.h >= 4:
        s = snap.get("sync") or {}
        if s.get("live") or s.get("ship"):
            ok = s.get("in_sync")
            lx = v.text(0, 3, "SYNC", T.MUTED)
            lx = v.text(lx + 2, 3, "in sync" if ok else "drift", T.WHITE if ok else T.ROSE)
            v.text(lx + 2, 3, fit(f"live {s['live']}  ship {s['ship']}  github {s['remote']}", v.w - lx - 2), T.FAINT)


# ── unlock tokens ────────────────────────────────────────────────────
def draw_tokens(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    toks = snap.get("tokens") or []
    v = panel(c, x, y, w, h, "UNLOCK TOKENS", f"{len(toks)} live" if toks else "sealed", T.MUTED)
    if not toks:
        msg = "No live unlock tokens. Every lock is sealed." if snap.get("fetched") else "…"
        v.text(0, max(0, v.h // 2 - (v.h % 2 == 0)), fit(msg, v.w), T.MUTED)
        return
    two_line = len(toks) * 2 <= v.h
    rows = v.h // 2 if two_line else v.h
    shown = toks[:rows] if len(toks) <= rows else toks[: rows - 1]
    bw = max(8, min(18, v.w // 4))
    for i, t in enumerate(shown):
        ry = i * (2 if two_line else 1)
        left = (t["expires"] - now) if t["expires"] else None
        span = (t["expires"] - t["created"]) if t["expires"] and t["created"] else None
        urgent = left is not None and left < 600
        col = T.ROSE if urgent else T.WHITE
        timer = countdown(left) if left is not None else "no expiry"
        tx = v.rtext(v.w - 1, ry, f"{timer:>8}", col, bold=True)
        bar(v, tx - bw - 1, ry, bw, (left / span) if left is not None and span else 1.0, col)
        room = tx - bw - 3
        nx = v.text(0, ry, fit(t["targets"], room), T.WHITE, bold=True)
        if nx + 3 + len(t["action"]) <= room:
            v.text(nx + 2, ry, t["action"], T.MUTED)
        if two_line:
            use = "single use" if t["single_use"] else f"used {t['used']}×"
            v.text(2, ry + 1, fit(f"{t['reason']}  ·  {use}" if t["reason"] else use, v.w - 2), T.FAINT)
    if len(toks) > len(shown):
        v.text(0, v.h - 1, f"+ {len(toks) - len(shown)} more", T.MUTED)


# ── vitals ───────────────────────────────────────────────────────────
def _pct_row(v: View, y: int, label: str, pct, temp, hist: list) -> None:
    v.text(0, y, label, T.MUTED)
    sw = max(0, min(16, v.w - 44))
    bw = v.w - 6 - 13 - (sw + 2 if sw else 0)
    if pct is None:
        v.text(6, y, "no reading", T.FAINT)
        return
    bar(v, 6, y, bw, pct / 100, T.ramp(0.55 + 0.45 * pct / 100))
    nx = 6 + bw
    v.rtext(nx + 5, y, f"{pct:3.0f}%", T.WHITE, bold=True)
    if temp is not None:
        v.rtext(nx + 11, y, f"{temp:3.0f}°C", T.ROSE if temp >= 90 else T.INK)
    if sw:
        spark(v, v.w - sw, y, sw, hist)


def _amount_row(v: View, y: int, label: str, used, total, unit: str) -> None:
    v.text(0, y, label, T.MUTED)
    sw = max(0, min(16, v.w - 44))
    bw = v.w - 6 - 13 - (sw + 2 if sw else 0)
    if not used or not total:
        v.text(6, y, "no reading", T.FAINT)
        return
    f = used / total
    bar(v, 6, y, bw, f, T.ramp(0.55 + 0.45 * f))
    v.text(6 + bw + 2, y, f"{used:.1f}", T.WHITE, bold=True)
    v.text(6 + bw + 2 + len(f"{used:.1f}"), y, f" / {total:.1f} {unit}", T.MUTED)


def draw_vitals(c: View, x: int, y: int, w: int, h: int, vit: dict, machine: str) -> None:
    gpu = vit.get("gpu") or {}
    v = panel(c, x, y, w, h, "VITALS", machine or "this machine", T.MUTED)
    _pct_row(v, 0, "CPU", vit.get("cpu"), vit.get("cpu_temp"), vit.get("cpu_hist") or [])
    _pct_row(v, 1, "GPU", gpu.get("util"), gpu.get("temp"), vit.get("gpu_hist") or [])
    mu, mt = gpu.get("mem_used"), gpu.get("mem_total")
    _amount_row(v, 2, "VRAM", mu / 1024 if mu else None, mt / 1024 if mt else None, "GB")
    _amount_row(v, 3, "RAM", vit.get("mem_used"), vit.get("mem_total"), "GB")
    if v.h >= 5:
        bits = []
        fans = vit.get("fans") or []
        if fans:
            bits.append("fans " + " · ".join(f"{f:,}" for f in fans) + " rpm")
        if vit.get("nvme_temp") is not None:
            bits.append(f"nvme {vit['nvme_temp']:.0f}°C")
        if gpu.get("name"):
            bits.append(gpu["name"] + (f" {gpu['power']:.0f} W" if gpu.get("power") is not None else ""))
        line = ""
        for b in bits:
            nxt = f"{line}   {b}" if line else b
            if len(nxt) > v.w:
                break
            line = nxt
        v.text(0, v.h - 1, line, T.FAINT)


# ── alerts ───────────────────────────────────────────────────────────
def draw_alerts(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    al = snap.get("alerts") or {"total": 0, "by_sev": {}, "top": []}
    crit = al["by_sev"].get("critical", 0)
    right = f"{al['total']} open" if al["total"] else "all clear"
    v = panel(c, x, y, w, h, "ALERTS", right, T.ROSE if crit else T.MUTED)
    if not al["total"]:
        v.text(0, 0, "Nothing open." if snap.get("fetched") else "…", T.MUTED)
        return
    lx = 0
    for sev, col in (("critical", T.ROSE), ("warn", T.INK), ("info", T.MUTED)):
        n = al["by_sev"].get(sev, 0)
        lx = v.text(lx, 0, str(n), col if n else T.FAINT, bold=bool(n))
        lx = v.text(lx + 1, 0, sev, T.MUTED if n else T.FAINT) + 3
    for i, a in enumerate(al["top"][: max(0, v.h - 1)]):
        ry = i + 1
        is_crit = a["sev"] == "critical"
        when = ago(now - a["ts"]) if a["ts"] else ""
        v.put(0, ry, "▲" if is_crit else "·", T.ROSE if is_crit else T.MUTED)
        v.text(2, ry, fit(a["summary"], v.w - 4 - len(when)), T.INK if is_crit else T.MUTED)
        v.rtext(v.w - 1, ry, when, T.FAINT)


# ── worker lanes ─────────────────────────────────────────────────────
def draw_lanes(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    lanes = snap.get("lanes") or []
    busy = sum(1 for l in lanes if l["active"])
    right = f"{busy} working  ·  {len(lanes) - busy} idle" if lanes else ""
    if snap.get("others_active"):
        right += f"  ·  +{snap['others_active']} other"
    v = panel(c, x, y, w, h, "WORKER LANES", right, T.MUTED)
    if not lanes:
        v.text(0, 0, "…", T.MUTED)
        return
    per = max(1, v.h // len(lanes))
    for i, lane in enumerate(lanes):
        ry = i * per
        if ry >= v.h:
            break
        name = lane["family"].upper()
        act = lane["active"]
        if act:
            t = act[0]
            waiting = t["status"] == "ISSUED"
            beat_age = now - t["heartbeat"] if t["heartbeat"] else None
            stalled = beat_age is not None and beat_age > 900
            v.text(0, ry, name, T.WHITE, bold=True)
            v.put(8, ry, "○" if waiting else "●", T.ROSE if stalled else T.WHITE)
            nx = v.text(10, ry, fit(t["agent"], 20), T.WHITE)
            nx = v.text(max(nx + 2, 30), ry, f"{t['id']} → {t['task']}", T.INK, bold=True)
            if t["title"]:
                v.text(nx + 2, ry, fit(t["title"], v.w - nx - 2), T.MUTED)
            if per >= 2:
                bits = [t["role"], f"{t['tier']} tier" if t["tier"] else ""]
                if waiting:
                    bits.append("issued, waiting to be taken")
                elif beat_age is not None:
                    bits.append(f"heartbeat {ago(beat_age)} ago")
                if t["expires"]:
                    bits.append(f"ticket expires in {ago(t['expires'] - now)}")
                if len(act) > 1:
                    bits.append(f"+{len(act) - 1} more ticket{'s' if len(act) > 2 else ''}")
                v.text(10, ry + 1, fit("  ·  ".join(b for b in bits if b), v.w - 10), T.ROSE if stalled else T.FAINT)
        else:
            v.text(0, ry, name, T.MUTED, bold=True)
            v.put(8, ry, "○", T.FAINT)
            nx = v.text(10, ry, "idle", T.MUTED)
            last = lane["last"]
            if last and per >= 2:
                when = f"{ago(now - last['updated'])} ago" if last["updated"] else ""
                line = f"last {last['id']} → {last['task']}  {last['status'].lower()} {when}  ·  {last['agent']}"
                v.text(10, ry + 1, fit(line, v.w - 10), T.FAINT)
            elif last:
                when = f"{ago(now - last['updated'])} ago" if last["updated"] else ""
                v.text(max(nx + 2, 30), ry, fit(f"last {last['id']} → {last['task']}  {last['status'].lower()} {when}", v.w - 30), T.FAINT)


# ── feed ─────────────────────────────────────────────────────────────
_ROLE_FG = {"head": T.WHITE, "builder": 0xF0A8CB, "verifier": 0xCDB6E0, "owner": T.WHITE, "system": T.MUTED}


def draw_feed(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    feed = snap.get("feed") or []
    newest = feed[0]["ts"] if feed and feed[0]["ts"] else None
    right = f"latest {ago(now - newest)} ago" if newest else ""
    v = panel(c, x, y, w, h, "BOARD FEED", right, T.MUTED)
    if not feed:
        v.text(0, 0, "The feed is quiet." if snap.get("fetched") else "…", T.MUTED)
        return
    aw = 18 if v.w >= 80 else 12
    for i, m in enumerate(feed[: v.h]):
        fade = i / max(1, v.h - 1)  # older lines recede
        body_fg = T.mix(T.INK, T.FAINT, fade * 0.85)
        role_fg = T.mix(_ROLE_FG.get(m["role"], T.INK), T.FAINT, fade * 0.6)
        v.rtext(7, i, clock(m["ts"]), T.mix(T.MUTED, T.FAINT, fade))
        v.text(10, i, fit(m["author"], aw), role_fg, bold=(i == 0))
        bx = 10 + aw + 2
        if m["task"]:
            v.text(bx, i, m["task"], T.mix(T.WHITE, T.FAINT, fade * 0.8))
        bx += 8
        v.text(bx, i, fit(m["body"], v.w - bx), body_fg)
