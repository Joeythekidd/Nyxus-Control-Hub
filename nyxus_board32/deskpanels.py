"""The cockpit's stretchable panels.

Each of these fills whatever height it is given, top to bottom, with real
information: a panel that is handed more rows shows more (a graph gets
taller, a second line of detail appears, a list gets longer). That is what
lets the cockpit spread its panels evenly over any terminal size without
leaving an empty slab anywhere.

    draw_system     network (online state, live rates), CPU, memory, disk, GPU
    draw_pipeline   the stage bar, then one row per stage, then the ETA
    draw_usage      per-source tokens and burn, budgets, live context per session
    draw_activity   open alerts, then the board's most recent events
    spread          share rows out between panels by need
"""

from __future__ import annotations

import time

from . import panels, theme as T, usage as U
from .canvas import View
from .notify import budget_state
from .panels import SPARK, bar, panel
from .textutil import ago, clock, fit, parse_ts
from .vitals import NET_WORDS, human_rate, human_size

NET_FG = {"online": T.GREEN, "limited": T.AMBER, "portal": T.AMBER, "offline": T.RED}


def spread(total: int, order: list[str], mins: dict[str, int], wants: dict[str, int], rest_to: str) -> dict[str, int]:
    """Share `total` rows between panels.

    Everyone gets their minimum. What is left goes round the `order`, one
    row at a time, to whoever still wants more; anything still left after
    that goes to `rest_to`, the one panel that can always use more.
    """
    out = {k: mins[k] for k in order}
    left = total - sum(out.values())
    if left < 0:                       # not even the minimums fit: shave from the end of the order
        for k in reversed(order):
            cut = min(out[k], -left)
            out[k] -= cut
            left += cut
            if left >= 0:
                break
        return out
    moved = True
    while left > 0 and moved:
        moved = False
        for k in order:
            if left > 0 and out[k] < wants.get(k, out[k]):
                out[k] += 1
                left -= 1
                moved = True
    out[rest_to] += left
    return out


def area(v: View, x: int, y: int, w: int, rows: int, hist: list, top: float, lo: float = 0.35) -> None:
    """History as a filled graph `rows` cells tall, newest sample at the right edge."""
    if rows < 1 or w < 1:
        return
    vals = hist[-w:]
    for i in range(w - len(vals)):                # no sample yet for these columns: a quiet baseline
        v.put(x + i, y + rows - 1, SPARK[0], T.mix(T.PLUM, T.OBSIDIAN, 0.6))
    x += w - len(vals)
    top = top or 1.0
    for i, val in enumerate(vals):
        f = max(0.0, min(1.0, (val or 0) / top))
        level = f * rows * 8                      # in eighths of a cell, from the bottom
        col = T.ramp(lo + (1 - lo) * f)
        for r in range(rows):
            fill = level - (rows - 1 - r) * 8     # how much of this cell is covered
            if fill <= 0:
                if r == rows - 1:
                    v.put(x + i, y + r, SPARK[0], T.mix(col, T.OBSIDIAN, 0.5))
                continue
            v.put(x + i, y + r, SPARK[min(7, int(fill) - 1 if fill >= 1 else 0)] if fill < 8 else "█", col)


def _nice_top(peak: float) -> float:
    """A round ceiling for a rate graph, so the scale does not jitter every second."""
    for step in (10e3, 20e3, 50e3, 100e3, 200e3, 500e3, 1e6, 2e6, 5e6, 10e6, 20e6, 50e6, 100e6, 200e6, 500e6, 1e9, 2e9, 5e9, 10e9):
        if peak <= step:
            return step
    return peak


# ── system ───────────────────────────────────────────────────────────
def draw_system(c: View, x: int, y: int, w: int, h: int, vit: dict, now: float, pulses: list | None = None) -> None:
    net = vit.get("net") or {}
    state = net.get("state") or "offline"
    known = bool(vit.get("net"))
    right = (NET_WORDS.get(state, state).lower() if known else "reading…")
    v = panel(c, x, y, w, h, "SYSTEM", right, NET_FG.get(state, T.MUTED) if known else T.FAINT)
    if not v.w or v.h < 1:
        return
    gpu = vit.get("gpu") or {}
    disk = vit.get("disk") or {}
    groups = ["net", "cpu", "mem", "disk"] + (["gpu"] if gpu or v.h >= 10 else [])
    if v.h < len(groups):
        groups = groups[: v.h]
    # Groups with a history graph (network, CPU, GPU) take the extra rows;
    # memory and disk are a bar and a line and need no more than that.
    cap = {"net": 99, "cpu": 99, "gpu": 99, "mem": 4, "disk": 4}
    rows_of = {g: 1 for g in groups}
    left = v.h - len(groups)
    while left > 0:
        grew = False
        for g in groups:
            if left > 0 and rows_of[g] < cap[g]:
                rows_of[g] += 1
                left -= 1
                grew = True
        if not grew:
            break
    gy = left // 2                                     # anything beyond every cap: centre the block
    for g in groups:
        rows = rows_of[g]
        body = rows - (1 if rows >= 3 else 0)          # the last row of a roomy group is breathing space
        _GROUP[g](v, gy, body, vit, net, gpu, disk, pulses)
        gy += rows


def _label(v: View, y: int, name: str) -> int:
    return v.text(0, y, name, T.MUTED) + 1


def _g_net(v, y, rows, vit, net, gpu, disk, pulses) -> None:
    state = net.get("state") or "offline"
    fg = NET_FG.get(state, T.MUTED)
    x = _label(v, y, "NET ")
    dot = "●" if state != "offline" else "○"
    v.put(x, y, dot, fg)
    if pulses is not None and state != "online" and vit.get("net"):
        pulses.append((v.x0 + x, v.y0 + y, dot, fg, T.OBSIDIAN, v.rowbg[y] if y < len(v.rowbg) else T.GLASS))
    v.text(x + 2, y, NET_WORDS.get(state, state.upper()) if vit.get("net") else "…", fg, bold=True)
    down, up = net.get("down"), net.get("up")
    rates = f"↓ {human_rate(down)}  ↑ {human_rate(up)}"
    if rows == 1:
        short = f"↓{human_rate(down).replace(' ', '').replace('/s', '')} ↑{human_rate(up).replace(' ', '').replace('/s', '')}"
        if v.w - len(short) > x + 12:
            v.rtext(v.w - 1, y, short, T.INK)
        return
    v.rtext(v.w - 1, y, fit(net.get("iface") or "no link", 10), T.FAINT)
    v.text(5, y + 1, fit(rates, v.w - 5), T.WHITE if (down or 0) + (up or 0) > 1024 else T.INK)
    left = rows - 2
    if left >= 2:                                      # the totals line, then the graph
        v.text(5, y + rows - 1, fit(f"session ↓ {human_size(net.get('rx_total'))}  ↑ {human_size(net.get('tx_total'))}", v.w - 5),
               T.FAINT)
        left -= 1
    if left >= 1:
        hist = [a + b for a, b in zip(net.get("down_hist") or [], net.get("up_hist") or [])]
        area(v, 5, y + 2, v.w - 5, left, hist, _nice_top(max(hist, default=0)))


def _pct(v, y, rows, name, pct, temp, hist, extra: str = "") -> None:
    x = _label(v, y, name)
    if pct is None:
        v.text(x, y, "no reading", T.FAINT)
        return
    v.text(x, y, f"{pct:3.0f}%", T.WHITE, bold=True)
    if temp is not None:
        v.text(x + 6, y, f"{temp:.0f}°C", T.ROSE if temp >= 90 else T.AMBER if temp >= 80 else T.INK)
    if rows == 1:
        bw = v.w - x - 13
        if bw >= 4:
            bar(v, v.w - bw, y, bw, pct / 100, T.ramp(0.55 + 0.45 * pct / 100))
        return
    if extra:
        v.rtext(v.w - 1, y, fit(extra, v.w - x - 14), T.FAINT)
    left = rows - 1
    if left >= 2 and hist:
        area(v, 5, y + 1, v.w - 5, left - 1, hist, 100.0)
        bar(v, 5, y + rows - 1, v.w - 5, pct / 100, T.ramp(0.55 + 0.45 * pct / 100))
    else:
        bar(v, 5, y + 1, v.w - 5, pct / 100, T.ramp(0.55 + 0.45 * pct / 100))


def _g_cpu(v, y, rows, vit, net, gpu, disk, pulses) -> None:
    fans = vit.get("fans") or []
    _pct(v, y, rows, "CPU ", vit.get("cpu"), vit.get("cpu_temp"), vit.get("cpu_hist") or [],
         f"fan {max(fans) / 1000:.1f}k" if fans else "")


def _amount(v, y, rows, name, used, total, text: str, detail: str) -> None:
    x = _label(v, y, name)
    if not total:
        v.text(x, y, "no reading", T.FAINT)
        return
    f = used / total
    fg = T.ROSE if f >= 0.92 else T.ramp(0.55 + 0.45 * f)
    v.text(x, y, text, T.WHITE, bold=True)
    if rows == 1:
        bw = v.w - x - len(text) - 2
        if bw >= 4:
            bar(v, v.w - bw, y, bw, f, fg)
        return
    v.rtext(v.w - 1, y, f"{100 * f:.0f}%", T.ROSE if f >= 0.92 else T.MUTED)
    bar(v, 5, y + 1, v.w - 5, f, fg)
    if rows >= 3 and detail:
        v.text(5, y + 2, fit(detail, v.w - 5), T.FAINT)


def _g_mem(v, y, rows, vit, net, gpu, disk, pulses) -> None:
    used, total = vit.get("mem_used"), vit.get("mem_total")
    _amount(v, y, rows, "MEM ", used or 0, total, f"{used:.1f} / {total:.0f} G" if total else "",
            f"{(total or 0) - (used or 0):.1f} GiB available")


def _g_disk(v, y, rows, vit, net, gpu, disk, pulses) -> None:
    nvme = vit.get("nvme_temp")
    _amount(v, y, rows, "DISK", disk.get("used") or 0, disk.get("total"), f"{human_size(disk.get('free'))} free",
            f"of {human_size(disk.get('total'))}" + (f"  ·  nvme {nvme:.0f}°C" if nvme is not None else ""))


def _g_gpu(v, y, rows, vit, net, gpu, disk, pulses) -> None:
    mu, mt = gpu.get("mem_used"), gpu.get("mem_total")
    vram = f"VRAM {mu / 1024:.1f}/{mt / 1024:.0f}G" if mu is not None and mt else ""
    _pct(v, y, rows, "GPU ", gpu.get("util"), gpu.get("temp"), vit.get("gpu_hist") or [], vram)


_GROUP = {"net": _g_net, "cpu": _g_cpu, "mem": _g_mem, "disk": _g_disk, "gpu": _g_gpu}


def net_chip(vit: dict) -> tuple[str, int, bool]:
    """(text, colour, alarming?) for the header's one-word network status."""
    net = vit.get("net")
    if not net:
        return "…", T.FAINT, False
    state = net.get("state") or "offline"
    dot = "●" if state != "offline" else "○"
    return f"{dot} {NET_WORDS.get(state, state).lower()}", NET_FG.get(state, T.MUTED), state != "online"


# ── pipeline ─────────────────────────────────────────────────────────
STAGES = (("STAGED", "staged", 0x5E1040), ("QUEUED", "queued", 0x8A1856), ("BUILDING", "building", T.BRIGHT),
          ("STAGE_1_VERIFY", "stage 1 verify", 0xE08AB5), ("STAGE_2_HEAD", "stage 2 head", T.ROSE),
          ("HELD", "held", T.AMBER), ("LANDED", "landed", T.WHITE))


def pipeline_want(snap: dict) -> int:
    """Rows the pipeline panel can put to good use (border included)."""
    counts = snap.get("counts") or {}
    if not sum(counts.values()):
        return 5
    return 2 + 3 + sum(1 for k, _, _ in STAGES if counts.get(k) or k in ("QUEUED", "BUILDING", "LANDED")) + 2


def draw_pipeline(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float, eta: tuple | None = None) -> None:
    if h < 9:
        panels.draw_pipeline(c, x, y, w, h, snap, now)
        return
    counts = snap.get("counts") or {}
    total = sum(counts.get(k, 0) for k, _, _ in STAGES)
    landed = counts.get("LANDED", 0)
    v = panel(c, x, y, w, h, "PIPELINE", f"{100 * landed / total:.0f}% landed" if total else "", T.WHITE)
    if not total:
        v.text(0, 0, "no tasks on the board yet" if snap.get("fetched") else "…", T.MUTED)
        v.text(0, 2, "Tasks appear here as the Head creates them:", T.FAINT)
        v.text(0, 3, "staged → queued → building → verify → head → landed", T.FAINT)
        return
    order = [s for s in STAGES if s[0] != "LANDED"][::-1] + [STAGES[-1]]
    bx = 0
    widths = [max(1, round(v.w * counts.get(k, 0) / total)) if counts.get(k, 0) else 0 for k, _, _ in (STAGES[-1],) + STAGES[:-1][::-1]]
    while sum(widths) > v.w:
        widths[widths.index(max(widths))] -= 1
    while sum(widths) < v.w:
        widths[widths.index(max(widths))] += 1
    for (key, _, col), sw in zip((STAGES[-1],) + STAGES[:-1][::-1], widths):
        for i in range(sw):
            v.put(bx + i, 0, "█", col, T.TRACK)
        bx += sw
    v.text(0, 1, f"{landed} of {total} tasks landed", T.INK)
    v.rtext(v.w - 1, 1, f"{total - landed} to go" if total > landed else "all landed", T.MUTED)
    # one row per stage, in the order work flows
    rows = [s for s in STAGES if counts.get(s[0]) or s[0] in ("QUEUED", "BUILDING", "LANDED")]
    foot = 1 if v.h - 3 - len(rows) >= 1 else 0
    rows = rows[: max(0, v.h - 3 - foot)]
    peak = max((counts.get(k, 0) for k, _, _ in rows), default=1) or 1
    lw = max(len(lab) for _, lab, _ in rows) if rows else 0
    for i, (key, lab, col) in enumerate(rows):
        n = counts.get(key, 0)
        ry = 3 + i
        v.put(0, ry, "■", col if n else T.FAINT)
        v.text(2, ry, lab, T.INK if n else T.FAINT)
        v.rtext(2 + lw + 4, ry, str(n), T.WHITE if n else T.FAINT, bold=bool(n))
        bw = v.w - (2 + lw + 6)
        if bw >= 4 and n:
            bar(v, 2 + lw + 6, ry, bw, n / peak, col, T.mix(T.TRACK, T.OBSIDIAN, 0.5))
    if foot:
        fy = v.h - 1
        if eta and eta[0] is not None:
            v.text(0, fy, fit(f"ETA ~{_dur(eta[0])}" + (f"  ·  {_dur(eta[1])} between landings" if eta[1] else ""), v.w), T.MUTED)
        elif total > landed:
            v.text(0, fy, "ETA --  (needs two landings to estimate)", T.FAINT)
        else:
            v.text(0, fy, "everything on the board has landed", T.FAINT)


def _dur(s: float) -> str:
    s = max(0, int(s))
    if s >= 86400:
        return f"{s // 86400}d {s % 86400 // 3600}h"
    if s >= 3600:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{max(1, s // 60)}m"


# ── usage ────────────────────────────────────────────────────────────
USAGE_ROWS = ("claude-main", "claude-2nd", "codex", "antigravity")


def usage_want(snap: dict, live: list, cfg: dict) -> int:
    """Rows the usage panel can put to good use (border included)."""
    if not (snap.get("sources") or {}):
        return 7
    return 2 + 1 + 2 * len(USAGE_ROWS) + (1 + min(len(live), 4) if live else 0)


def draw_usage(c: View, x: int, y: int, w: int, h: int, snap: dict, live: list, cfg: dict, now: float) -> None:
    v = panel(c, x, y, w, h, "USAGE", "local logs · est.", T.FAINT)
    label = "[Usage]"
    if w > 40:
        c.text(x + w - len(label) - 22, y, " " + label + " ", T.WHITE, bold=True)
    src = snap.get("sources") or {}
    if not src:
        v.text(0, 0, "reading local session logs…", T.MUTED)
        return
    cw = max(6, (v.w - 14) // 3)
    for i, name in enumerate(("5h", "today", "burn/h")):
        v.rtext(13 + (i + 1) * cw, 0, name, T.FAINT)
    budgets = {b["source"]: b for b in reversed(budget_state(snap, cfg))}      # the fullest ceiling per source wins
    keys = [k for k in USAGE_ROWS if k in src]
    live_rows = min(len(live), 4)
    per = 2 if v.h - 1 >= 2 * len(keys) else 1
    spare = v.h - 1 - per * len(keys)
    show_live = live_rows if spare >= live_rows + 1 and live_rows else 0
    top = max((src[k]["5h"]["work"] for k in keys if k.startswith("claude")), default=0) or 1
    ry = 1
    for key in keys:
        if ry >= v.h:
            break
        o = src[key]
        hot = key.startswith("claude")
        v.text(0, ry, fit(o["label"].replace("Claude · ", "Claude "), 13), T.WHITE if hot else T.MUTED, bold=hot)
        for j, val in enumerate((o["5h"]["work"], o["today"]["work"], o["burn"])):
            v.rtext(13 + (j + 1) * cw, ry, U.human(val) if val else "·", T.INK if val else T.FAINT)
        if per == 1:
            if hot and v.w > 13 + 3 * cw + 8 and key not in budgets:
                bar(v, 15 + 3 * cw, ry, v.w - 15 - 3 * cw, o["5h"]["work"] / top, T.BRIGHT)
            ry += 1
            continue
        b = budgets.get(key)
        if b:                                          # the 5-hour ceiling the Owner set
            fg = T.RED if b["level"] == "critical" else T.AMBER if b["level"] == "warn" else T.BRIGHT
            lab = f"{100 * b['frac']:.0f}% of 5h budget"
            bw = v.w - 2 - len(lab) - 2
            if bw >= 6:
                bar(v, 2, ry + 1, bw, b["frac"], fg)
            v.rtext(v.w - 1, ry + 1, lab, fg, bold=b["level"] != "ok")
        else:
            usd = o["7d"]["usd"]
            tail = (f"7d {U.human(o['7d']['work'])}" if o["7d"]["work"] else "7d ·") + \
                (f" · ~{U.money(usd)}{'+' if o.get('unpriced') else ''}" if usd else "")
            v.rtext(v.w - 1, ry + 1, tail, T.FAINT)
            sw = v.w - 2 - len(tail) - 2
            hist = o.get("spark") or []
            if sw >= 8 and any(hist):
                panels.spark(v, 2, ry + 1, min(sw, 24), hist, max(hist) or 1)
            elif sw >= 8:
                v.text(2, ry + 1, "no use in the last 24 h", T.FAINT)
        ry += 2
    if show_live and ry < v.h:
        v.text(0, ry, "LIVE CONTEXT", T.FAINT)
        v.rtext(v.w - 1, ry, "from the statusLine collector", T.FAINT) if v.w > 46 else None
        ry += 1
        for s in live[:show_live]:
            if ry >= v.h:
                break
            pct = s.get("context_pct")
            name = fit(str(s.get("model") or "claude"), 12)
            where = fit(str(s.get("project") or ""), max(0, v.w - 34))
            v.text(0, ry, name, T.INK)
            v.text(13, ry, where, T.FAINT)
            if pct is not None:
                fg = T.ROSE if pct >= 85 else T.AMBER if pct >= 65 else T.BRIGHT
                bar(v, v.w - 17, ry, 11, float(pct) / 100, fg)
                v.rtext(v.w - 1, ry, f"{float(pct):3.0f}%", fg if pct >= 65 else T.INK)
            ry += 1


# ── alerts and activity ──────────────────────────────────────────────
def event_ref(e: dict) -> str:
    """What an event is about, safe to draw. An unlock token's id IS the secret: it is never shown."""
    et, ref = str(e.get("event_type") or "").upper(), str(e.get("entity_id") or "")
    if "TOKEN" in et or "UNLOCK" in et or ref.lower().startswith(("unlk_", "tok_", "sk-", "ghp_")) or len(ref) > 24:
        return "token" if "TOKEN" in et or "UNLOCK" in et or ref.lower().startswith("unlk_") else ""
    return ref


def _event_line(e: dict) -> tuple[str, int]:
    et = str(e.get("event_type") or "")
    words = et.lower().replace("_", " ")
    fg = T.ROSE if "FAIL" in et or "STRIKE" in et or "DRIFT" in et else T.GREEN if "PASS" in et or "LANDED" in et else \
        T.AMBER if "HELD" in et or "ROOT" in et or "PAUSE" in et else T.INK
    return words, fg


def draw_activity(c: View, x: int, y: int, w: int, h: int, snap: dict, now: float) -> None:
    """Open alerts first; whatever room is left shows the board's latest events."""
    al = snap.get("alerts") or {"total": 0, "by_sev": {}, "top": []}
    crit = al["by_sev"].get("critical", 0)
    v = panel(c, x, y, w, h, "ALERTS & ACTIVITY", f"{al['total']} open" if al["total"] else "all clear",
              T.ROSE if crit else T.MUTED)
    if not v.w or v.h < 1:
        return
    ry = 0
    if al["total"]:
        sev = al["by_sev"]
        lx = 0
        for name, col in (("critical", T.ROSE), ("warn", T.INK), ("info", T.MUTED)):
            n = sev.get(name, 0)
            lx = v.text(lx, 0, str(n), col if n else T.FAINT, bold=bool(n))
            lx = v.text(lx + 1, 0, name, T.MUTED if n else T.FAINT) + 3
        ry = 1
        events = (snap.get("raw") or {}).get("events") or []
        room = max(1, min(len(al["top"]), (v.h - 1) // 2 if events and v.h >= 8 else v.h - 1))
        for a in al["top"][:room]:
            hot = a.get("sev") == "critical"
            age = ago(now - a["ts"]) if a.get("ts") else ""
            v.put(0, ry, "▲" if hot else "·", T.ROSE if hot else T.MUTED)
            v.text(2, ry, fit(a.get("summary") or "", v.w - 3 - len(age) - 1), T.WHITE if hot else T.INK)
            v.rtext(v.w - 1, ry, age, T.FAINT)
            ry += 1
        if al["total"] > room and ry < v.h:
            v.text(2, ry, f"+ {al['total'] - room} more on the Alerts tab", T.FAINT)
            ry += 1
    elif snap.get("fetched"):
        v.text(0, 0, "Nothing open.", T.MUTED)
        ry = 1
    else:
        v.text(0, 0, "…", T.MUTED)
        ry = 1
    events = (snap.get("raw") or {}).get("events") or []
    if v.h - ry < 3 or not events:
        return
    ry += 1 if v.h - ry >= 5 else 0
    v.text(0, ry, "RECENT ACTIVITY", T.FAINT)
    for i in range(16, v.w):
        v.put(i, ry, "─", T.mix(T.PLUM, T.OBSIDIAN, 0.55))
    ry += 1
    for e in sorted(events, key=lambda e: -(e.get("id") or 0)):
        if ry >= v.h:
            break
        words, fg = _event_line(e)
        ts = parse_ts(e.get("created_at"))
        when = clock(ts) if ts else ""
        who = event_ref(e)
        v.text(0, ry, fit(when, 8), T.FAINT)
        ex = v.text(9, ry, fit(words, max(6, v.w - 9 - len(who) - 2)), fg)
        if who and ex + 1 + len(who) <= v.w:
            v.rtext(v.w - 1, ry, who, T.MUTED)
        ry += 1
