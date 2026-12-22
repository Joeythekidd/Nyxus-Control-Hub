#!/usr/bin/env python3
"""Nyxus Pocket, the phone companion, proven against a temporary board.

    python3 tests/test_pocket.py [-v]

The server runs on 127.0.0.1 on a free port, over the same throwaway world
as the cockpit tests. Nothing here contacts Tailscale or any other service.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_cockpit_v2 as base  # noqa: E402  (builds the temporary world)
from cockpit_env import git, put  # noqa: E402
from test_cockpit_v2 import W, feed, wait  # noqa: E402

from nyxus_board32 import agents, pocket, pocket_rich  # noqa: E402

PIN = "plum-rain-42"


def setUpModule() -> None:
    W.open()


def tearDownModule() -> None:
    W.close()


class T10_Pieces(unittest.TestCase):
    def test_pin_is_stored_only_as_a_salted_hash(self) -> None:
        h = pocket.hash_pin(PIN)
        self.assertNotIn(PIN, json.dumps(h))
        self.assertNotEqual(h["scrypt"], pocket.hash_pin(PIN)["scrypt"], "a fresh salt every time")
        self.assertTrue(pocket.check_pin(PIN, h))
        self.assertFalse(pocket.check_pin(PIN + "x", h))
        self.assertFalse(pocket.check_pin(PIN, None))
        self.assertFalse(pocket.check_pin(PIN, {"scrypt": "zz", "salt": "not hex"}))

    def test_pin_rules(self) -> None:
        self.assertTrue(pocket.pin_problem("12345"))
        self.assertTrue(pocket.pin_problem("123456"))
        self.assertTrue(pocket.pin_problem("aaaaaaa"))
        self.assertEqual(pocket.pin_problem(PIN), "")

    def test_it_only_ever_listens_on_this_machine(self) -> None:
        self.assertEqual(pocket.listen_problem("127.0.0.1:8377"), "")
        for bad in ("0.0.0.0:8377", "192.168.1.5:8377", ":8377", "100.64.0.1:8377", "127.0.0.1:http"):
            self.assertTrue(pocket.listen_problem(bad), bad)

    def test_host_names_it_answers_to(self) -> None:
        for good in ("127.0.0.1:8377", "localhost:8377", "[::1]:8377", "box.tail1234.ts.net", "box.tail1234.ts.net:443"):
            self.assertTrue(pocket.host_ok(good, []), good)
        for bad in ("evil.example", "127.0.0.1.evil.example", "ts.net.evil.example", ""):
            self.assertFalse(pocket.host_ok(bad, []), bad)
        self.assertTrue(pocket.host_ok("pocket.lan:8377", ["pocket.lan"]))

    def test_wrong_pins_lock_sign_in_and_the_lock_grows(self) -> None:
        now = [1000.0]
        g = pocket.Gate({"pin": pocket.hash_pin(PIN), "session_hours": 1}, clock=lambda: now[0])
        for _ in range(pocket.TRIES - 1):
            self.assertEqual(g.sign_in("nope"), (None, "wrong PIN"))
        tok, err = g.sign_in("nope")
        self.assertIsNone(tok)
        self.assertIn("locked", err)
        self.assertIsNone(g.sign_in(PIN)[0], "even the right PIN is refused while locked")
        now[0] += pocket.LOCK_BASE + 1
        for _ in range(pocket.TRIES):
            g.sign_in("nope")
        self.assertAlmostEqual(g.locked_for(), 2 * pocket.LOCK_BASE, delta=1, msg="the second lock is twice as long")
        now[0] += 2 * pocket.LOCK_BASE + 1
        tok, err = g.sign_in(PIN)
        self.assertTrue(tok, err)
        self.assertIsNotNone(g.session(tok))
        now[0] += 3601
        self.assertIsNone(g.session(tok), "an idle session ends")

    def test_settings_round_trip_privately(self) -> None:
        d = tempfile.mkdtemp(dir=W.tmp)
        path = os.path.join(d, "pocket.json")
        cfg = pocket.load_config(path)
        self.assertEqual((cfg["pin"], cfg["allow"]), (None, pocket.ALLOW_DEFAULT))
        self.assertEqual(cfg["allow"], {"messages": True, "agents": False, "owner": False},
                         "out of the box the phone may only read and write messages")
        cfg["pin"] = pocket.hash_pin(PIN)
        pocket.save_config(cfg, path)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertTrue(pocket.check_pin(PIN, pocket.load_config(path)["pin"]))

    def test_page_script_is_valid_and_self_contained(self) -> None:
        node = shutil.which("node")
        if node:
            js = os.path.join(W.tmp, "pocket-app.js")
            with open(js, "w") as f:
                f.write(pocket.APP_JS + pocket_rich.POCKET_RICH_JS)
            r = subprocess.run([node, "--check", js], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
        for asset in (pocket.PAGE, pocket.APP_JS, pocket.APP_CSS):
            self.assertNotIn("http://", asset)
            self.assertNotIn("https://", asset, "no CDN, no outside fonts: the page loads nothing from the internet")
        self.assertNotIn("<script>", pocket.PAGE, "no inline script (the CSP forbids it)")
        self.assertNotIn("setAttribute('style'", pocket.APP_JS)
        png = pocket.icon_png(180)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_which_commit_a_task_stands_on(self) -> None:
        built = lambda n, task, sha, cycle=1, **kw: dict({"id": f"TK-{n}", "role": "builder", "task_id": task, "commit_sha": sha,  # noqa: E731
                                                         "cycle_number": cycle, "updated_at": f"2026-03-04T15:{n:02d}:00+00:00"}, **kw)
        tasks = [{"id": "T-1", "state": "LANDED", "landed_commit_sha": "ABCDEF1234", "cycle_number": 1},
                 {"id": "T-2", "state": "LANDED", "landed_commit_sha": None}, {"id": "T-3", "state": "STAGE_1_VERIFY", "cycle_number": 2},
                 {"id": "T-4", "state": "BUILDING", "cycle_number": 2}, {"id": "T-5", "state": "STAGE_2_HEAD"},
                 {"id": "T-6", "state": "HELD", "cycle_number": 1}, {"id": "T-7", "state": "STAGE_1_VERIFY"}, "junk", None]
        tickets = [built(1, "T-1", "1111111"), built(2, "T-2", "2222222"), built(9, "T-3", "3333333", 2), built(8, "T-3", "4444444", 2),
                   built(3, "T-3", "5555555", 1), built(4, "T-4", "6666666", 1), built(5, "T-4", None, 2), built(6, "T-5", "7777777", None),
                   built(7, "T-6", "8888888"), built(10, "T-7", "main; rm -rf /"), built(11, "T-9", "9999999"),
                   {"role": "verifier", "task_id": "T-7", "commit_sha": "aaaaaaa", "cycle_number": 1}, 7]
        self.assertEqual(pocket.task_commits(tasks, tickets),
                         {"T-1": "abcdef1234",      # what landed, not what was handed in
                          "T-3": "3333333",         # this cycle's, and the last one submitted
                          "T-5": "7777777", "T-6": "8888888"})
        self.assertEqual(pocket.task_commits(None, {"error": "x"}), {})

    def test_refuses_to_start_without_a_pin_or_off_loopback(self) -> None:
        env = dict(W.env, NYXUS_BOARD32_POCKET=os.path.join(W.tmp, "no-such-pocket.json"))
        cmd = [os.path.join(base.ROOT, "bin", "nyxus-board-32"), "--pocket"]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("no PIN is set", r.stderr)
        path = os.path.join(W.tmp, "pocket-wide.json")
        pocket.save_config({"pin": pocket.hash_pin(PIN), "listen": "0.0.0.0:8377"}, path)
        r = subprocess.run(cmd, env=dict(env, NYXUS_BOARD32_POCKET=path), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("127.0.0.1", r.stderr)


class Phone:
    """A minimal browser: one cookie jar, the CSRF header, JSON in and out."""

    def __init__(self, port: int, host: str = "127.0.0.1"):
        self.port, self.host = port, host
        self.cookie = ""
        self.csrf = ""

    def req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": f"{self.host}:{self.port}"}
        if self.cookie:
            h["Cookie"] = self.cookie
        if body is not None:
            h["Content-Type"] = "application/json"
            if self.csrf:
                h["X-Nyxus-Csrf"] = self.csrf
        h.update(headers or {})
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        raw = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        if "set-cookie" in hdrs:
            self.cookie = hdrs["set-cookie"].split(";")[0]
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"_raw": raw.decode("utf-8", "replace")}
        return r.status, data, hdrs

    def login(self, pin: str = PIN) -> dict:
        st, d, _ = self.req("POST", "/api/login", {"pin": pin})
        if st == 200:
            self.csrf = d["csrf"]
        return d

    def get(self, path: str) -> dict:
        return self.req("GET", path)[1]

    def post(self, path: str, body: dict) -> dict:
        return self.req("POST", path, body)[1]

    def owner(self, kind: str, code: str | None = None, **params) -> dict:
        """Play the Owner on the phone: start, read the board's code off the answer, type it."""
        r = self.post("/api/owner/start", dict(kind=kind, **params))
        if r.get("state") != "need_code":
            return r
        return self.post("/api/owner/code", {"id": r["id"], "code": r["code"] if code is None else code})


class ServerCase(unittest.TestCase):
    """The real server on a free port, over the temporary board, with one phone signed in."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = pocket.load_config(os.path.join(W.tmp, "absent.json"))
        cls.cfg.update(pin=pocket.hash_pin(PIN), listen="127.0.0.1:0")
        cls.desk = pocket.Desk("alpha")
        cls.srv = pocket.serve(cls.cfg, cls.desk)
        cls.srv.pocket.audit_path = os.path.join(W.tmp, "pocket-audit.log")
        cls.port = cls.srv.server_address[1]
        cls.desk.start()
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.phone = Phone(cls.port)
        cls.phone.login()
        wait(lambda: any(r["key"] == "builder-fable-1" for r in cls.desk.ck.rows), 20)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.pocket.close()
        cls.desk.stop()

    def setUp(self) -> None:
        self.cfg["allow"] = dict(pocket.ALLOW_DEFAULT)
        self.cfg["allow_logins"] = []
        self.phone.get("/api/state?project=alpha")


class T20_Server(ServerCase):
    def test_page_assets_and_security_headers(self) -> None:
        st, d, h = Phone(self.port).req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn('<script src="/app.js">', d["_raw"])
        self.assertIn("default-src 'self'", h["content-security-policy"])
        self.assertEqual((h["x-frame-options"], h["cache-control"], h["referrer-policy"]), ("DENY", "no-store", "no-referrer"))
        for path, ctype in (("/app.js", "text/javascript"), ("/app.css", "text/css"), ("/manifest.webmanifest", "application/manifest+json"),
                            ("/icon.png", "image/png")):
            st, _, h = Phone(self.port).req("GET", path)
            self.assertEqual((st, h["content-type"].split(";")[0]), (200, ctype), path)

    def test_nothing_without_sign_in(self) -> None:
        anon = Phone(self.port)
        for path in ("/api/state", "/api/feed", "/api/root?id=ROOT-0001"):
            self.assertEqual(anon.req("GET", path)[0], 401, path)
        self.assertEqual(anon.req("POST", "/api/owner/start", {"kind": "post", "body": "hi"})[0], 401)
        self.assertEqual(anon.req("POST", "/api/agent/launch", {"key": "codex"})[0], 401)
        self.assertEqual(anon.get("/api/session")["signed_in"], False)

    def test_wrong_pin_is_refused_and_audited_without_the_pin(self) -> None:
        stranger = Phone(self.port)
        st, d, _ = stranger.req("POST", "/api/login", {"pin": "guess-1234"})
        self.assertEqual((st, d["error"]), (403, "wrong PIN"))
        self.srv.pocket.gate.fails = 0
        with open(self.srv.pocket.audit_path) as f:
            log = f.read()
        self.assertIn('"action": "sign-in"', log)
        self.assertNotIn("guess-1234", log)
        self.assertNotIn(PIN, log)

    def test_foreign_host_origin_and_missing_csrf_are_refused(self) -> None:
        evil = Phone(self.port, host="evil.example")
        evil.cookie, evil.csrf = self.phone.cookie, self.phone.csrf
        self.assertEqual(evil.req("GET", "/api/state")[0], 403, "DNS rebinding: an unknown Host is not answered")
        st, d, _ = self.phone.req("POST", "/api/owner/start", {"kind": "post", "body": "x"}, {"Origin": "https://evil.example"})
        self.assertEqual((st, d["error"]), (403, "cross-site request"))
        st, _, _ = self.phone.req("POST", "/api/owner/start", {"kind": "post", "body": "x"}, {"Origin": "null"})
        self.assertEqual(st, 403)
        no_csrf = Phone(self.port)
        no_csrf.cookie = self.phone.cookie
        st, d, _ = no_csrf.req("POST", "/api/owner/start", {"kind": "post", "body": "x"})
        self.assertEqual(st, 403)
        ok = Phone(self.port, host="box.tail1234.ts.net")
        ok.cookie, ok.csrf = self.phone.cookie, self.phone.csrf
        st, _, _ = ok.req("GET", "/api/state", headers={"Origin": "https://box.tail1234.ts.net"})
        self.assertEqual(st, 200, "the tailnet name is accepted")

    def test_tailscale_account_list(self) -> None:
        self.cfg["allow_logins"] = ["owner@example.com"]
        st, d, _ = self.phone.req("GET", "/api/state")
        self.assertEqual(st, 403)
        st, _, _ = self.phone.req("GET", "/api/state", headers={"Tailscale-User-Login": "Owner@Example.com"})
        self.assertEqual(st, 200)

    def test_state_has_the_board_and_never_a_token_or_locked_detail(self) -> None:
        tok = W.fb.owner("owner", "unlock", "--project", "alpha", "--action", "unlock_path", "--target", "src/app.py",
                         "--reason", "pocket test", "--ttl", "30m", "--single-use")
        secret = tok["token"] if isinstance(tok, dict) else ""
        self.assertTrue(secret)
        self.desk.board.refresh()
        wait(lambda: self.desk.board.snap.get("tokens"), 15)
        st = self.phone.get("/api/state?project=alpha")
        self.assertEqual(st["project"]["name"], "alpha")
        self.assertEqual(st["head"]["agent"], "head-test-1")
        self.assertIn("builder-fable-1", [a["name"] for a in st["agents"]])
        self.assertGreaterEqual(st["counts"].get("LANDED", 0), 1)
        self.assertEqual(sorted(st["deck"]["cols"]), ["building", "head", "landed", "staged", "verify"])
        locked_proj = next(p for p in st["projects"] if p["name"] == "vault-secret")
        self.assertEqual((locked_proj["locked"], locked_proj["sandbox"], locked_proj["running"]), (True, "", 0))
        everything = json.dumps(st) + json.dumps(self.phone.get("/api/feed?tab=all"))
        self.assertNotIn(secret, everything)
        self.assertNotIn("unlk_", everything)
        locked = self.phone.get("/api/state?project=vault-secret")
        self.assertEqual((locked["project"]["locked"], locked["agents"], locked["catalog"]), (True, [], []))
        self.assertEqual(self.phone.get("/api/feed?tab=all")["messages"], [])

    def test_feed_tabs(self) -> None:
        allm = self.phone.get("/api/feed?tab=all")["messages"]
        self.assertTrue(any("palette half done" in m["body"] for m in allm))
        agent = self.phone.get("/api/feed?tab=agent:builder-fable-1")["messages"]
        self.assertTrue(agent)
        self.assertTrue(all(m["author"] == "builder-fable-1" or "builder-fable-1" in m["body"] or m["task"] for m in agent))

    def test_owner_message_needs_the_boards_code_typed_on_the_phone(self) -> None:
        before = len(feed())
        r = self.phone.post("/api/owner/start", {"kind": "post", "target": "@head", "channel": "owner", "body": "from the phone"})
        self.assertEqual(r["state"], "need_code", r)
        self.assertRegex(r["code"], r"^[0-9A-Za-z]{4,}$")
        self.assertIn("nyx-board post --project alpha --role owner", r["command"])
        self.assertEqual(len(feed()), before, "nothing is posted until the code is typed")
        done = self.phone.post("/api/owner/code", {"id": r["id"], "code": r["code"]})
        self.assertEqual((done["state"], done["ok"]), ("done", True), done)
        self.assertTrue(any(m["body"] == "@head from the phone" and m["author_role"] == "owner" for m in feed()))

    def test_wrong_code_or_cancel_posts_nothing(self) -> None:
        before = len(feed())
        bad = self.phone.owner("post", code="ZZZZ", target="@head", channel="owner", body="should not appear")
        self.assertEqual((bad["state"], bad["ok"]), ("done", False))
        r = self.phone.post("/api/owner/start", {"kind": "post", "target": "@head", "channel": "owner", "body": "cancelled one"})
        self.assertEqual(self.phone.post("/api/owner/cancel", {"id": r["id"]})["ok"], True)
        self.assertEqual(self.phone.post("/api/owner/code", {"id": r["id"], "code": r["code"]})["state"], "done")
        time.sleep(0.5)
        self.assertEqual(len(feed()), before)
        self.assertFalse(any(m["body"] in ("@head should not appear", "@head cancelled one") for m in feed()))

    def test_unknown_recipient_or_channel_is_refused(self) -> None:
        r = self.phone.post("/api/owner/start", {"kind": "post", "target": "@nobody", "channel": "owner", "body": "x"})
        self.assertFalse(r["ok"])
        r = self.phone.post("/api/owner/start", {"kind": "post", "target": "@head", "channel": "sudo", "body": "x"})
        self.assertFalse(r["ok"])

    def test_owner_powers_are_off_until_allowed(self) -> None:
        r = self.phone.post("/api/owner/start", {"kind": "token", "action": "unlock_path", "targets": ["src/a.py"],
                                                  "ttl": "30m", "reason": "test"})
        self.assertFalse(r["ok"])
        self.assertIn("not allowed from the phone", r["error"])
        self.cfg["allow"]["messages"] = False
        r = self.phone.post("/api/owner/start", {"kind": "post", "target": "@head", "channel": "owner", "body": "x"})
        self.assertIn("not allowed from the phone", r["error"])

    def test_token_from_the_phone_never_returns_the_token(self) -> None:
        self.cfg["allow"]["owner"] = True
        r = self.phone.owner("token", action="unlock_path", targets=["quickshell/Theme.qml"], ttl="10m", reason="phone test")
        self.assertEqual((r["state"], r["ok"]), ("done", True), r)
        self.assertEqual(sorted(r), ["command", "error", "id", "ok", "state"], "the board's answer itself is not passed on")
        self.assertNotIn("unlk_", json.dumps(r))
        r = self.phone.post("/api/owner/start", {"kind": "token", "action": "unlock_path", "targets": ["/tmp/x/Projects/vault-secret/a"],
                                                  "ttl": "10m", "reason": "no"})
        self.assertFalse(r["ok"])
        self.assertIn("locked path", r["error"])
        r = self.phone.post("/api/owner/start", {"kind": "token", "action": "rm_rf", "targets": ["a"], "ttl": "10m", "reason": "no"})
        self.assertFalse(r["ok"])

    def test_release_a_held_task(self) -> None:
        self.cfg["allow"]["owner"] = True
        fb, repo = W.fb, os.path.join(W.vault, "alpha")
        held = fb.task("alpha", "Phone held task", specialist="fable", tier="flagship")
        for n in (1, 2):
            fb.strike(held, f"{repo}/wt-ph", (f"builder-fable-p{n}", "claude-fable-5-2"),
                      (f"verifier-sonnet-p{n}", "claude-sonnet-5-5"), specialist="fable")
        self.assertEqual(W.fb.cli("task", "show", held)["state"], "HELD")
        self.desk.board.refresh()
        self.assertTrue(wait(lambda: any(o["id"] == held for o in self.phone.get("/api/state")["owner"]), 20))
        r = self.phone.owner("unhold", task=held, note="released from the phone")
        self.assertEqual((r["state"], r["ok"]), ("done", True), r)
        self.assertIn(f"owner unhold {held}", r["command"])
        self.assertNotEqual(W.fb.cli("task", "show", held)["state"], "HELD")
        r = self.phone.post("/api/owner/start", {"kind": "unhold", "task": "T-9999"})
        self.assertFalse(r["ok"], "only a task that is actually held for you")

    def test_root_scripts_can_be_read_never_run_or_decided(self) -> None:
        fb = W.fb
        script = fb.write_root_script(os.path.join(W.tmp, "pocket-root.sh"), "pocket")
        rs = fb.stage_root("alpha", script, "builder-fable-1", "Pocket test script", W.ids["building"])
        self.desk.board.refresh()
        self.assertTrue(wait(lambda: any(s["id"] == rs["id"] for s in self.phone.get("/api/state")["roots"]), 20))
        r = self.phone.get(f"/api/root?id={rs['id']}")
        self.assertTrue(r["match"], r)
        self.assertEqual(r["actual"], r["pinned"])
        self.assertTrue(any("--dry-run" in ln for ln in r["lines"]))
        self.cfg["allow"]["owner"] = True
        for path in ("/api/root", "/api/root/run", "/api/root/apply", "/api/owner/decide"):
            self.assertEqual(self.phone.req("POST", path, {"id": rs["id"]})[0], 404, path)
        r = self.phone.post("/api/owner/start", {"kind": "decide-root", "id": rs["id"], "decision": "approve"})
        self.assertEqual(r, {"ok": False, "error": "unknown action"})
        self.assertNotIn("sudo", json.dumps(self.phone.get("/api/state")))

    def test_agents_start_in_tmux_only_when_allowed(self) -> None:
        r = self.phone.post("/api/agent/launch", {"key": "codex"})
        self.assertFalse(r["ok"])
        self.assertIn("not allowed from the phone", r["error"])
        self.cfg["allow"]["agents"] = True
        fake = os.path.join(W.tmp, "pocket-bin")
        os.makedirs(fake, exist_ok=True)
        for name in ("codex", "tmux"):
            base.put(os.path.join(fake, name), "#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(fake, name), 0o755)
        old = {k: os.environ.get(k) for k in ("PATH", "NYXUS_BOARD32_TMUX")}
        os.environ["PATH"] = fake + os.pathsep + os.environ["PATH"]
        os.environ["NYXUS_BOARD32_TMUX"] = os.path.join(fake, "tmux")
        try:
            st = self.phone.get("/api/state?project=gamma")
            codex = next(e for e in st["catalog"] if e["key"] == "codex")
            self.assertTrue(codex["ok"], codex)
            self.assertNotIn("terminal", [e["key"] for e in st["catalog"]], "no terminal or file manager from a phone")
            before = len(W.dryrun())
            r = self.phone.post("/api/agent/launch", {"key": "codex"})
            self.assertTrue(r["ok"], r)
            cmd = W.dryrun()[before:]
            self.assertEqual(len(cmd), 1, cmd)
            line = cmd[0]
            self.assertIn("new-session -d -s nyxus-gamma-codex", line)
            self.assertIn("-L " + agents.tmux_socket(), line)
            self.assertIn("nyxus-agent-run", line)
            self.assertIn("--sandbox jail", line)
            self.assertIn("--tmux nyxus-gamma-codex", line)
            self.assertNotIn("ghostty", line, "no window: it runs detached")
            self.assertFalse(self.phone.post("/api/agent/launch", {"key": "terminal"})["ok"])
            self.assertFalse(self.phone.post("/api/agent/launch", {"key": "files"})["ok"])
            self.assertFalse(self.phone.get("/api/state?project=vault-secret")["catalog"])
            self.assertFalse(self.phone.post("/api/agent/launch", {"key": "codex"})["ok"], "locked project: nothing starts")
            self.phone.get("/api/state?project=gamma")
            r = self.phone.post("/api/agent/stop", {"role": "codex"})
            self.assertEqual(r.get("error"), "not found", "stop needs an explicit confirm")
            r = self.phone.post("/api/agent/stop", {"role": "codex", "confirm": True})
            self.assertFalse(r["ok"], "only an agent recorded as running in its own tmux session can be stopped")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        with open(self.srv.pocket.audit_path) as f:
            log = [json.loads(line) for line in f]
        self.assertTrue(any(e["action"] == "agent:launch" and e["ok"] for e in log))

    def test_nudge_writes_a_wake_event(self) -> None:
        from nyxus_board32 import notify
        self.cfg["allow"]["agents"] = True
        since = time.time_ns()
        r = self.phone.post("/api/agent/nudge", {"key": "builder-fable-1"})
        self.assertTrue(r["ok"], r)
        self.assertEqual([(e["to"], e["kind"]) for e in notify.read_wake("alpha", since)], [("agent:builder-fable-1", "nudge")])

    def test_refused_posts_leave_the_connection_clean(self) -> None:
        """A refused request's body is still read, so a kept-alive connection stays in step."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            for _ in range(3):
                c.request("POST", "/api/owner/start", json.dumps({"kind": "post", "body": "x" * 200}),
                          {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"})
                r = c.getresponse()
                r.read()
                self.assertEqual(r.status, 401)
            c.request("GET", "/api/session", headers={"Host": f"127.0.0.1:{self.port}"})
            r = c.getresponse()
            self.assertEqual((r.status, json.loads(r.read())["signed_in"]), (200, False))
            c.request("POST", "/api/login", "x" * (pocket.MAX_BODY + 10),
                      {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"})
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 400, "an oversized body is refused")
        finally:
            c.close()

    def test_sign_out(self) -> None:
        p = Phone(self.port)
        p.login()
        self.assertEqual(p.req("GET", "/api/state")[0], 200)
        p.post("/api/logout", {})
        p.cookie = p.cookie or ""
        self.assertEqual(p.req("GET", "/api/state")[0], 401)


# Just enough of a browser for the page's own script: it draws into plain objects and asks the running server.
PAGE_RUNNER = r"""
'use strict';
const fs = require('fs'), vm = require('vm');
const [script, base, cookie, task] = process.argv.slice(2);
const bare = (html) => html.replace(/<[^>]*>/g, '');
class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.className = ''; this.scrollTop = 0; this.on = {}; this.css = {}; this.dataset = {};
    this.style = {setProperty: (k, v) => { this.css[k] = v; }}; }
  appendChild(k) { this.kids.push(k); return k; }
  replaceChildren(...kids) { this.kids = kids; }
  addEventListener(name, fn) { this.on[name] = fn; }
  set innerHTML(v) { this.html = v; this.kids = []; }
  get innerHTML() { return this.html; }
  set textContent(v) { this.html = undefined; this.kids = [{textContent: String(v)}]; }
  get textContent() { return this.html !== undefined ? bare(this.html) : this.kids.map((k) => k.textContent).join(''); }
  find(ok) { if (ok(this)) return this; for (const k of this.kids) { const hit = k.find && k.find(ok); if (hit) return hit; } return null; }
  querySelector(css) { if (css !== '.sheet>div') throw new Error(css); const s = this.find((e) => /^sheet\b/.test(e.className)); return s && s.kids[0]; }
  querySelectorAll() { return []; }
}
const app = new El('div'), seen = {}, asked = [], real = globalThis.fetch;
let tick = null, picked = '';
Object.assign(globalThis, {
  window: globalThis, getSelection: () => picked, scrollTo() {},
  document: {hidden: false, getElementById: () => app, createElement: (t) => new El(t), createTextNode: (t) => ({textContent: t}), addEventListener() {}},
  setInterval: (fn) => { tick = fn; },
  fetch: (path, opt) => { asked.push(path); return real(base + path, {...opt, headers: {...(opt || {}).headers, Cookie: cookie}}); },
});
const until = async (what, ok) => { for (let i = 0; i < 1800; i++) { const v = ok(); if (v) return v; await new Promise((r) => setTimeout(r, 25)); }
  throw new Error('never: ' + what + '\n' + app.textContent.slice(0, 2000)); };
const button = (at, label) => at.find((e) => e.tag === 'button' && e.textContent.trim().startsWith(label));
const has = (word) => () => app.textContent.includes(word);
const sheet = () => app.querySelector('.sheet>div');
/* One turn of the page's own timer, and the answer to it. */
const turn = async () => { const st = S.st; tick(); await until('a new state', () => S.st !== st); };
(async () => {
  vm.runInThisContext(fs.readFileSync(script, 'utf8'), {filename: 'app.js'});
  await until('the sparklines on the Now tab', has('VITALS'));
  seen.now = app.textContent;
  seen.nav = app.find((e) => e.tag === 'nav').kids.map((b) => b.textContent);
  button(app, 'Queue').on.click();
  const row = app.find((e) => e.className === 'row' && e.textContent.includes(task));
  button(row, 'Diff').on.click();
  await until('the diff', () => sheet() && sheet().textContent.includes('COMMIT'));
  seen.diff = sheet().textContent;
  const reading = sheet(); reading.scrollTop = 321;
  await turn(); await turn();
  seen.kept = sheet() === reading;                     /* not drawn again under the reader's finger */
  toast('hello'); seen.scroll = [sheet() !== reading, sheet().scrollTop];
  button(sheet(), 'Close').on.click(); seen.closed = !sheet();
  picked = 'some words'; const old = app.kids[0]; await turn(); seen.selection = app.kids[0] === old;
  picked = ''; await turn(); seen.moved = app.kids[0] !== old;
  button(app, 'Proposals').on.click();
  await until('the proposals', has('Decide it on the computer'));
  seen.proposals = app.textContent;
  seen.asked = asked;
  fs.writeSync(1, JSON.stringify(seen)); process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""


class T30_RichViews(ServerCase):
    """Commit diffs, proposals and sparklines through the running server: real commits, the real board, the page's own script."""

    @classmethod
    def setUpClass(cls) -> None:
        fb, repo = W.fb, os.path.join(W.vault, "alpha")

        def commit(name: str, text: str, message: str) -> str:
            put(os.path.join(repo, name), text)
            git(repo, "add", name)
            git(repo, "commit", "-q", "-m", message)
            return git(repo, "rev-parse", "HEAD").strip()

        def build(title: str, n: int, sha: str) -> str:
            task = fb.task("alpha", title)
            ticket = fb.ticket(task, "builder", f"{repo}/wt-rich{n}")
            fb.take(ticket, f"builder-rich-{n}", "claude-opus-5-5")
            fb.submit(ticket, f"builder-rich-{n}", sha)
            fb.take(fb.ticket(task, "verifier", f"{repo}/wt-rich{n}"), f"verifier-rich-{n}", "claude-sonnet-5-5")
            return task

        # Landed: the commit that landed is the merge, not the one the builder handed in.
        main = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        git(repo, "checkout", "-q", "-b", "build/counter")
        cls.built = commit("src/counter.py", "def count(items):\n    # one <b> at a time\n    return len(items)\n", "Teach it to count")
        git(repo, "checkout", "-q", main)
        git(repo, "merge", "-q", "--no-ff", "-m", "Land the counter", "build/counter")
        cls.merged = git(repo, "rev-parse", "HEAD").strip()
        cls.landed = build("Rich landed counter", 1, cls.built)
        fb.verdict(cls.landed, 1, "verifier-rich-1", "claude-sonnet-5-5", "PASS", cls.built)
        fb.verdict(cls.landed, 2, "head-test-1", "claude-opus-5-5", "PASS", cls.built)
        fb.land(cls.landed, commit=cls.merged)
        # In flight: submitted, and a verifier is on it.
        cls.active_sha = commit("src/greet.py", "print('hello')\n", "Say hello")
        cls.active = build("Rich greeting", 2, cls.active_sha)
        # Sent back: the refused commit is not what the task stands on any more.
        cls.again = build("Rich second try", 3, cls.active_sha)
        fb.verdict(cls.again, 1, "verifier-rich-3", "claude-sonnet-5-5", "FAIL", cls.active_sha)
        ideas = [fb.cli("propose", "--project", "alpha", "--agent-id", "builder-rich-1", "--model", "claude-opus-5-5", "--title", title,
                        "--rationale", "It <i>would</i> be simpler.", "--area", "docs", "--impact", impact)["id"]
                 for title, impact in (("Idea one", "low"), ("Idea two", "high"))]
        fb.cli("review-proposal", ideas[1], "--agent-id", "head-test-1", "--note", "Worth doing", "--recommendation", "bring_to_owner")
        cls.ideas = ideas
        super().setUpClass()

    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(wait(lambda: self.card(self.landed) and self.card(self.active), 45))

    def card(self, task: str) -> dict:
        cols = self.phone.get("/api/state")["deck"]["cols"]
        return next(({**c, "col": k} for k, cards in cols.items() for c in cards if c["id"] == task), {})

    def page(self, path: str, status: int = 200) -> str:
        """One HTML fragment, checked for anything Pocket's Content-Security-Policy would block."""
        st, d, h = self.phone.req("GET", path)
        self.assertEqual((st, h["content-type"]), (status, "text/html; charset=utf-8"), d)
        self.assertEqual(h["content-security-policy"], "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                                                       "base-uri 'none'; form-action 'self'", "as strict as before")
        self.assertNotRegex(d["_raw"], r"<(script|style|iframe|img|link)\b|\sstyle=|\son[a-z]+=|javascript:|https?://(?!www\.w3\.org/2000/svg)")
        return d["_raw"]

    def test_state_names_the_commit_behind_landed_and_active_work(self) -> None:
        landed, active, again = self.card(self.landed), self.card(self.active), self.card(self.again)
        self.assertEqual((landed["col"], landed["commit_sha"]), ("landed", self.merged))
        self.assertEqual((active["col"], active["commit_sha"]), ("verify", self.active_sha))
        self.assertEqual(again["commit_sha"], "", "a build that was sent back has nothing to show")
        self.assertEqual(self.card(W.ids["queued"])["commit_sha"], "")
        st = self.phone.get("/api/state")
        held = {a["ticket"]["task"]: a["ticket"]["commit_sha"] for a in st["agents"] if a["ticket"]}
        self.assertEqual(held[self.active], self.active_sha, "the verifier's row offers what it is checking")
        self.assertEqual(held[W.ids["building"]], "")
        self.assertTrue(all(isinstance(o["commit_sha"], str) for o in st["owner"]))
        self.assertEqual(st["proposals"], {"open": 2, "waiting": 1})
        for sha in [c["commit_sha"] for cards in st["deck"]["cols"].values() for c in cards if c["commit_sha"]]:
            self.assertRegex(sha, r"^[0-9a-f]{7,40}$")
        self.assertEqual(self.phone.get("/api/state?project=vault-secret")["proposals"], {"open": 0, "waiting": 0})

    def test_diff(self) -> None:
        for sha in (self.card(self.landed)["commit_sha"], self.merged[:9]):
            st, d, h = self.phone.req("GET", f"/api/diff?project=alpha&sha={sha}")
            self.assertEqual((st, h["content-type"], h["cache-control"]), (200, "application/json", "no-store"), d)
            self.assertEqual((d["sha"], d["subject"], d["stats"]["files"], d["stats"]["ins"]), (self.merged, "Land the counter", 1, 3))
            self.assertEqual([(f["path"], f["status"]) for f in d["files"]], [("src/counter.py", "added")])
            self.assertEqual([ln["text"] for ln in d["files"][0]["hunks"][0]["lines"]][0], "def count(items):")
        d = self.phone.get(f"/api/diff?sha={self.active_sha}")
        self.assertEqual((d["subject"], d["truncated"]), ("Say hello", False), "no project named: the open one")
        page = self.page(f"/fragment/diff?project=alpha&sha={self.merged}")
        for want in ("Land the counter", "src/counter.py", '<b class="rx-k">def</b>', "&lt;b&gt; at a time"):
            self.assertIn(want, page)

    def test_diff_refusals(self) -> None:
        for query, status in (("project=alpha", 400), ("project=alpha&sha=main", 400), ("project=alpha&sha=--output=x", 400),
                              ("project=alpha&sha=HEAD~1", 400), (f"project=alpha&sha={'f' * 40}", 404), (f"project=nope&sha={self.merged}", 404),
                              (f"project=vault-secret&sha={self.merged}", 403), (f"project=../alpha&sha={self.merged}", 404)):
            with self.subTest(query=query):
                st, d, _ = self.phone.req("GET", "/api/diff?" + query)
                self.assertEqual((st, list(d)), (status, ["error"]), d)
                self.assertNotIn(W.tmp, json.dumps(d), "no path is given away")
                self.page("/fragment/diff?" + query, status)

    def test_proposals(self) -> None:
        d = self.phone.get("/api/proposals?project=alpha")
        self.assertEqual((d["total"], d["matching"]), (2, 2))
        self.assertEqual([(g["status"], [p["title"] for p in g["items"]]) for g in d["groups"]], [("OPEN", ["Idea two"]), ("NEW", ["Idea one"])])
        self.assertEqual((d["groups"][0]["items"][0]["head_note"], d["groups"][0]["items"][0]["severity"]), ("Worth doing", "high"))
        self.assertEqual(self.phone.get("/api/proposals?project=alpha&status=NEW&severity=low")["matching"], 1)
        self.assertEqual(self.phone.req("GET", "/api/proposals?project=alpha&status=maybe")[0], 400)
        self.assertEqual(self.phone.req("GET", "/api/proposals?project=vault-secret")[0], 403)
        page = self.page("/fragment/proposals?project=alpha")
        for want in ("Idea one", "Idea two", "Head says: bring to you", f"nyx-board decide-proposal {self.ideas[1]} --decision approve",
                     "It &lt;i&gt;would&lt;/i&gt; be simpler."):
            self.assertIn(want, page)

    def test_sparklines(self) -> None:
        def cpu() -> dict | None:
            s = self.phone.get("/api/sparklines")["series"][0]
            return s if s["current"] is not None and len(s["values"]) > 1 else None
        self.assertTrue(wait(cpu, 45), "the vitals history grows between requests")
        d = self.phone.get("/api/sparklines")
        self.assertEqual([s["key"] for s in d["series"]], ["cpu", "gpu", "ram", "vram", "velocity"])
        for s in d["series"][:4]:
            self.assertEqual((s["lo"], s["hi"]), (0, 100))
            self.assertTrue(all(0 <= v <= 100 for v in s["values"]), s)
        self.assertGreater(d["series"][2]["current"], 0, "memory is in use")
        landed = self.phone.get("/api/state")["counts"]["LANDED"]
        self.assertEqual((d["series"][4]["total"], d["series"][4]["current"]), (landed, landed), "all of it landed just now")
        page = self.page("/fragment/sparklines")
        self.assertEqual(page.count("<svg"), 5)
        self.assertIn("VITALS &amp; VELOCITY", page)

    def test_the_same_door_as_everything_else(self) -> None:
        self.assertEqual(pocket_rich.RICH_ROUTES, {f"/{kind}/{view}" for kind in ("api", "fragment") for view in ("diff", "proposals", "sparklines")})
        query = f"?project=alpha&sha={self.merged}"
        evil = Phone(self.port, host="evil.example")
        evil.cookie, evil.csrf = self.phone.cookie, self.phone.csrf
        for path in sorted(pocket_rich.RICH_ROUTES):
            with self.subTest(path=path):
                st, d, _ = Phone(self.port).req("GET", path + query)
                self.assertEqual((st, d), (401, {"error": "sign in"}))
                self.assertEqual(evil.req("GET", path + query)[0], 403, "DNS rebinding")
                self.assertEqual(self.phone.req("GET", path + query)[0], 200)
                self.assertEqual(self.phone.req("POST", path + query, {})[0], 404, "reading only")
                self.cfg["allow_logins"] = ["owner@example.com"]
                self.assertEqual(self.phone.req("GET", path + query)[0], 403)
                self.cfg["allow_logins"] = []

    def test_the_page_carries_the_look_and_the_script(self) -> None:
        js, css = self.phone.get("/app.js")["_raw"], self.phone.get("/app.css")["_raw"]
        self.assertEqual(js, pocket.APP_JS + pocket_rich.POCKET_RICH_JS)
        self.assertEqual(css, pocket.APP_CSS + pocket_rich.POCKET_RICH_CSS)
        for asset in (js, css):
            self.assertNotRegex(asset, r"https?://|@import|url\(")
        used = set(re.findall(r"NyxRich\.panel\('(/[a-z/]+)", pocket.APP_JS))
        self.assertEqual(used, {"/fragment/sparklines", "/fragment/proposals"})
        self.assertIn("NyxRich.diff(", pocket.APP_JS)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_page_itself_opens_a_diff_and_the_proposals(self) -> None:
        app, runner = os.path.join(W.tmp, "served-app.js"), os.path.join(W.tmp, "page-runner.js")
        put(app, self.phone.get("/app.js")["_raw"])
        put(runner, PAGE_RUNNER)
        r = subprocess.run(["node", runner, app, f"http://127.0.0.1:{self.port}", self.phone.cookie, self.landed],
                           capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        seen = json.loads(r.stdout)
        self.assertEqual(seen["nav"], ["Now" + self.owner_badge(), "Agents", "Messages", "Queue", "Proposals 1"])
        self.assertIn("Landed per day", seen["now"])
        for want in (self.landed, "Land the counter", "src/counter.py", "def count(items):"):
            self.assertIn(want, seen["diff"])
        self.assertTrue(seen["kept"], "the three-second refresh leaves an open diff alone")
        self.assertEqual(seen["scroll"], [True, 321], "any other redraw keeps the place in it")
        self.assertTrue(seen["closed"])
        self.assertEqual((seen["selection"], seen["moved"]), (True, True), "selected text is not taken away either")
        self.assertIn("Idea two", seen["proposals"])
        self.assertEqual(sum(p.startswith("/fragment/diff") for p in seen["asked"]), 1, "a commit never changes: read once")

    def owner_badge(self) -> str:
        n = len(self.phone.get("/api/state")["owner"])
        return f" {n}" if n else ""


if __name__ == "__main__":
    unittest.main(verbosity=2)
