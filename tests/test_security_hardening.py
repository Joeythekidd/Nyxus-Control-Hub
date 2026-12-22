#!/usr/bin/env python3
"""The v2.2 security audit, finding by finding: each fix outside the engine, tried from the attacker's side.

    python3 tests/test_security_hardening.py [-v]

Nyxus Pocket runs for real on a free loopback port over a temporary board, and
is spoken to over plain sockets, because the interesting requests are the ones
no browser would send. The engine's own fixes are proven in
engine/tests/test_rpc_hardening.py and engine/tests/test_writegate_depth.py.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_pocket as tp  # noqa: E402  (the same temporary world, and a minimal phone)
from cockpit_env import put  # noqa: E402

from nyxus_board32 import board, jail, pocket  # noqa: E402

ROOT = os.path.dirname(HERE)
PIN, W = tp.PIN, tp.W
LINUX = sys.platform.startswith("linux")
PHONE, STRANGER = "100.64.0.1", "100.64.0.1 (another)"


def setUpModule() -> None:
    W.open()


def tearDownModule() -> None:
    W.close()


# ── sign-in: somebody else's wrong PINs ──────────────────────────────
class SignIn(unittest.TestCase):
    def setUp(self) -> None:
        self.now = [1000.0]
        self.cfg = {"pin": pocket.hash_pin(PIN), "session_hours": 1}
        self.gate = pocket.Gate(self.cfg, clock=lambda: self.now[0])

    def guess(self, client: str, times: int, token: str | None = None) -> str:
        for _ in range(times):
            _, err = self.gate.sign_in("wrong-one", client, token)
        return err

    def test_a_stranger_locks_out_only_themselves(self) -> None:
        self.assertIn("locked", self.guess(STRANGER, pocket.TRIES))
        self.assertIsNone(self.gate.sign_in(PIN, STRANGER)[0], "even the right PIN has to wait there")
        self.assertGreater(self.gate.locked_for(STRANGER), 0)
        self.assertEqual(self.gate.locked_for(PHONE), 0)
        self.assertTrue(self.gate.sign_in(PIN, PHONE)[0], "the Owner's phone signs in all the same")

    def test_pretending_to_be_many_devices_gives_no_more_guesses(self) -> None:
        mine, _ = self.gate.sign_in(PIN, PHONE)
        with mock.patch.object(pocket, "check_pin", return_value=False) as asked:
            for n in range(500):
                self.gate.sign_in("wrong-one", f"device {n}")
            self.assertEqual(asked.call_count, pocket.ALL_TRIES)
        self.assertIsNone(self.gate.sign_in(PIN, "a new phone")[0], "a device never seen before waits with the rest")
        self.assertLessEqual(self.gate.locked_for("a new phone"), pocket.LOCK_BASE, "but not for long")
        self.gate.sign_out(mine)
        self.assertTrue(self.gate.sign_in(PIN, PHONE, mine)[0], "a phone that has signed in before does not wait")
        self.assertLess(len(self.gate.tries), 2 * pocket.ALL_TRIES, "and nothing piles up in memory")

    def test_a_known_phone_is_known_by_its_cookie_alone(self) -> None:
        mine, _ = self.gate.sign_in(PIN, PHONE)
        again = pocket.Gate(self.cfg, clock=lambda: self.now[0])         # the server was restarted
        self.assertIsNone(again.session(mine), "no longer signed in")
        self.assertTrue(again.device(mine), "but known")
        part, mark = mine.split(".")
        for forged in (None, "", ".", part, part + ".", f"{part}.{'0' * 32}", f"x{part}.{mark}", f"{part}.é"):
            self.assertEqual(again.device(forged), "", forged)
        self.assertEqual(pocket.Gate({"pin": pocket.hash_pin(PIN)}).device(mine), "", "a new PIN forgets every phone")
        self.assertEqual(pocket.Gate({"pin": None}).device(mine), "")
        self.assertIn("locked", self.guess(PHONE, pocket.TRIES, mine), "it has its own limit too")
        self.assertIsNone(self.gate.sign_in(PIN, PHONE, mine)[0])

    def test_old_mistakes_are_forgotten_and_a_sign_in_ends(self) -> None:
        self.guess(PHONE, pocket.TRIES - 1)
        self.now[0] += pocket.LOCK_MAX + 1
        self.assertEqual(self.guess(PHONE, 1), "wrong PIN")
        tok, _ = self.gate.sign_in(PIN, PHONE)
        for _ in range(6):
            self.now[0] += 500
            self.assertIsNotNone(self.gate.session(tok))
        self.now[0] += 700
        self.assertIsNone(self.gate.session(tok), "an hour after signing in, however busy it was")


# ── who a request comes from ─────────────────────────────────────────
class WhereFrom(unittest.TestCase):
    def test_only_this_very_site_is_the_same_site(self) -> None:
        mine = "box.tail1234.ts.net"
        for origin, host, scheme in ((f"https://{mine}", mine, "https"), (f"https://{mine}:443", mine, "https"),
                                     (f"https://{mine.upper()}", mine, ""), (f"https://{mine}:8443", mine + ":8443", "https"),
                                     ("http://127.0.0.1:8377", "127.0.0.1:8377", ""), ("http://[::1]:8377", "[::1]:8377", "")):
            self.assertTrue(pocket.origin_ok(origin, host, scheme, []), origin)
        for origin in ("https://attacker.tail1234.ts.net", "https://box.tail1234.ts.net.evil.example", "https://evil.example",
                       f"http://{mine}", f"https://{mine}:8443", f"https://{mine}@evil.example", f"https://evil.example@{mine}",
                       f"https://{mine}/page", f"ftp://{mine}", f"{mine}", "null", "", "https://", "https://[", "http://localhost:8377"):
            self.assertFalse(pocket.origin_ok(origin, mine, "https", []), origin)
        self.assertTrue(pocket.origin_ok("https://pocket.lan", "127.0.0.1:8377", "", ["pocket.lan"]), "a name the Owner listed")

    def test_naming_your_own_tailnet_name_shuts_out_the_others(self) -> None:
        self.assertTrue(pocket.host_ok("box.tail1234.ts.net", ["pocket.lan"]))
        mine = ["box.tail1234.ts.net"]
        self.assertTrue(pocket.host_ok("box.tail1234.ts.net:443", mine))
        self.assertTrue(pocket.host_ok("127.0.0.1:8377", mine))
        self.assertFalse(pocket.host_ok("other.tail1234.ts.net", mine))

    @unittest.skipUnless(LINUX, "the kernel says whose program it is on Linux only")
    def test_the_kernel_says_whose_program_is_calling(self) -> None:
        me = str(os.getuid())
        for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            with socket.socket(family) as srv:
                try:
                    srv.bind((addr, 0))
                except OSError:
                    continue            # no IPv6 here
                srv.listen(1)
                with socket.create_connection(srv.getsockname()[:2]) as c:
                    at, peer = srv.accept()
                    with at:
                        ends = peer, at.getsockname()
                        self.assertTrue(pocket.from_proxy(*ends, me), addr)
                        self.assertTrue(pocket.from_proxy(*ends, "any"))
                        self.assertFalse(pocket.from_proxy(*ends, str(os.getuid() + 1)))
                        self.assertFalse(pocket.from_proxy(*ends, "no-such-user"))
                        self.assertFalse(pocket.from_proxy(("192.0.2.1", 5), ends[1], "any"), "not over loopback")
                        c.shutdown(socket.SHUT_WR)          # a connection given up is listed under root
                        c.close()
                        self.assertFalse(pocket.from_proxy(*ends, "0"), "hanging up does not make a program root")

    def test_a_real_settings_file_believes_only_root(self) -> None:
        path = os.path.join(W.tmp, "pocket-proxy.json")
        put(path, json.dumps({"pin": pocket.hash_pin(PIN)}))
        self.assertEqual(pocket.load_config(path)["proxy_user"], "root")
        put(path, json.dumps({"pin": pocket.hash_pin(PIN), "proxy_user": "tailscale"}))
        self.assertEqual(pocket.load_config(path)["proxy_user"], "tailscale")


# ── the server, over plain sockets ───────────────────────────────────
class Server(tp.ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg.update(proxy_user="any", hosts=[])
        self.addCleanup(self.cfg.update, proxy_user="any", hosts=[])
        self.srv.pocket.gate.tries.clear()
        self.srv.pocket.gate.strangers = pocket.Tries(pocket.ALL_TRIES)

    def raw(self, request: str) -> str:
        """Everything the server says to these bytes until it hangs up or falls silent."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(request.replace("\n", "\r\n").encode())
            out = b""
            try:
                while chunk := s.recv(65536):
                    out += chunk
            except TimeoutError:
                out += b"\n[left open]"
            return out.decode("utf-8", "replace")

    def test_a_body_is_never_taken_for_the_next_request(self) -> None:
        host = f"Host: 127.0.0.1:{self.port}\n"
        hidden = f"GET /api/session HTTP/1.1\n{host}\n"
        size = len(hidden.replace("\n", "\r\n"))
        chunked = f"{size:x}\n{hidden}\n0\n\n"
        for name, req in {
            "GET with a body": f"GET /app.css HTTP/1.1\n{host}Content-Length: {size}\n\n{hidden}",
            "GET, chunked": f"GET /app.css HTTP/1.1\n{host}Transfer-Encoding: chunked\n\n{chunked}",
            "GET, two lengths": f"GET /app.css HTTP/1.1\n{host}Content-Length: 0\nContent-Length: {size}\n\n{hidden}",
            "GET, broken header": f"GET /app.css HTTP/1.1\n{host}Content-Length : {size}\n\n{hidden}",
            "POST, chunked": f"POST /api/login HTTP/1.1\n{host}Transfer-Encoding: chunked\n\n{chunked}",
            "POST, both": f"POST /api/login HTTP/1.1\n{host}Content-Length: 0\nTransfer-Encoding: chunked\n\n{chunked}",
            "POST, two lengths": f"POST /api/login HTTP/1.1\n{host}Content-Length: 0\nContent-Length: {size}\n\n{hidden}",
            "POST, signed length": f"POST /api/login HTTP/1.1\n{host}Content-Length: +0\n\n{hidden}",
            "POST, odd length": f"POST /api/login HTTP/1.1\n{host}Content-Length: 0_0\n\n{hidden}",
            "POST, too long": f"POST /api/login HTTP/1.1\n{host}Content-Length: 99999\n\n{hidden}",
        }.items():
            with self.subTest(name):
                out = self.raw(req)
                self.assertEqual(re.findall(r"HTTP/1\.1 (\d+)", out), ["400"], out[:300])
                self.assertIn("Connection: close", out)
                self.assertNotIn("signed_in", out)
                self.assertNotIn("[left open]", out)

    def test_plain_requests_still_share_a_connection(self) -> None:
        host = f"Host: 127.0.0.1:{self.port}\n"
        out = self.raw(f"GET /api/session HTTP/1.1\n{host}Content-Length: 0\n\n"
                       f"POST /api/logout HTTP/1.1\n{host}Content-Length: 2\n\n{{}}"
                       f"GET /api/session HTTP/1.1\n{host}Connection: close\n\n")
        self.assertEqual(re.findall(r"HTTP/1\.1 (\d+)", out), ["200", "401", "200"], out[:400])

    def test_a_body_that_never_comes_does_not_hold_the_server(self) -> None:
        handler = self.srv.RequestHandlerClass
        self.assertEqual(handler.timeout, pocket.IDLE)
        with mock.patch.object(handler, "timeout", 0.3):
            began = time.monotonic()
            out = self.raw(f"POST /api/login HTTP/1.1\nHost: 127.0.0.1:{self.port}\nContent-Length: 50\n\nshort")
        self.assertEqual(out, "")
        self.assertLess(time.monotonic() - began, 3)

    def test_another_machine_on_a_tailnet_is_another_site(self) -> None:
        phone = tp.Phone(self.port, host="box.tail1234.ts.net")
        phone.cookie, phone.csrf = self.phone.cookie, self.phone.csrf
        ask = {"kind": "post", "body": "hello"}
        for origin in ("https://attacker.tail1234.ts.net", f"https://attacker.tail1234.ts.net:{self.port}"):
            st, d, _ = phone.req("POST", "/api/owner/start", ask, {"Origin": origin})
            self.assertEqual((st, d["error"]), (403, "cross-site request"), origin)
            st, d, _ = phone.req("POST", "/api/login", {"pin": PIN}, {"Origin": origin})
            self.assertEqual((st, d["error"]), (403, "cross-site request"), "nor may it sign a phone in")
        st, d, _ = phone.req("POST", "/api/owner/start", ask, {"Origin": "https://attacker.tail1234.ts.net",
                                                              "X-Forwarded-Host": "attacker.tail1234.ts.net"})
        self.assertEqual(st, 403, "a header does not change whose site this is")
        st, d, _ = phone.req("POST", "/api/owner/start", ask, {"Origin": f"https://box.tail1234.ts.net:{self.port}"})
        self.assertEqual((st, d.get("state")), (200, "need_code"), d)
        phone.post("/api/owner/cancel", {"id": d["id"]})

    @unittest.skipUnless(LINUX, "macOS cannot tell")
    def test_a_program_here_cannot_claim_a_tailscale_account(self) -> None:
        self.cfg.update(allow_logins=["owner@example.com"], proxy_user="root")
        claim = {"Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": PHONE}
        if os.getuid() != 0:
            st, d, _ = self.phone.req("GET", "/api/state", headers=claim)
            self.assertEqual(st, 403)
            self.assertIn("did not come from tailscaled", d["error"])
        self.cfg["proxy_user"] = str(os.getuid())
        self.assertEqual(self.phone.req("GET", "/api/state", headers=claim)[0], 200, "tailscaled itself is believed")
        self.assertEqual(self.phone.req("GET", "/api/state")[0], 403)
        out = self.raw(f"GET /api/session HTTP/1.1\nHost: 127.0.0.1:{self.port}\nConnection: close\n"
                       "Tailscale-User-Login: x@example.com\nTailscale-User-Login: owner@example.com\n\n")
        self.assertIn(" 403 ", out.split("\r\n")[0], "said twice, it is not believed")
        self.cfg.update(allow_logins=[], proxy_user="root")
        if os.getuid() != 0:
            tp.Phone(self.port).req("POST", "/api/login", {"pin": "wrong-one"}, claim)
            with open(self.srv.pocket.audit_path) as f:
                self.assertEqual(json.loads(f.readlines()[-1])["who"], "127.0.0.1", "nor written down as that account")

    def test_guessing_does_not_lock_the_owner_out(self) -> None:
        stranger, far = tp.Phone(self.port), {"X-Forwarded-For": "192.0.2.7"}
        for _ in range(pocket.TRIES):
            st, d, _ = stranger.req("POST", "/api/login", {"pin": "wrong-one"}, far)
        self.assertEqual((st, d["locked"] > 0), (403, True), d)
        self.assertEqual(stranger.req("POST", "/api/login", {"pin": PIN}, far)[0], 403)
        new = tp.Phone(self.port)
        self.assertEqual(new.req("POST", "/api/login", {"pin": PIN}, {"X-Forwarded-For": PHONE})[0], 200)
        self.assertGreater(stranger.req("GET", "/api/session", headers=far)[1]["locked"], 0)

    def test_two_phones_on_two_projects(self) -> None:
        self.cfg["allow"]["agents"] = True
        other = tp.Phone(self.port)
        other.login()
        self.phone.get("/api/state?project=alpha")
        other.get("/api/state?project=beta")            # the desk now shows beta
        r = self.phone.post("/api/owner/start", {"kind": "post", "body": "for alpha", "target": "@head"})
        self.assertIn("post --project alpha ", r.get("command", ""), r)
        self.phone.post("/api/owner/cancel", {"id": r["id"]})
        r = self.phone.post("/api/owner/start", {"kind": "post", "body": "for beta", "target": "@head", "project": "beta"})
        self.assertIn("post --project beta ", r.get("command", ""), r)
        self.phone.post("/api/owner/cancel", {"id": r["id"]})
        self.assertTrue(self.phone.post("/api/agent/nudge", {"key": "builder-fable-1", "project": "alpha"})["ok"])
        self.assertFalse(other.post("/api/agent/nudge", {"key": "builder-fable-1", "project": "beta"})["ok"], "that agent is alpha's")
        self.assertEqual(self.phone.get("/api/state")["project"]["name"], "alpha")
        self.assertEqual(other.get("/api/state")["project"]["name"], "beta", "each keeps its own")

    def test_a_project_is_checked_every_time(self) -> None:
        self.cfg["allow"]["agents"] = True
        before = len(W.dryrun())
        for name, why in (("nope", "no such project"), ("../alpha", "no such project"), ("vault-secret", "cannot be started")):
            for verb, body in (("launch", {"key": "codex"}), ("stop", {"role": "codex", "confirm": True}), ("nudge", {"key": "x"})):
                r = self.phone.post("/api/agent/" + verb, {**body, "project": name})
                self.assertFalse(r["ok"], (name, verb))
            self.assertIn(why, self.phone.post("/api/agent/launch", {"key": "codex", "project": name})["error"])
            self.assertFalse(self.phone.post("/api/owner/start", {"kind": "post", "body": "x", "project": name})["ok"], name)
        self.assertEqual(len(W.dryrun()), before, "nothing was run")
        self.assertEqual(self.phone.req("GET", "/api/state?project=nope")[0], 404)
        blank = tp.Phone(self.port)
        blank.login()
        self.assertEqual(blank.post("/api/agent/launch", {"key": "codex"})["error"], "say which project")

    def test_no_answer_ever_mixes_two_projects(self) -> None:
        other, wrong = tp.Phone(self.port), []
        other.login()

        def look(phone: tp.Phone, name: str) -> None:
            for _ in range(4):
                st = phone.get("/api/state?project=" + name)
                strays = [a["key"] for a in st["agents"] if name == "beta" and a["key"] == "builder-fable-1"]     # alpha's agent
                if (st["project"]["name"], st["project"]["id"], strays) != (name, name, []):
                    wrong.append((name, st["project"], strays))
        both = [threading.Thread(target=look, args=a) for a in ((self.phone, "alpha"), (other, "beta"))]
        for t in both:
            t.start()
        for t in both:
            t.join(60)
        self.assertEqual(wrong, [])


# The page's own script, with a browser just big enough to run it.
ASKS = r"""
'use strict';
const fs = require('fs'), vm = require('vm'), sent = [], waiting = [];
class El { constructor() { this.kids = []; this.style = {setProperty() {}}; this.dataset = {}; } appendChild(k) { this.kids.push(k); return k; }
  replaceChildren() {} addEventListener() {} querySelector() { return null; } querySelectorAll() { return []; } }
Object.assign(globalThis, {window: globalThis, getSelection: () => '', scrollTo() {}, setInterval() {},
  document: {hidden: false, getElementById: () => new El(), createElement: () => new El(), createTextNode: (t) => ({t}), addEventListener() {}},
  fetch: (path, opt) => { sent.push([path, opt && opt.body ? JSON.parse(opt.body) : null]);
    return new Promise((r) => waiting.push((o) => r({status: 200, json: () => Promise.resolve(o)}))); }});
const settle = () => new Promise((r) => setTimeout(r, 5));
const state = (name) => ({project: {name, id: name, ok: true}, projects: [], allow: {}, owner: [], agents: [], alerts: {total: 0, top: []}, usage: [], budgets: [],
  counts: {}, machine: {}, deck: {lanes: [], paused: [], cols: {}}, proposals: {waiting: 0}, catalog: []});
(async () => {
  vm.runInThisContext(fs.readFileSync(process.argv[2], 'utf8'));
  waiting.shift()({signed_in: true, csrf: 'c'}); await settle();
  const first = waiting.shift();                       /* the page's first question, not answered yet */
  refresh(); refresh(); const asked = sent.length;     /* the timer does not pile more on top */
  first(state('alpha')); await settle();
  sent.length = waiting.length = 0;
  agentDo('nudge', {key: 'k'}); agentDo('launch', {key: 'k', second: false}); agentDo('stop', {role: 'r', confirm: true});
  owner('post', {body: 'hi'}, 't', []); ownerGo(); S.sheet = null; openRoot('ROOT-1'); loadFeed();
  const actions = sent.slice(); sent.length = waiting.length = 0;
  refresh('beta'); const late = waiting.shift(); refresh('gamma'); const newest = waiting.shift();
  composeTo('@head'); newest(state('gamma')); await settle(); const now = S.st.project.name; late(state('beta')); await settle();
  owner('post', {body: 'hi'}, 't', []); sent.length = 0; ownerGo();       /* begun while alpha was on the screen */
  fs.writeSync(1, JSON.stringify({asked, actions, now, then: S.st.project.name, begun: sent[0]})); process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""


class ThePage(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_every_action_says_which_project_is_on_the_screen(self) -> None:
        app = put(os.path.join(W.tmp, "hard-app.js"), pocket.APP_JS + pocket.pocket_rich.POCKET_RICH_JS)
        run = put(os.path.join(W.tmp, "hard-run.js"), ASKS)
        r = subprocess.run(["node", run, app], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        seen = json.loads(r.stdout)
        self.assertEqual(seen["asked"], 2, "the session, and one state")
        self.assertEqual([p.split("?")[0] for p, _ in seen["actions"]],
                         ["/api/agent/nudge", "/api/agent/launch", "/api/agent/stop", "/api/owner/start", "/api/root", "/api/feed"])
        for path, body in seen["actions"]:
            self.assertTrue(body["project"] == "alpha" if body else "project=alpha" in path, (path, body))
        self.assertEqual((seen["now"], seen["then"]), ("gamma", "gamma"), "a late answer about another project is dropped")
        self.assertEqual(seen["begun"][1]["project"], "alpha", "a message belongs to the project it was begun in")


# ── the rest of the hub ──────────────────────────────────────────────
class FreshClone(unittest.TestCase):
    def test_the_bundled_board_is_found_without_path(self) -> None:
        own = os.path.join(ROOT, "engine", "bin", "nyx-board")
        empty = tempfile.mkdtemp(dir=W.tmp)
        with mock.patch.dict(os.environ, {"PATH": empty}):
            os.environ.pop("NYXUS_BOARD32_CLI", None)
            self.assertEqual(os.path.realpath(board.cli_path() or ""), os.path.realpath(own))
            other = put(os.path.join(empty, "nyx-board"), "#!/bin/sh\n", 0o755)
            self.assertEqual(board.cli_path(), other, "an installed one comes first")
            os.environ["NYXUS_BOARD32_CLI"] = "/named/one"
            self.assertEqual(board.cli_path(), "/named/one", "and the one that was named before that")
        r = subprocess.run([own, "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_install_works_where_the_temp_folder_is_a_link(self) -> None:
        """macOS: /tmp is a link to /private/tmp. The first real run there failed on exactly this."""
        real = tempfile.mkdtemp(prefix="nx-")
        self.addCleanup(shutil.rmtree, real, ignore_errors=True)
        os.mkdir(os.path.join(real, "private"))
        os.symlink("private", os.path.join(real, "tmp"))
        r = subprocess.run([sys.executable, os.path.join(HERE, "test_dropin_install.py"),
                            "DropInInstallSafety.test_link_mode_points_at_the_checkout",
                            "DropInInstallSafety.test_foreign_commands_are_never_overwritten"],
                           env=dict(os.environ, TMPDIR=os.path.join(real, "tmp")), capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])


class AnotherAccount(unittest.TestCase):
    def test_any_second_claude_account_has_a_profile(self) -> None:
        home = os.path.realpath(tempfile.mkdtemp(dir=W.tmp))
        os.makedirs(os.path.join(home, ".claude-work"))
        self.assertEqual(jail.profile_for("claude-work", home)["env"], {"CLAUDE_CONFIG_DIR": "~/.claude-work"})
        for bad in ("claude-home", "claude-", "claude-../.ssh", "claude-a/b", "claude-Work", "nope", ""):
            with self.subTest(bad), self.assertRaises(jail.JailError):
                jail.profile_for(bad, home)

    def test_nobodys_own_account_name_is_built_in(self) -> None:
        name = "claude" + "-ultra"
        for rel in ("nyxus_board32/jail.py", "README.md", "docs/index.html", "docs/showcase/index.html", "docs/COCKPIT-V2.md"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                self.assertNotIn(name, f.read(), rel)


class Continuous(unittest.TestCase):
    def test_every_suite_runs_on_github_or_says_why_not(self) -> None:
        with open(os.path.join(ROOT, ".github", "workflows", "ci.yml"), encoding="utf-8") as f:
            ci = f.read()
        shared, linux = ci.split("\n  linux:\n")
        for rel in ("tests/test_dropin_install.py", "engine/tests", "tests/test_showcase.py"):
            self.assertIn(rel, shared, "on Linux and macOS")
        suites = {f"tests/{n}" for n in os.listdir(HERE) if re.fullmatch(r"test_\w+\.py", n)}
        ran = {s for s in suites if re.search(rf"run: python {s}\b", shared) or f"- {s}\n" in linux}
        self.assertEqual(suites - ran, set(), "a suite CI does not run")
        self.assertEqual(set(re.findall(r"- (tests/\S+)", linux)) - suites, set(), "a suite that does not exist")
        self.assertIn("Not run here", ci)
        self.assertIn("tests/run_pty.py", ci)


class HonestWords(unittest.TestCase):
    """What the README, the page and the guide say about the gate is what engine/docs/write-gate.md says."""

    def text(self, rel: str) -> str:
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            return " ".join(re.sub(r"<[^>]+>", "", f.read()).split())

    def test_the_gate_is_opt_in_and_the_limit_is_named(self) -> None:
        self.assertIn("Every project starts here", self.text("engine/docs/write-gate.md"))
        for rel in ("README.md", "docs/index.html", "docs/COCKPIT-V2.md"):
            text = self.text(rel)
            self.assertRegex(text, r"(?i)starts? (?:in |at |with )?(?:the gate )?`?off", rel)
            self.assertRegex(text, r"(?i)same (?:Unix |system )?user", rel)
            for wrong in ("no agent can quietly use", "cannot pass for the Owner on either", "feat/cockpit-v2", "~/Projects/nyxus-board-32"):
                self.assertNotIn(wrong, text, rel)


if __name__ == "__main__":
    unittest.main()
