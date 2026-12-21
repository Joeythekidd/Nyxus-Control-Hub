"""Mission Progress: the project itself as the hero.

    the bar        X / Y tasks landed (Z%), and what is left, by stage
    the clock      total project time, and a smart ETA
    the graph      tasks landed over time (columns) with the remaining load
                   drawn over them (the burndown line)
    the strip      one row per lane: a live meter, the task in hand, how
                   long it has been on it, and what the watchdog thinks

The ETA is throughput-based: the average gap between the last few landings
(counting the time since the latest one, so a stall makes it grow), times
the tasks still open. With fewer than two landings there is no history to
go on, and it says "--".

Everything comes from the board snapshot the panels already have: this
scene asks for nothing.
"""

import math

from nyxus_board32 import theme
from nyxus_board32.scenes import Scene

BLOCKS = " ▁▂▃▄▅▆▇█"
OPEN_STATES = (("QUEUED", "queued"), ("STAGED", "staged"), ("BUILDING", "building"), ("STAGE_1_VERIFY", "verifying"),
               ("STAGE_2_HEAD", "head review"), ("HELD", "held"))
LANE_ORDER = ("fable", "opus", "sonnet", "codex", "gemini", "agy", "grok")
LANE_LABEL = {"sonnet": "VERIFIER"}


def span(secs):
    """A duration people read at a glance: 42m, 5h 20m, 3d 4h."""
    s = max(0, int(secs))
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def figures(tasks, now):
    """Everything the scene shows, from the task list alone."""
    live = [t for t in tasks if t.get("state") != "SUPERSEDED"]
    landed = sorted(t["landed"] or t["updated"] or 0 for t in live if t["state"] == "LANDED")
    landed = [x for x in landed if x]
    total, done = len(live), sum(1 for t in live if t["state"] == "LANDED")
    created = [t["created"] for t in live if t.get("created")]
    start = min(created) if created else None
    eta = each = None
    if len(landed) >= 2 and total > done:
        recent = landed[-9:]
        gaps = len(recent) - 1
        span, wait = recent[-1] - recent[0], max(0.0, now - recent[-1])
        # Average time between landings. Once the wait since the last one is
        # longer than that average, the wait itself starts to count.
        each = max(span / gaps, (span + wait) / (gaps + 1))
        eta = each * (total - done)
    by_state = {}
    for t in live:
        by_state[t["state"]] = by_state.get(t["state"], 0) + 1
    return {"total": total, "done": done, "left": total - done, "start": start, "eta": eta, "each": each, "landed": landed,
            "created": sorted(created), "by_state": by_state}


def buckets(fig, now, n):
    """n time slices from the project's start to now: (landed in the slice, still open at its end)."""
    start = fig["start"]
    if not start or n < 1 or now <= start:
        return []
    step = (now - start) / n
    out, li, ci, landed, created = [], 0, 0, fig["landed"], fig["created"]
    for i in range(n):
        end = start + (i + 1) * step
        l0 = li
        while li < len(landed) and landed[li] <= end:
            li += 1
        while ci < len(created) and created[ci] <= end:
            ci += 1
        out.append((li - l0, max(0, ci - li)))
    return out


class Mission(Scene):
    title = "Mission Progress"
    order = 5

    def setup(self, w, h):
        self.shown = 0.0          # the bar eases to its value instead of jumping
        self.meters = {}

    def render(self, c, t, dt, ctx):
        snap = ctx.board or {}
        now = (snap.get("raw") or {}).get("now") or snap.get("fetched") or 0
        import time
        now = time.time() if snap.get("fetched") else now
        w, h = c.w, c.h
        ramp = theme.ramp
        tasks = snap.get("tasks") or []
        if not tasks:
            msg = snap.get("note") or ("No tasks on this project's board yet." if snap.get("fetched") else "connecting to the board…")
            c.text(max(1, (w - len(msg)) // 2), h // 2, msg[: w - 2], theme.MUTED)
            return
        fig = figures(tasks, now)
        frac = fig["done"] / fig["total"] if fig["total"] else 0.0
        self.shown += (frac - self.shown) * min(1.0, dt * 2.2)

        # ── the headline ─────────────────────────────────────────────
        c.text(1, 0, "MISSION", theme.WHITE, bold=True)
        c.text(10, 0, (snap.get("project") or "")[: max(0, w - 12)], theme.MUTED)
        pct = f"{frac * 100:.0f}%"
        head = f"{fig['done']} / {fig['total']} tasks landed"
        c.text(1, 2, head, theme.WHITE, bold=True)
        c.text(len(head) + 2, 2, f"({pct})", ramp(0.82), bold=True)
        left = f"{fig['left']} to go" if fig["left"] else "all landed"
        c.rtext(w - 2, 2, left, theme.INK)

        # ── the bar: three rows of plum running to rose-white ───────
        bx, bw = 1, w - 2
        cells = self.shown * bw * 8
        full, rem = int(cells // 8), int(cells % 8)
        sweep = (t * 0.22) % 1.4 - 0.2
        for row in range(3):
            y = 3 + row
            for i in range(bw):
                u = i / max(1, bw - 1)
                if i < full:
                    glow = math.exp(-((u - sweep * self.shown) * 9) ** 2) * 0.22
                    c.put(bx + i, y, "█", ramp(min(1.0, 0.34 + 0.6 * u + glow - 0.04 * row)))
                elif i == full and rem:
                    c.put(bx + i, y, "▏▎▍▌▋▊▉"[rem - 1], ramp(0.34 + 0.6 * u), theme.TRACK)
                else:
                    c.put(bx + i, y, " ", 0, theme.TRACK)

        # ── what is left, and the clock ──────────────────────────────
        x = 1
        for key, label in OPEN_STATES:
            n = fig["by_state"].get(key, 0)
            if not n and key in ("STAGED", "HELD", "STAGE_2_HEAD"):
                continue
            if x + len(label) + 6 > w - 46:
                break
            c.text(x, 7, str(n), theme.WHITE if n else theme.FAINT, bold=bool(n))
            x += len(str(n)) + 1
            c.text(x, 7, label, theme.ROSE if key == "HELD" and n else theme.MUTED if n else theme.FAINT)
            x += len(label) + 3
        clock = f"project time {span(now - fig['start'])}" if fig["start"] else ""
        eta = "ETA " + ("done" if not fig["left"] else "~" + span(fig["eta"]) if fig["eta"] else "--")
        ex = c.rtext(w - 2, 7, eta, theme.WHITE, bold=True)
        if clock and ex - len(clock) - 4 > x:
            c.rtext(ex - 4, 7, clock, theme.MUTED)

        # ── per-lane strip (bottom) ──────────────────────────────────
        lanes = self._lanes(snap, ctx, now)
        strip_h = min(len(lanes), max(0, h - 14))
        strip_y = h - strip_h
        for i, lane in enumerate(lanes[:strip_h]):
            self._lane_row(c, strip_y + i, lane, t, dt, w)

        # ── velocity columns with the burndown line over them ───────
        gy0, gy1 = 9, strip_y - 2
        rows = gy1 - gy0
        if rows >= 3:
            n = max(6, (w - 2) // 3)
            data = buckets(fig, now, n)
            if data:
                top_v = max(1, max(v for v, _ in data))
                top_r = max(1, max(r for _, r in data))
                x0 = (w - (n * 3 - 1)) // 2
                grow = min(1.0, t * 1.4)                      # the columns rise once, on show
                for i, (v, rleft) in enumerate(data):
                    level = (v / top_v) * grow
                    eighths = int(level * rows * 8)
                    fullr, part = divmod(eighths, 8)
                    line = int((rleft / top_r) * (rows - 1) + 0.5)
                    for xx in (x0 + i * 3, x0 + i * 3 + 1):
                        for r in range(fullr):
                            c.put(xx, gy1 - 1 - r, "█", ramp(0.36 + 0.64 * (r / rows) ** 0.75))
                        if part and fullr < rows:
                            c.put(xx, gy1 - 1 - fullr, BLOCKS[part], ramp(0.36 + 0.64 * (fullr / rows) ** 0.75))
                        if not eighths:
                            c.put(xx, gy1 - 1, "▁", ramp(0.3))
                        if line >= fullr:
                            c.put(xx, gy1 - 1 - line, "▔" if line else "▁", theme.WHITE)
                c.text(1, gy0 - 1, "VELOCITY", theme.WHITE, bold=True)
                c.text(11, gy0 - 1, f"landed per {span((now - fig['start']) / n)} slice", theme.MUTED)
                c.rtext(w - 2, gy0 - 1, f"▔ still open (peak {top_r})", theme.MUTED)

    # ── lanes ────────────────────────────────────────────────────────
    def _lanes(self, snap, ctx, now):
        out = []
        head = snap.get("head")
        if head:
            left = (head.get("expires") or now) - now
            out.append({"name": "HEAD", "task": head["agent"], "since": head.get("claimed"), "active": 0.55,
                        "status": "LEASE LOW" if left < 300 else "ON WATCH", "hot": left < 300})
        else:
            out.append({"name": "HEAD", "task": "vacant", "since": None, "active": 0.0, "status": "VACANT", "hot": True})
        agents = snap.get("agents") or []
        health = getattr(ctx, "health", None) or {}
        fams = [f for f in LANE_ORDER if any(a["family"] == f for a in agents) or f in ("fable", "opus", "sonnet")]
        for fam in fams:
            mine = [a for a in agents if a["family"] == fam]
            name = LANE_LABEL.get(fam, fam.upper())
            if not mine:
                out.append({"name": name, "task": "", "since": None, "active": 0.0, "status": "IDLE", "hot": False})
                continue
            a = sorted(mine, key=lambda a: a["status"] != "ACTIVE")[0]
            hl = next((v for k, v in health.items() if k.split("-")[0] in (fam, "verifier" if fam == "sonnet" else fam)), None)
            beat = now - a["heartbeat"] if a.get("heartbeat") else None
            state = (hl or {}).get("state")
            if state == "loop":
                status, active, hot = "LOOP?", 1.0, True
            elif state == "dead":
                status, active, hot = "DEAD", 0.0, True
            elif state == "idle":
                status, active, hot = (hl.get("badge") or "IDLE"), 0.08, True
            elif a["status"] == "ISSUED":
                status, active, hot = "WAITING", 0.12, False
            elif beat is not None and beat > 900:
                status, active, hot = f"QUIET {span(beat)}", 0.1, True
            else:
                status, active, hot = ("VERIFYING" if a["role"] == "verifier" else "WORKING"), 0.85, False
            out.append({"name": name, "task": f"{a['task']}  {a['title']}", "since": a.get("created"), "active": active,
                        "status": status, "hot": hot, "now": now, "more": len(mine) - 1})
        return out

    def _lane_row(self, c, y, lane, t, dt, w):
        ramp = theme.ramp
        c.text(1, y, f"{lane['name']:<9}", theme.WHITE if lane["active"] else theme.MUTED, bold=bool(lane["active"]))
        mw = max(8, min(22, w // 7))
        level = self.meters.get(lane["name"], 0.0)
        level += (lane["active"] - level) * min(1.0, dt * 3)
        self.meters[lane["name"]] = level
        seed = sum(map(ord, lane["name"]))
        for i in range(mw):
            # A working lane breathes; an idle one lies flat.
            v = level * (0.45 + 0.55 * (0.5 + 0.5 * math.sin(i * 0.7 - t * 3.2 + seed)))
            c.put(11 + i, y, BLOCKS[min(8, int(v * 8.999))] if v > 0.02 else "▁", ramp(0.3 + 0.7 * v))
        x = 11 + mw + 2
        status = lane["status"]
        sx = w - 2 - len(status)
        col = theme.MAGENTA if status == "LOOP?" else theme.RED if status == "DEAD" else \
            theme.AMBER if lane["hot"] else theme.GREEN if lane["active"] > 0.5 else theme.FAINT
        c.text(sx, y, status, col, bold=lane["hot"] or lane["active"] > 0.5)
        since = lane.get("since")
        if since and lane.get("now"):
            el = span(lane["now"] - since)
            sx -= len(el) + 2
            c.text(sx, y, el, theme.MUTED)
        room = sx - x - 2
        if room > 6 and lane["task"]:
            text = lane["task"] + (f"  +{lane['more']}" if lane.get("more") else "")
            c.text(x, y, text[:room - 1] + ("…" if len(text) > room else ""), theme.INK if lane["active"] else theme.FAINT)
