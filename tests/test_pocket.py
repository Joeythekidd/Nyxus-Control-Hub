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
from test_cockpit_v2 import W, feed, wait  # noqa: E402

from nyxus_board32 import agents, pocket  # noqa: E402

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
                f.write(pocket.APP_JS)
            r = subprocess.run([node, "--check", js], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
        for asset in (pocket.PAGE, pocket.APP_JS, pocket.APP_CSS):
            self.assertNotIn("http://", asset)
            self.assertNotIn("https://", asset, "no CDN, no outside fonts: the page loads nothing from the internet")
        self.assertNotIn("<script>", pocket.PAGE, "no inline script (the CSP forbids it)")
        self.assertNotIn("setAttribute('style'", pocket.APP_JS)
        png = pocket.icon_png(180)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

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


class T20_Server(unittest.TestCase):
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
        cls.desk.stop()

    def setUp(self) -> None:
        self.cfg["allow"] = dict(pocket.ALLOW_DEFAULT)
        self.cfg["allow_logins"] = []
        self.phone.get("/api/state?project=alpha")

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
