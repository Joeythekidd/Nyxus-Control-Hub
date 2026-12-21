#!/usr/bin/env python3
"""The polish pass, proven: balanced layout, network / machine panel, budget
warnings, the opt-in phone push, and agents that outlive their window (tmux).

    python3 tests/test_desk_v2.py [-v]

Same rules as test_cockpit_v2.py: a temporary board and vault, private XDG
folders, nothing silenced. The phone tests talk only to a server this file
starts on 127.0.0.1; nothing here contacts any outside service. The tmux
tests use a tmux server of their own (a private socket name) and kill it
when they finish.
"""

from __future__ import annotations

import http.server
import json
import os
import pty
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_cockpit_v2 as base  # noqa: E402  (builds the temporary world)
from test_cockpit_v2 import ROOT, Rig, W, wait  # noqa: E402

from nyxus_board32 import agents, deskpanels as DP, notify, theme as T, vitals as V  # noqa: E402
from nyxus_board32.canvas import Canvas  # noqa: E402

SIZES = ((236, 62), (200, 54), (160, 45), (136, 40), (112, 34))


def setUpModule() -> None:
    W.open()


def tearDownModule() -> None:
    W.close()


def shot(rig: Rig, w: int, h: int) -> list[str]:
    """The cockpit drawn at any size, as rows of text."""
    canvas = Canvas(w, h, T.OBSIDIAN)
    rig.ck.dirty = True
    rig.ck.draw(canvas.view(), w, h, time.time())
    c = canvas.cells
    return ["".join(cell[0] for cell in c[y * w:(y + 1) * w]) for y in range(h)]


class FakeVitals:
    """Stands in for the sampling thread: the cockpit only ever reads `.snap`."""

    def __init__(self, state: str = "online"):
        self.snap = {
            "cpu": 37.0, "cpu_temp": 61.0, "cpu_hist": [10, 30, 55, 37] * 8,
            "gpu": {"util": 12.0, "temp": 48.0, "mem_used": 2048.0, "mem_total": 8192.0}, "gpu_hist": [5, 12, 9, 12] * 8,
            "mem_used": 9.5, "mem_total": 32.0, "fans": [2400, 2300], "nvme_temp": 41.0,
            "net": {"iface": "wlan0" if state != "offline" else "", "state": state, "why": "", "down": 1.5e6, "up": 2.4e5,
                    "down_hist": [1e5, 8e5, 1.5e6] * 10, "up_hist": [1e4, 2e5, 2.4e5] * 10, "rx_total": 5e8, "tx_total": 4e7},
            "disk": {"path": "/", "total": 1e12, "free": 2e11, "used": 8e11, "pct": 80.0},
        }


# ── the machine's readings ───────────────────────────────────────────
NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0
 wlan0: {rx} 500 0 0 0 0 0 0 {tx} 400 0 0 0 0 0 0
  eth0: 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
"""
ROUTE = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
         "wlan0\t0000A8C0\t00000000\t0001\t0\t0\t600\t00FFFFFF\t0\t0\t0\n"
         "wlan0\t00000000\t0100A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n")


class T10_Vitals(unittest.TestCase):
    def tree(self, rx: int, tx: int, route: str = ROUTE, oper: str = "up") -> tuple[str, str]:
        d = os.path.join(W.tmp, f"proc-{self._testMethodName}")
        os.makedirs(os.path.join(d, "proc", "net"), exist_ok=True)
        os.makedirs(os.path.join(d, "sys", "wlan0"), exist_ok=True)
        base.put(os.path.join(d, "proc", "net", "dev"), NET_DEV.format(rx=rx, tx=tx))
        base.put(os.path.join(d, "proc", "net", "route"), route)
        base.put(os.path.join(d, "proc", "net", "ipv6_route"), "")
        base.put(os.path.join(d, "sys", "wlan0", "operstate"), oper + "\n")
        return os.path.join(d, "proc"), os.path.join(d, "sys")

    def setUp(self) -> None:
        self._nm = os.environ.get("NYXUS_BOARD32_NMCLI")
        os.environ["NYXUS_BOARD32_NMCLI"] = "off"

    def tearDown(self) -> None:
        if self._nm is None:
            os.environ.pop("NYXUS_BOARD32_NMCLI", None)
        else:
            os.environ["NYXUS_BOARD32_NMCLI"] = self._nm

    def test_parsers(self) -> None:
        self.assertEqual(V.parse_net_dev(NET_DEV.format(rx=123, tx=456))["wlan0"], (123, 456))
        self.assertEqual(V.parse_net_dev("garbage\nmore garbage"), {})
        self.assertEqual(V.default_iface(ROUTE), "wlan0")
        self.assertIsNone(V.default_iface(ROUTE.split("\n")[0] + "\n" + ROUTE.split("\n")[1] + "\n"), "a LAN route is not a default route")
        self.assertIsNone(V.default_iface(""))
        self.assertEqual([V.human_rate(x) for x in (None, 0, 900, 15300, 2.5e6)], ["—", "0 B/s", "900 B/s", "15 kB/s", "2.5 MB/s"])
        self.assertEqual([V.human_size(x) for x in (None, 900, 2.5e6)], ["—", "900B", "2.4M"])

    def test_online_state_table(self) -> None:
        self.assertEqual(V.net_state(None, False, None)[0], "offline")
        self.assertEqual(V.net_state("wlan0", False, "full")[0], "offline")
        self.assertEqual(V.net_state("wlan0", True, "full")[0], "online")
        self.assertEqual(V.net_state("wlan0", True, "limited")[0], "limited")
        self.assertEqual(V.net_state("wlan0", True, "portal")[0], "portal")
        self.assertEqual(V.net_state("wlan0", True, "none")[0], "offline")
        state, why = V.net_state("wlan0", True, None)
        self.assertEqual(state, "online")
        self.assertIn("not verified", why, "without NetworkManager the board says what it could not check")

    def test_rates_come_from_two_samples_of_the_kernel_counters(self) -> None:
        proc, sysn = self.tree(1_000_000, 500_000)
        v = V.Vitals(proc=proc, sys_net=sysn)
        first = v.net(now=100.0)
        self.assertEqual((first["iface"], first["state"], first["down"], first["up"]), ("wlan0", "online", None, None))
        self.tree(3_000_000, 600_000)
        n = v.net(now=102.0)
        self.assertEqual((n["down"], n["up"]), (1_000_000.0, 50_000.0))
        self.assertEqual((n["rx_total"], n["tx_total"]), (2_000_000, 100_000))
        self.assertEqual(n["down_hist"], [1_000_000.0])
        self.tree(10, 10)                          # the counters went backwards (interface reset): no negative rate
        n = v.net(now=104.0)
        self.assertEqual((n["down"], n["up"]), (None, None))
        self.assertEqual(n["rx_total"], 2_000_000)

    def test_offline_when_link_down_or_no_route(self) -> None:
        proc, sysn = self.tree(1, 1, oper="down")
        self.assertEqual(V.Vitals(proc=proc, sys_net=sysn).net(now=1.0)["state"], "offline")
        proc, sysn = self.tree(1, 1, route=ROUTE.split("\n")[0] + "\n")
        n = V.Vitals(proc=proc, sys_net=sysn).net(now=1.0)
        self.assertEqual((n["state"], n["iface"], n["why"]), ("offline", "", "no default route"))

    def test_networkmanager_verdict_is_used_when_there_is_one(self) -> None:
        tool = os.path.join(W.tmp, "fake-nmcli")
        base.put(tool, "#!/bin/sh\necho limited\n")
        os.chmod(tool, 0o755)
        os.environ["NYXUS_BOARD32_NMCLI"] = tool
        proc, sysn = self.tree(1, 1)
        n = V.Vitals(proc=proc, sys_net=sysn).net(now=1.0)
        self.assertEqual(n["state"], "limited")

    def test_reading_the_network_never_opens_a_connection(self) -> None:
        """Online / offline is read from the kernel's own tables. The board never pings anything."""
        seen: list[str] = []
        armed = [True]

        def hook(event: str, args) -> None:
            if armed[0] and event in ("socket.connect", "socket.sendto", "socket.getaddrinfo", "urllib.Request"):
                seen.append(event)
        sys.addaudithook(hook)
        try:
            proc, sysn = self.tree(1, 1)
            v = V.Vitals(proc=proc, sys_net=sysn)
            v.net(now=1.0)
            v.net(now=2.0)
            V.Vitals().net()                       # and the real /proc
        finally:
            armed[0] = False
        self.assertEqual(seen, [])

    def test_disk_reports_the_filesystem_of_the_vault(self) -> None:
        d = V.Vitals(disk_path=W.vault).disk()
        self.assertGreater(d["total"], 0)
        self.assertAlmostEqual(d["used"] + d["free"], d["total"], delta=d["total"] * 0.1)
        self.assertTrue(0 <= d["pct"] <= 100)


# ── budgets ──────────────────────────────────────────────────────────
def summary(total: int = 0, usd: float = 0.0, src: str = "claude-main") -> dict:
    win = {"tok": {}, "usd": usd, "work": total, "total": total}
    return {"sources": {src: {"label": "Claude · Main", "5h": win, "today": win, "7d": win, "1h": win, "burn": 0, "spark": [0] * 24}}}


class T20_Budgets(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = notify.load_config()
        self.cfg["budgets"] = {"claude-main": {"tokens_5h": 1_000_000, "usd_5h": 50.0}}
        self.w = notify.Watcher(self.cfg, os.path.join(W.tmp, f"budget-{self._testMethodName}.json"))

    def test_no_budget_configured_means_no_rows_and_no_alerts(self) -> None:
        cfg = notify.load_config()
        self.assertEqual(cfg["budgets"], {}, "budgets are off until the Owner sets one")
        self.assertEqual(notify.budget_state(summary(9_999_999, 999.0), cfg), [])
        self.assertEqual(notify.Watcher(cfg, os.path.join(W.tmp, "budget-none.json")).observe_usage(summary(9_999_999), 1.0), [])

    def test_levels(self) -> None:
        rows = {b["unit"]: b for b in notify.budget_state(summary(850_000, 10.0), self.cfg)}
        self.assertEqual((rows["tokens"]["level"], round(rows["tokens"]["frac"], 2)), ("warn", 0.85))
        self.assertEqual(rows["usd"]["level"], "ok")
        self.assertEqual(notify.budget_state(summary(1_200_000), self.cfg)[0]["level"], "critical")
        self.assertEqual(notify.budget_state(summary(5), {"budgets": {"claude-main": {"tokens_5h": True, "usd_5h": -3}}}), [],
                         "a ceiling that is not a positive number is ignored")

    def test_each_level_speaks_once_and_rearms_only_after_a_real_drop(self) -> None:
        w = self.w
        self.assertEqual(w.observe_usage(summary(500_000), 1.0), [])
        got = w.observe_usage(summary(810_000), 2.0)
        self.assertEqual([(n["kind"], n["level"], n["to"]) for n in got], [("budget", "warn", "owner")])
        self.assertIn("81% of the 5-hour budget", got[0]["title"])
        self.assertEqual(w.observe_usage(summary(900_000), 3.0), [], "still above the line: said already")
        self.assertEqual(w.observe_usage(summary(790_000), 4.0), [], "dipping just under the line does not re-arm")
        self.assertEqual(w.observe_usage(summary(830_000), 5.0), [])
        got = w.observe_usage(summary(1_050_000), 6.0)
        self.assertEqual([n["level"] for n in got], ["critical"])
        self.assertEqual(w.observe_usage(summary(1_300_000), 7.0), [])
        self.assertEqual(w.observe_usage(summary(100_000), 8.0), [], "the 5-hour window rolled off")
        self.assertEqual([n["level"] for n in w.observe_usage(summary(850_000), 9.0)], ["warn"], "re-armed after the drop")

    def test_jumping_straight_past_the_warning_says_only_the_worse_one(self) -> None:
        got = self.w.observe_usage(summary(1_500_000), 1.0)
        self.assertEqual([n["level"] for n in got], ["critical"])
        self.assertEqual(self.w.observe_usage(summary(1_500_000), 2.0), [])

    def test_dollar_ceiling_and_restart_memory(self) -> None:
        got = self.w.observe_usage(summary(10, usd=45.0), 1.0)
        self.assertEqual([(n["level"], "$45.00 of $50.00" in n["body"]) for n in got], [("warn", True)])
        again = notify.Watcher(self.cfg, self.w.state_path)     # the board restarted
        self.assertEqual(again.observe_usage(summary(10, usd=46.0), 2.0), [], "what was said survives a restart")

    def test_notifier_delivers_budget_warnings_to_the_desktop(self) -> None:
        n = notify.Notifier(W.fb.cli_path)
        n.cfg["budgets"] = self.cfg["budgets"]
        n.watcher = notify.Watcher(n.cfg, os.path.join(W.tmp, "budget-notifier.json"))
        n.dispatch = notify.Dispatcher(n.cfg)
        n.usage_fn = lambda: summary(950_000)
        self.assertEqual(n._budgets(time.time()), 1)
        self.assertEqual([s["kind"] for s in n.dispatch.sent], ["budget"])
        self.assertEqual(n._budgets(time.time()), 0)
        self.assertTrue(any("5-hour budget" in line for line in W.dryrun()), W.dryrun()[-2:])

    def test_usage_panel_shows_the_budget_bar(self) -> None:
        canvas = Canvas(60, 14, T.OBSIDIAN)
        DP.draw_usage(canvas.view(), 0, 0, 60, 14, summary(920_000), [], self.cfg, time.time())
        text = "\n".join("".join(c[0] for c in canvas.cells[y * 60:(y + 1) * 60]) for y in range(14))
        self.assertIn("92% of 5h budget", text)
        canvas = Canvas(60, 14, T.OBSIDIAN)
        DP.draw_usage(canvas.view(), 0, 0, 60, 14, summary(920_000), [], notify.load_config(), time.time())
        text = "\n".join("".join(c[0] for c in canvas.cells[y * 60:(y + 1) * 60]) for y in range(14))
        self.assertNotIn("budget", text)


# ── the phone (opt-in) ───────────────────────────────────────────────
class Inbox(http.server.BaseHTTPRequestHandler):
    got: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        Inbox.got.append({"path": self.path, "body": body, "headers": {k.lower(): v for k, v in self.headers.items()}})
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a) -> None:
        pass


NOTICE = dict(key="needs:T-0042", kind="needs_owner", to="owner", level="critical", title="T-0042 is held for you (strike 2)",
              body="Secret refactor of the billing parser in /srv/private/work", project="alpha", ts=0)


class T30_Phone(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Inbox)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/nyxus-topic"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self) -> None:
        Inbox.got.clear()

    def push(self, phone: dict | None, n: dict = NOTICE) -> notify.Dispatcher:
        cfg = notify.load_config()
        if phone is not None:
            cfg["phone"].update(phone)
        d = notify.Dispatcher(cfg)
        d.deliver([dict(n)], time.time())
        wait(lambda: all(r["ok"] is not None for r in d.phoned), 10)
        return d

    def test_off_by_default_nothing_leaves(self) -> None:
        cfg = notify.load_config()
        self.assertEqual((cfg["phone"]["enabled"], cfg["phone"]["url"]), (False, ""))
        d = self.push(None)
        self.assertEqual(len(d.sent), 1, "the desktop notice still goes out")
        self.assertEqual((d.phoned, Inbox.got), ([], []))
        d = self.push({"url": self.url})               # an address alone is not consent
        self.assertEqual((d.phoned, Inbox.got), ([], []))

    def test_minimal_message_carries_no_project_task_or_path(self) -> None:
        d = self.push({"enabled": True, "url": self.url, "token": "tk_test"})
        self.assertEqual([r["ok"] for r in d.phoned], [True])
        self.assertEqual(len(Inbox.got), 1)
        got = Inbox.got[0]
        self.assertEqual((got["path"], got["body"], got["headers"]["title"]),
                         ("/nyxus-topic", "a task is held for you", "Nyxus board needs you"))
        self.assertEqual(got["headers"]["authorization"], "Bearer tk_test")
        everything = json.dumps(got)
        for private in ("alpha", "T-0042", "billing", "/srv/private/", "strike"):
            self.assertNotIn(private, everything)

    def test_project_and_full_detail_are_the_owners_choice(self) -> None:
        self.push({"enabled": True, "url": self.url, "detail": "project"})
        self.assertEqual(Inbox.got[-1]["body"], "alpha: a task is held for you")
        self.push({"enabled": True, "url": self.url, "detail": "full"})
        self.assertIn("billing parser", Inbox.got[-1]["body"])
        self.assertIn("T-0042", Inbox.got[-1]["headers"]["title"])

    def test_only_the_chosen_levels_are_pushed(self) -> None:
        self.push({"enabled": True, "url": self.url}, dict(NOTICE, level="warn", key="w:1"))
        self.assertEqual(Inbox.got, [])
        self.push({"enabled": True, "url": self.url, "levels": ["critical", "warn"]}, dict(NOTICE, level="warn", key="w:2"))
        self.assertEqual(len(Inbox.got), 1)

    def test_locked_project_is_never_pushed(self) -> None:
        d = self.push({"enabled": True, "url": self.url, "detail": "full"}, dict(NOTICE, project="vault-secret", key="k:1"))
        self.assertEqual((d.phoned, Inbox.got), ([], []))

    def test_address_rules(self) -> None:
        ok, bad = notify.phone_url_problem, self.assertTrue
        self.assertEqual(ok("https://push.example.org/topic"), "")
        self.assertEqual(ok("http://127.0.0.1:8080/t"), "")
        self.assertEqual(ok("http://192.168.1.20/t"), "")
        self.assertEqual(ok("http://phone-relay.lan/t"), "")
        bad(ok("http://push.example.org/topic"), "plain http to the internet would send the notice in the clear")
        bad(ok("http://8.8.8.8/t"))
        bad(ok("https://user:secret@push.example.org/t"), "no passwords in the address")
        bad(ok("ftp://x/y"))
        bad(ok("not a url"))
        d = self.push({"enabled": True, "url": "http://push.example.org/topic"})
        self.assertEqual(d.phoned, [], "a refused address is never contacted")

    def test_unreachable_phone_never_stops_the_desktop_notice(self) -> None:
        d = self.push({"enabled": True, "url": "http://127.0.0.1:9/closed"})
        self.assertEqual(len(d.sent), 1)
        self.assertEqual([r["ok"] for r in d.phoned], [False])


# ── layout: evenly spread, nothing crammed, nothing empty ────────────
def panels_of(rows: list[str]) -> list[dict]:
    """Every bordered panel on screen: title, position, and its interior rows."""
    out = []
    for y, line in enumerate(rows):
        x = line.find("╭")
        while x >= 0:
            x2 = line.find("╮", x)
            y2 = next((yy for yy in range(y + 1, len(rows)) if rows[yy][x] == "╰"), None)
            if x2 > 0 and y2:
                title = line[x + 1:x2].replace("▸", " ").strip("─ ").split("─")[0].strip()
                inner = [rows[yy][x + 1:x2] for yy in range(y + 1, y2)]
                out.append({"title": title, "x": x, "y": y, "w": x2 - x + 1, "h": y2 - y + 1, "inner": inner})
            x = line.find("╭", (x2 if x2 > 0 else x) + 1)
    return out


class T40_Layout(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rig = Rig()
        cls.rig.vitals = FakeVitals()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rig.close()

    def test_spread_shares_rows_by_need(self) -> None:
        mins = {"a": 3, "b": 3, "log": 2}
        self.assertEqual(DP.spread(20, ["a", "b", "log"], mins, {"a": 5, "b": 9, "log": 2}, "log"), {"a": 5, "b": 9, "log": 6})
        self.assertEqual(DP.spread(10, ["a", "b", "log"], mins, {"a": 9, "b": 9, "log": 2}, "log"), {"a": 4, "b": 4, "log": 2})
        self.assertEqual(sum(DP.spread(5, ["a", "b", "log"], mins, {}, "log").values()), 5, "too small: shaved, never negative")
        self.assertTrue(all(v >= 0 for v in DP.spread(1, ["a", "b", "log"], mins, {}, "log").values()))

    def test_every_size_tiles_the_screen_with_no_gap_and_no_overlap(self) -> None:
        for w, h in SIZES:
            with self.subTest(size=f"{w}x{h}"):
                rows = shot(self.rig, w, h)
                ps = panels_of(rows)
                titles = [p["title"].split("  ")[0] for p in ps]
                for want in ("PROJECTS", "SYSTEM", "AGENTS & LANES", "MESSAGE BOARD"):
                    self.assertIn(want, titles, "\n".join(rows))
                cols: dict[int, list[dict]] = {}
                for p in ps:
                    cols.setdefault(p["x"], []).append(p)
                self.assertIn(len(cols), (2, 3), f"columns at {sorted(cols)}")
                for x, col in cols.items():
                    col.sort(key=lambda p: p["y"])
                    self.assertEqual(col[0]["y"], 2, f"column at x={x} starts under the header")
                    for a, b in zip(col, col[1:]):
                        self.assertEqual(a["y"] + a["h"], b["y"], f"{a['title']} → {b['title']}: panels meet exactly")
                    self.assertEqual(col[-1]["y"] + col[-1]["h"], h - 1, f"column at x={x} ends on the footer")
                    self.assertEqual(len({p["w"] for p in col}), 1, "one width per column")
                xs = sorted(cols)
                for a, b in zip(xs, xs[1:]):
                    self.assertEqual(a + cols[a][0]["w"] + 1, b, "columns sit side by side with one cell between")
                self.assertEqual(xs[-1] + cols[xs[-1]][0]["w"], w - 1, "the last column reaches the right edge")

    def test_no_panel_is_mostly_empty_and_none_is_crammed(self) -> None:
        """The complaint this pass answers: nothing crammed to the top with a blank slab under it."""
        for w, h in SIZES:
            with self.subTest(size=f"{w}x{h}"):
                rows = shot(self.rig, w, h)
                for p in panels_of(rows):
                    inner = p["inner"]
                    if len(inner) < 4:
                        continue
                    used = [bool(r.strip()) for r in inner]
                    tail = 0
                    while tail < len(used) and not used[-1 - tail]:
                        tail += 1
                    longest = run = 0
                    for u in used:
                        run = 0 if u else run + 1
                        longest = max(longest, run)
                    name = p["title"] or "?"
                    self.assertLessEqual(tail, 3, f"{name} at {w}x{h} ends with {tail} blank rows:\n" + "\n".join(inner))
                    self.assertLessEqual(longest, max(3, len(inner) // 4),
                                         f"{name} at {w}x{h} has a blank slab of {longest} rows:\n" + "\n".join(inner))
                    lower = used[len(used) // 2:]
                    self.assertTrue(any(lower), f"{name} at {w}x{h} is crammed into its top half")

    def test_stage_queue_fills_its_panel_too(self) -> None:
        self.rig.ck.command("deck")
        try:
            for w, h in SIZES:
                with self.subTest(size=f"{w}x{h}"):
                    rows = shot(self.rig, w, h)
                    q = next(p for p in panels_of(rows) if p["title"].startswith("STAGE QUEUE"))
                    text = "\n".join(q["inner"])
                    heads = next(r for r in q["inner"] if "LANDED" in r)
                    full = ("STAGED / QUEUED", "BUILDING", "STAGE 1 VERIFY", "STAGE 2 HEAD", "LANDED")
                    brief = ("QUEUE", "BUILD", "VERIFY", "HEAD", "LANDED")          # the same five, when columns are narrow
                    at = [heads.find(a) if a in heads else heads.find(b) for a, b in zip(full, brief)]
                    self.assertTrue(all(x >= 0 for x in at) and at == sorted(at), f"five columns, in order: {heads!r}")
                    if w >= 160:
                        self.assertTrue(all(a in heads for a in full), heads)
                    for line in q["inner"]:
                        self.assertEqual(len(line), q["w"] - 2, "nothing is drawn past the panel's edge")
                    used = [bool(r.strip()) for r in q["inner"]]
                    tail = 0
                    while not used[-1 - tail]:
                        tail += 1
                    self.assertLessEqual(tail, 3, text)
                    if h >= 40:
                        self.assertIn("LANE LOAD", text)
                        self.assertIn("JUST MOVED", text)
        finally:
            self.rig.ck.command("deck")
            self.rig.ck.tab = "all"

    def test_header_and_system_panel_show_the_network(self) -> None:
        rows = shot(self.rig, 200, 54)
        self.assertIn("net ● online", rows[0])
        sysp = "\n".join(next(p for p in panels_of(rows) if p["title"].startswith("SYSTEM"))["inner"])
        for needle in ("NET", "● ONLINE", "wlan0", "↓ 1.5 MB/s", "↑ 240 kB/s", "CPU", " 37%", "61°C", "MEM", "9.5 / 32 G",
                       "DISK", "free", "GPU", "48°C", "VRAM 2.0/8G"):
            self.assertIn(needle, sysp)
        for state, word in (("offline", "net ○ offline"), ("limited", "net ● no internet"), ("portal", "net ● sign-in")):
            self.rig.vitals = FakeVitals(state)
            try:
                head = shot(self.rig, 200, 54)[0]
                self.assertIn(word.split()[0] + " " + word.split()[1], head)
                self.assertIn(V.NET_WORDS[state].lower(), head)
            finally:
                self.rig.vitals = FakeVitals()
        narrow = shot(self.rig, 112, 34)[0]
        self.assertIn("net ● online", narrow, "the network word is the last thing a narrow header gives up")

    def test_before_the_first_reading_the_panel_says_so(self) -> None:
        class Empty:
            snap: dict = {}
        self.rig.vitals = Empty()
        try:
            rows = shot(self.rig, 200, 54)
            self.assertIn("reading…", "\n".join(rows))
        finally:
            self.rig.vitals = FakeVitals()

    def test_agent_rows_never_run_under_their_buttons(self) -> None:
        for w, h in SIZES:
            with self.subTest(size=f"{w}x{h}"):
                row = next(r for r in shot(self.rig, w, h) if "builder-fable-1" in r and "[Jump]" in r)
                self.assertIn("[Nudge] [Jump]", row)
                self.assertIn("T-0002", row)
                seg = row[row.index("builder-fable-1"):row.index("[Nudge]")]
                self.assertTrue(seg.endswith(" "), f"text touches the buttons: {seg!r}")

    def test_activity_log_never_shows_a_token(self) -> None:
        e = {"event_type": "UNLOCK_TOKEN_MINTED", "entity_id": "unlk_tZvBUr26AXTOb7eM4lanC6_A", "id": 1}
        self.assertEqual(DP.event_ref(e), "token")
        self.assertEqual(DP.event_ref({"event_type": "TASK_LANDED", "entity_id": "T-0001"}), "T-0001")
        self.assertEqual(DP.event_ref({"event_type": "ODD", "entity_id": "x" * 40}), "", "anything long and opaque is not drawn")
        snap = {"fetched": True, "alerts": {"total": 0, "by_sev": {}, "top": []},
                "raw": {"events": [dict(e, created_at="2026-12-20T10:00:00Z")]}}
        canvas = Canvas(60, 12, T.OBSIDIAN)
        DP.draw_activity(canvas.view(), 0, 0, 60, 12, snap, time.time())
        text = "".join(c[0] for c in canvas.cells)
        self.assertIn("unlock token minted", text)
        self.assertNotIn("unlk_", text)


# ── tmux: agents that outlive their window ───────────────────────────
TMUX = shutil.which("tmux")


@unittest.skipUnless(TMUX, "tmux is not installed: the survive-logout option is simply not offered")
class T50_Tmux(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.old = os.environ.get("NYXUS_BOARD32_TMUX")
        os.environ["NYXUS_BOARD32_TMUX"] = TMUX
        cls.sock = os.environ["NYXUS_BOARD32_TMUX_SOCKET"]
        assert cls.sock.startswith("nyxus-test-"), "the tests must never use the board's real tmux server"
        cls.pids: list[int] = []

    @classmethod
    def tearDownClass(cls) -> None:
        for pid in cls.pids:
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except (OSError, ChildProcessError):
                pass
        subprocess.run([TMUX, "-L", cls.sock, "kill-server"], capture_output=True)   # our own server, by its private name
        os.environ["NYXUS_BOARD32_TMUX"] = cls.old if cls.old is not None else "off"

    def project(self, name: str = "alpha"):
        from nyxus_board32 import projects as P
        return next(p for p in P.merge(P.list_vault(), [], P.Policy(), {}) if p.name == name)

    def window(self, argv: list[str]) -> int:
        """Stand in for the Ghostty window: run its command on a pty of our own. Returns the pid."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe(argv[0], argv, dict(W.env, TERM="xterm-256color", NYXUS_BOARD32_TMUX=TMUX))
        self.pids.append(pid)
        threading.Thread(target=self._drain, args=(fd,), daemon=True).start()
        return pid

    @staticmethod
    def _drain(fd: int) -> None:
        try:
            while os.read(fd, 65536):
                pass
        except OSError:
            pass

    def test_plan_wraps_the_runner_in_a_session_only_when_asked(self) -> None:
        import shlex
        p = self.project()
        e = agents.BY_KEY["jailshell"]
        plain = shlex.split(agents.plan(e, p).command)
        self.assertNotIn("new-session", plain)
        pl = agents.plan(e, p, persist=True)
        argv = shlex.split(pl.command)
        self.assertTrue(pl.persist)
        i = argv.index("-e")
        self.assertEqual(argv[i + 1:i + 12], [TMUX, "-L", self.sock, "-f", agents.TMUX_CONF, "new-session", "-A", "-s",
                                             "nyxus-alpha-jailshell", "-c", p.path])
        runner = argv[i + 12:]
        self.assertEqual(runner[0], agents.RUNNER)
        self.assertEqual(runner[runner.index("--sandbox") + 1], "jail", "the jail is inside the session, exactly as before")
        self.assertEqual(runner[runner.index("--tmux") + 1], "nyxus-alpha-jailshell")
        self.assertLess(runner.index("--tmux"), runner.index("--"))
        self.assertNotIn("new-session", agents.plan(agents.BY_KEY["terminal"], p, persist=True).command, "your own terminal is left alone")
        locked = agents.plan(e, self.project("vault-secret"), persist=True)
        self.assertFalse(locked.ok)
        self.assertEqual(locked.command, "")
        self.assertEqual(agents.tmux_session("my.proj:x", "fable-2"), "nyxus-my_proj_x-fable-2")
        os.environ["NYXUS_BOARD32_TMUX"] = "off"
        try:
            off = agents.plan(e, p, persist=True)
            self.assertFalse(off.persist)
            self.assertNotIn("new-session", off.command)
        finally:
            os.environ["NYXUS_BOARD32_TMUX"] = TMUX

    def test_bundled_settings_load_cleanly(self) -> None:
        r = subprocess.run([TMUX, "-L", self.sock + "-conf", "-f", agents.TMUX_CONF, "start-server", ";", "show-options", "-g",
                            "status", ";", "show-options", "-s", "extended-keys", ";", "kill-server"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.stderr.strip(), "", "tmux reported a problem with share/tmux-agent.conf")
        self.assertIn("status off", r.stdout)
        self.assertIn("extended-keys on", r.stdout)

    def test_agent_survives_its_window_and_attach_finds_it_again(self) -> None:
        import shlex
        p = self.project("gamma")
        role, name = "sleeper", agents.tmux_session("gamma", "sleeper")
        marker = os.path.join(W.tmp, "tmux-agent-marker")
        runner = [agents.RUNNER, "--role", role, "--project", "gamma", "--dir", p.path, "--sandbox", "jail", "--profile", "none",
                  "--tmux", name, "--", "/bin/sh", "-c", "echo started > .agent-started; exec sleep 600"]
        client = self.window([*agents.tmux_base(), "new-session", "-A", "-s", name, "-c", p.path, *runner])

        def rec() -> dict | None:
            try:
                with open(agents.session_path("gamma", role)) as f:
                    return json.load(f)
            except (OSError, ValueError):
                return None
        self.assertTrue(wait(lambda: rec() and os.path.exists(os.path.join(p.path, ".agent-started")), 20), "the agent started")
        s = rec()
        self.assertEqual((s["tmux"], s["sandbox"], s["ended"]), (name, "jail", None))
        self.assertTrue(wait(lambda: agents.tmux_sessions().get(name) == 1, 10), agents.tmux_sessions())

        def tree(pid: int) -> list[str]:
            out = []
            try:
                with open(f"/proc/{pid}/task/{pid}/children") as f:
                    kids = [int(x) for x in f.read().split()]
            except OSError:
                return out
            for k in kids:
                try:
                    with open(f"/proc/{k}/comm") as f:
                        out.append(f.read().strip())
                except OSError:
                    pass
                out += tree(k)
            return out
        self.assertTrue(wait(lambda: "bwrap" in tree(s["pid"]), 10), f"the agent runs under bwrap inside the session: {tree(s['pid'])}")

        # The window goes away the hard way (what a logout does to it).
        os.kill(client, signal.SIGKILL)
        os.waitpid(client, 0)
        self.pids.remove(client)
        self.assertTrue(wait(lambda: agents.tmux_sessions().get(name) == 0, 10), "the session is still there, with no window")
        time.sleep(1.0)
        self.assertTrue(agents._alive(s["pid"], s["started"]), "the agent kept running")
        self.assertIsNone(rec()["ended"])

        # The board sees a running agent with no window and offers Attach.
        tr = agents.Tracker()
        tr.sessions, tr.windows, tr.tmux = agents.load_sessions(), {}, agents.tmux_sessions()
        self.assertTrue(tr.running("gamma", role))
        self.assertTrue(tr.detached("gamma", role))
        cmd = shlex.split(agents.attach_command(p, role))
        self.assertEqual(cmd[cmd.index("-e") + 1:], [*agents.tmux_base(), "attach-session", "-t", "=" + name])
        again = self.window(cmd[cmd.index("-e") + 1:])
        self.assertTrue(wait(lambda: agents.tmux_sessions().get(name) == 1, 10), "a new window is looking at the same agent")
        tr.tmux = agents.tmux_sessions()
        self.assertFalse(tr.detached("gamma", role), "with a window looking at it, it is Jump again, not Attach")
        self.assertEqual(rec()["pid"], s["pid"], "attaching did not start a second agent")

        # Launching the same role again attaches instead of running it twice.
        third = self.window([*agents.tmux_base(), "new-session", "-A", "-s", name, "-c", p.path, *runner])
        self.assertTrue(wait(lambda: agents.tmux_sessions().get(name) == 2, 10))
        self.assertEqual(rec()["pid"], s["pid"])
        self.assertEqual(list(agents.tmux_sessions()), [name], "still exactly one session")
        for pid in (again, third):
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            self.pids.remove(pid)
        subprocess.run([TMUX, "-L", self.sock, "kill-session", "-t", "=" + name], capture_output=True, text=True)
        self.assertTrue(wait(lambda: not agents._alive(s["pid"], s["started"]), 10), "ending the session ends the agent")

    def test_cockpit_offers_attach_and_remembers_the_choice(self) -> None:
        rig = Rig()
        rig.vitals = FakeVitals()
        try:
            self.assertTrue(rig.ck.persist, "survive-logout is on by default when tmux is there")
            rig.keys("l")
            s = "\n".join(shot(rig, 200, 54))
            self.assertIn("[T] Survive logout (tmux): on", s)
            rig.keys("t")
            self.assertIn("[T] Survive logout (tmux): off", "\n".join(shot(rig, 200, 54)))
            self.assertFalse(rig.ck.persist)
            from nyxus_board32.library import load_state
            self.assertEqual(load_state()["@board"], {"persist": False}, "the choice is remembered")
            rig.keys("t", "\x1b")
            # A running agent in tmux with no window: the row says Attach, and clicking it opens a window onto it.
            rig.open_project("gamma")
            name = agents.tmux_session("gamma", "ghost")
            base.put(agents.session_path("gamma", "ghost"), json.dumps(
                {"project": "gamma", "role": "ghost", "dir": os.path.join(W.vault, "gamma"), "sandbox": "jail", "profile": "none",
                 "kind": "", "argv": ["x"], "title": agents.window_title("gamma", "ghost"), "pid": os.getpid(),
                 "started": time.time(), "ended": None, "rc": None, "tmux": name}))
            real = agents.tmux_sessions
            agents.tmux_sessions = lambda: {name: 0}
            try:
                rig.ck.tracker.poke()
                rig.sync(lambda: rig.ck.tracker.detached("gamma", "ghost") and any(r["key"] == "s:ghost" for r in rig.ck.rows))
                s = "\n".join(shot(rig, 200, 54))
                self.assertIn("[Attach]", s)
                before = len(W.dryrun())
                rig.click("[Attach]")
                new = W.dryrun()[before:]
                self.assertTrue(any("attach-session -t =" + name in line and "--title=NYXUS-AGENT:gamma:ghost" in line for line in new), new)
                self.assertFalse(any("new-session" in line for line in new), "attach never starts a second agent")
            finally:
                agents.tmux_sessions = real
                os.unlink(agents.session_path("gamma", "ghost"))
        finally:
            rig.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
