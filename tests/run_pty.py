#!/usr/bin/env python3
"""Run the real board inside a pseudo-terminal and check what it does.

    tests/run_pty.py [--cols 160 --rows 39] [--seconds 12] [--png DIR] [--resize]

It drives the board exactly as a person would (keys, mouse clicks and
wheel as SGR reports, bracketed paste, resizes, quit), replays everything
the board wrote through tests/vt.py, and fails if a frame was ever written
outside a synchronized update, if the screen was ever erased after
start-up, if anything was drawn off-grid, if the process wrote to stderr,
or if it did not exit 0 and restore the terminal.

Two passes, both against a temporary board (tests/cockpit_env.World, never
the live one):

    ambient    the scenes, live scene plugins, the Library
    cockpit    sidebar projects, agent tabs, launch drawer, message composer
               with the Owner check, Stage Queue, wheel scrolling, then the
               terminal being restored after quit, after a crash and after
               SIGTERM / SIGHUP
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pty
import select
import shutil
import signal
import struct
import tempfile
import subprocess
import sys
import termios
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from vt import Screen  # noqa: E402

MOUSE_MODES = ("1000", "1002", "1006", "2004")       # press, drag, SGR coordinates, bracketed paste
PATIENCE = 45.0          # the longest wait for something to appear: a busy machine is slow, not wrong (PRP-0135)


def shows(*words: str):
    """A condition for pump(): every one of these words is on the screen."""
    return lambda text: all(w in text for w in words)


class Session:
    """One board process on its own pseudo-terminal, with the screen it would be showing."""

    def __init__(self, env: dict, argv: list[str], cols: int, rows: int):
        self.cols, self.rows = cols, rows
        self.master, slave = pty.openpty()
        set_size(slave, cols, rows)
        self.before = termios.tcgetattr(slave)
        self.err_r, err_w = os.pipe()
        self.proc = subprocess.Popen([sys.executable, "-P", "-m", "nyxus_board32", *argv], stdin=slave, stdout=slave,
                                     stderr=err_w, env=env, start_new_session=True, cwd="/")
        self.slave = slave            # kept open: the terminal settings are read back after exit
        os.close(err_w)
        self.screen = Screen(cols, rows)
        self.raw = bytearray()
        self.pending = b""
        self.overflowed = False

    def pump(self, seconds: float, until=None) -> bool:
        end = time.monotonic() + seconds
        while True:
            if until and until(self.screen.text()):
                return True
            left = end - time.monotonic()
            if left <= 0:
                return bool(until and until(self.screen.text()))
            r, _, _ = select.select([self.master], [], [], min(left, 0.1))
            if not r:
                continue
            try:
                chunk = os.read(self.master, 1 << 16)
            except OSError:
                return False
            if not chunk:
                return False
            self.raw.extend(chunk)
            data = self.pending + chunk
            cut = len(data)
            esc = data.rfind(b"\x1b")
            if esc != -1 and not any(64 <= b <= 126 for b in data[esc + 2:]):
                cut = esc
            while cut > 0 and (data[cut - 1] & 0xC0) == 0x80:
                cut -= 1
            if cut > 0 and data[cut - 1] >= 0xC0:
                cut -= 1
            self.pending = data[cut:]
            self.screen.feed(data[:cut].decode("utf-8", "replace"))

    def text(self) -> str:
        return self.screen.text()

    def keys(self, data: bytes, wait: float = 0.35) -> str:
        os.write(self.master, data)
        self.pump(wait)
        return self.text()

    def see(self, *needles: str, secs: float = 8.0) -> bool:
        return self.pump(secs, lambda t: all(n in t for n in needles))

    def gone(self, *needles: str, secs: float = 8.0) -> bool:
        return self.pump(secs, lambda t: not any(n in t for n in needles))

    def find(self, needle: str) -> tuple[int, int] | None:
        for y, line in enumerate(self.text().split("\n")):
            x = line.find(needle)
            if x >= 0:
                return x, y
        return None

    def click(self, needle: str, dx: int = 1, wait: float = 0.35, double: bool = False) -> bool:
        """A left click as the terminal reports it: SGR press then release, 1-based cell."""
        at = self.find(needle)
        if not at:
            return False
        x, y = at[0] + dx + 1, at[1] + 1
        for _ in range(2 if double else 1):
            os.write(self.master, f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m".encode())
        self.pump(wait)
        return True

    def wheel(self, needle: str, up: bool, n: int) -> bool:
        at = self.find(needle)
        if not at:
            return False
        os.write(self.master, (f"\x1b[<{64 if up else 65};{at[0] + 2};{at[1] + 1}M" * n).encode())
        self.pump(0.6)
        return True

    def resize(self, cols: int, rows: int) -> None:
        set_size(self.master, cols, rows)
        modes = self.screen.modes
        self.screen = Screen(cols, rows)
        self.screen.modes = modes
        os.kill(self.proc.pid, signal.SIGWINCH)
        self.pump(0.4)                 # a frame already in flight was laid out for the old size
        self.screen.overflow = 0
        self.pump(1.2)
        self.overflowed = self.overflowed or bool(self.screen.overflow)

    def finish(self, timeout: float = 6.0):
        """Wait for the exit. Returns (exit code, everything written, stderr, terminal settings restored?)."""
        end = time.monotonic() + timeout
        while self.proc.poll() is None and time.monotonic() < end:
            self.pump(0.1)
        if self.proc.poll() is None:
            self.proc.kill()
            rc = "TIMEOUT"
        else:
            rc = self.proc.returncode
        self.pump(0.3)
        stderr = b""
        while select.select([self.err_r], [], [], 0)[0]:
            chunk = os.read(self.err_r, 65536)
            if not chunk:
                break
            stderr += chunk
        same = termios.tcgetattr(self.slave) == self.before
        for fd in (self.slave, self.master, self.err_r):
            os.close(fd)
        return rc, bytes(self.raw).decode("utf-8", "replace"), stderr.decode("utf-8", "replace"), same

    def restored(self, text: str) -> dict[str, bool]:
        m = self.screen.modes
        return {"mouse reporting and bracketed paste switched off": not any(m.get(k) for k in MOUSE_MODES),
                "cursor shown again": m.get("25") is True,
                "alternate screen left": m.get("1049") is False and text.rstrip().endswith("\x1b[?1049l"),
                "line wrap back on": m.get("7") is True}


def cockpit_pass(world, cols: int, rows: int, resize: bool, png: str, font: str) -> dict[str, bool]:
    """The clickable cockpit, driven by mouse and keys, against the temporary board."""
    fb, ids = world.fb, world.ids
    alpha = os.path.join(world.vault, "alpha")
    long_msg = "LONGMSG " + "word " * 130 + "THE-END"
    fb.post("alpha", "head", "head-test-1", long_msg)
    held = fb.task("alpha", "Alpha held specialist task", specialist="fable", tier="flagship")
    for n in (3, 4):
        fb.strike(held, alpha + "/wt-h", (f"builder-fable-{n}", "claude-fable-5-2"), (f"verifier-sonnet-{n}", "claude-sonnet-5-5"),
                  specialist="fable")
    script = fb.write_root_script(os.path.join(world.tmp, "ROOT-pty.sh"), "pty")
    root = fb.stage_root("alpha", script, "builder-fable-1", "Fix the widget service", ids["building"])
    env = dict(world.env, TERM="xterm-ghostty")
    c: dict[str, bool] = {}

    def owner_feed() -> list[dict]:
        return [m for m in fb.cli("feed", "--project", "alpha", "--limit", "200") if m["author_role"] == "owner"]

    s = Session(env, ["--view", "mission", "--project", "alpha"], cols, rows)
    c["cockpit starts and draws every region"] = s.see("PROJECTS", "AGENTS & LANES", "MESSAGE BOARD", "NEEDS OWNER", "[+ New Project]",
                                                       "[+ Launch Agent]", "builder-fable-1", "Alpha Project", secs=20)
    c["mouse reporting and bracketed paste switched on"] = all(s.screen.modes.get(k) for k in MOUSE_MODES)
    if png and font:
        os.makedirs(png, exist_ok=True)
        s.pump(1.0)
        s.screen.png(os.path.join(png, "cockpit.png"), font)

    # sidebar: one click switches the whole board
    s.click("  beta", 3)
    c["click a sidebar project: every panel switches"] = (
        s.see("Beta Project", "builder-opus-9", "Beta only task", "Beta builder says hello from beta", "head-test-2")
        and s.gone("builder-fable-1", "Alpha theme polish", "alpha status note", "head-test-1"))
    s.click("  alpha", 3)
    c["click back: the first project returns"] = s.see("Alpha Project", "builder-fable-1", "alpha status note") and s.gone("Beta only task")
    c["a locked folder is listed by name only"] = "vault-secret" in s.text() and "LOCKED" in s.text()

    # agent tabs and the message board
    s.click("[fable]")
    c["click an agent tab: its console"] = s.see("ticket TK-", "worktree", "palette half done") and "alpha status note" not in s.text()
    s.click("[All Board]")
    c["click [All Board]: the whole feed again"] = s.see("LONGMSG") and "THE-END" not in s.text()
    s.click("LONGMSG")
    c["click a message: it expands"] = s.see("THE-END")
    s.click("LONGMSG")
    c["click again: it collapses"] = s.gone("THE-END")
    was = s.text()
    s.wheel("LONGMSG", True, 60)
    c["wheel up scrolls back through the feed"] = s.see("status note number 1:", "newer") and s.text() != was
    s.wheel("status note number 1:", False, 80)
    c["wheel down returns to the newest"] = s.see("LONGMSG")
    s.keys(b"\x1b[5~")
    up = "LONGMSG" not in s.text() or "newer" in s.text()
    s.keys(b"\x1b[F")
    c["PgUp and End do the same from the keyboard"] = up and s.see("LONGMSG")
    s.keys(b"\t")
    tab1 = s.see("HEAD")
    s.keys(b"\x1b[Z")
    c["Tab and Shift-Tab walk the tabs"] = tab1 and s.see("LONGMSG")

    # launch drawer
    n = len(world.dryrun())
    s.click("[+ Launch Agent]")
    drawer = s.see("LAUNCH INTO ALPHA", "Fable 5.2", "Opus 5.5", "Sonnet Verifier", "Antigravity", "Codex", "Gemini CLI", "Grok",
                   "Terminal", "Files")
    c["click [+ Launch Agent]: the drawer with every agent"] = drawer
    s.click("Terminal", 1, 0.5)
    picked = len(world.dryrun()) == n            # one click picks, it does not launch
    s.click("[Enter] Launch", 1, 0.8)
    new = world.dryrun()[n:]
    c["click an entry, then [Enter] Launch: it starts in that project"] = (
        picked and len(new) == 1 and "ghostty" in new[0] and new[0].endswith(f"--working-directory={alpha}"))
    c["launching closes the drawer"] = s.gone("LAUNCH INTO ALPHA")
    n = len(world.dryrun())
    s.click("[+ Launch Agent]")
    s.see("LAUNCH INTO ALPHA")
    s.click("Jail Shell", 1, 0.6)
    s.click("Jail Shell", 1, 0.8)                # a second click on the picked row launches it
    new = world.dryrun()[n:]
    c["a jailed entry is started through the jail, in a titled window"] = (
        len(new) == 1 and "nyxus-agent-run" in new[0] and "--sandbox jail" in new[0] and "NYXUS-AGENT:alpha:" in new[0])
    s.keys(b"\x1b")
    s.keys(b"L")
    c["L opens the same drawer; Esc closes it"] = s.see("LAUNCH INTO ALPHA") and (s.keys(b"\x1b") or True) and s.gone("LAUNCH INTO ALPHA")

    # composer and the Owner check
    before = len(owner_feed())
    s.click("[Type message")
    s.keys(b"pty hello from the owner", 0.5)
    typed = s.see("pty hello from the owner")
    s.keys(b"\r", 0.5)
    asked = s.see("This runs, exactly:", "nyx-board post --project alpha --role owner --agent-id owner", "[Enter] Confirm")
    c["click the composer, type, Enter: a confirmation sheet with the exact command"] = typed and asked
    c["nothing is posted before the Owner confirms"] = len(owner_feed()) == before
    s.keys(b"\r", 0.5)
    code = ""
    if s.see("type this code:", secs=15):
        lines = s.text().split("\n")
        i = next(i for i, ln in enumerate(lines) if "type this code:" in ln)
        x = lines[i].index("Owner check.")
        code = lines[i + 1][x:].split()[0]
    c["the board's own one-time code is shown for the Owner to type"] = len(code) >= 4 and code.isalnum()
    s.keys(code.encode(), 0.4)
    s.keys(b"\r", 0.5)
    done = s.see("Done. The board accepted it.", secs=15)
    mine = owner_feed()
    c["after the code, the message is in the board's database"] = (
        done and len(mine) == before + 1 and max(mine, key=lambda m: m["id"])["body"] == "@head pty hello from the owner")
    s.keys(b"\r", 0.5)
    c["and it shows up on the message board"] = s.see("@head pty hello from the owner")
    s.keys(b"M")
    os.write(s.master, b"\x1b[200~pasted line one\rpasted line two\x1b[201~")
    s.pump(0.6)
    t = s.text()
    c["pasted text with a newline is never sent"] = "pasted line one" in t and "This runs, exactly:" not in t and len(owner_feed()) == before + 1
    s.keys(b"\x15")
    s.keys(b"\x1b")

    # Owner strip, Stage Queue
    c["NEEDS OWNER strip lists what waits on the Owner"] = s.see("NEEDS OWNER (", f"{held} is held for you", f"{root['id']} staged")
    s.click(f"{root['id']} staged", 0)
    c["click a strip item: the staged script with its SHA-256 and path"] = s.see("STAGED ROOT SCRIPT", root["sha256"], script, "SHA-256 MATCHES")
    c["the board never ran sudo"] = not any(ln.startswith("sudo") for ln in world.dryrun())
    s.keys(b"\x1b")
    s.click("[Stage Queue")
    five = s.see("STAGED / QUEUED", "BUILDING", "STAGE 1 VERIFY", "STAGE 2 HEAD", "LANDED", "Alpha queued docs", "Alpha landed widget")
    c["click [Stage Queue]: the five-column pipeline"] = five and "NEEDS OWNER" in s.text()
    if png and font:
        s.screen.png(os.path.join(png, "cockpit-queue.png"), font)
    s.click("Alpha theme polish")
    c["click a card: its details, dependencies and worktree"] = s.see("DEPENDS ON", "WORKTREE", "wt-fable")
    s.keys(b"\x1b")
    s.keys(b"D")
    c["D leaves the Stage Queue"] = s.see("LONGMSG") and "STAGE 2 HEAD" not in s.text()

    # keyboard parity for the rest
    s.keys(b"P")
    hid = s.gone("[+ New Project]")
    s.keys(b"P")
    c["P hides and shows the sidebar"] = hid and s.see("[+ New Project]")
    s.keys(b"\x0b")
    pal = s.see("COMMAND PALETTE")
    s.keys(b"\x1b")
    s.keys(b"?")
    hlp = s.see("KEYS AND MOUSE")
    s.keys(b"\x1b")
    s.keys(b"U")
    use = s.see("USAGE · LOCAL LOGS", "https://claude.ai/settings/usage", "https://one.google.com/ai")
    s.keys(b"\x1b")
    s.click("[Usage]")
    use2 = s.see("USAGE · LOCAL LOGS")
    s.keys(b"\x1b")
    s.keys(b"\x0e")
    newp = s.see("NEW PROJECT", "Creates ", "/" + os.path.basename(world.vault) + "/<name>")   # a long path keeps its end
    s.keys(b"\x1b")
    c["Ctrl-K palette, ? help, U and [Usage], Ctrl-N new project"] = pal and hlp and use and use2 and newp and s.gone("NEW PROJECT")

    if resize:
        ok = True
        for size in ((236, 62), (136, 35), (100, 28), (80, 24), (cols, rows)):
            s.resize(*size)
            ok = ok and s.proc.poll() is None and "N Y X U S" in s.text()
            ok = ok and ("MESSAGE BOARD" if size[0] >= 110 and size[1] >= 34 else "needs at least 110 × 34") in s.text()
            if png and font:
                s.screen.png(os.path.join(png, f"cockpit-{size[0]}x{size[1]}.png"), font)
        c["cockpit survives resizes from 32-inch down to 80x24 (too small: says so)"] = ok and not s.overflowed
        c["sidebar is pinned open when wide"] = "[+ New Project]" in s.text()

    s.keys(b"q", 0.5)
    rc, text, stderr, same = s.finish()
    frames = text.count("\x1b[?2026h")
    c["cockpit: exit code 0, nothing on stderr"] = rc == 0 and not stderr.strip()
    c["cockpit: every frame inside a synchronized update"] = s.screen.unsynced_writes == 0 and frames == text.count("\x1b[?2026l")
    c["cockpit: screen never erased, nothing off-grid, no unknown sequences"] = (
        "\x1b[2J" not in text and "\x1b[J" not in text and s.screen.overflow == 0 and not s.screen.unknown)
    for name, ok in s.restored(text).items():
        c[f"after quit: {name}"] = ok
    c["after quit: terminal settings (echo, line mode) as they were"] = same
    if stderr.strip():
        print("--- cockpit stderr ---\n" + stderr)
    if s.screen.unknown:
        print("cockpit unknown:", s.screen.unknown[:10])

    # The terminal must come back however the board ends.
    s = Session(dict(env, NYXUS_BOARD32_CRASH_AFTER="30"), ["--view", "mission", "--project", "alpha"], cols, rows)
    rc, text, stderr, same = s.finish(20)
    c["after a crash: non-zero exit and the error is reported"] = rc not in (0, "TIMEOUT") and "crash requested" in stderr
    for name, ok in s.restored(text).items():
        c[f"after a crash: {name}"] = ok
    c["after a crash: terminal settings as they were"] = same
    for sig in (signal.SIGTERM, signal.SIGHUP):
        s = Session(env, ["--view", "mission", "--project", "alpha"], cols, rows)
        up = s.see("MESSAGE BOARD", secs=20)
        os.kill(s.proc.pid, sig)
        rc, text, stderr, same = s.finish(10)
        c[f"after {sig.name}: it stops promptly"] = up and rc != "TIMEOUT"
        for name, ok in s.restored(text).items():
            c[f"after {sig.name}: {name}"] = ok
        c[f"after {sig.name}: terminal settings as they were"] = same and not stderr.strip()
        if stderr.strip():
            print(f"--- stderr after {sig.name} ---\n" + stderr)
    return c


def set_size(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def library_fixture(base: str) -> dict:
    """Made-up projects, Claude sessions and artifacts for a dry run of the Library."""
    root = os.path.join(base, "projects")
    now = time.time()

    def put(path: str, text: str = "", mode: int = 0o644) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, mode)

    put(os.path.join(root, "alpha", "package.json"), '{"scripts": {"dev": "vite", "start": "node ."}}')
    put(os.path.join(root, "beta", "Cargo.toml"), "[package]\nname = \"beta\"\n")
    put(os.path.join(root, "gamma", "bin", "gamma"), "#!/bin/sh\n", 0o755)
    os.makedirs(os.path.join(root, "delta"))
    put(os.path.join(root, "vault-secret-notes", "package.json"), '{"scripts": {"dev": "x"}}')   # must never be read
    for age, name in ((100, "alpha"), (200, "beta"), (300, "gamma"), (400, "delta")):
        os.utime(os.path.join(root, name), (now - age, now - age))
    sess = os.path.join(base, "claude", "-x-alpha", "s1.jsonl")
    put(sess, json.dumps({"type": "summary"}) + "\n" + json.dumps({"cwd": os.path.join(root, "alpha")}) + "\n")
    os.utime(sess, (now - 100, now - 100))
    index = os.path.join(base, "artifacts.json")
    put(index, json.dumps({"imported": now - 3600, "artifacts": [
        {"title": "Zebra Report", "url": "https://claude.ai/artifact/fake1", "updated_at": "2026-12-15T10:00:00Z", "kind": "Docs"},
        {"title": "Mango Dashboard", "url": "https://claude.ai/artifact/fake2", "updated_at": "2026-12-10T10:00:00Z", "kind": "Page"},
        {"title": "Quartz Sheet", "url": "https://claude.ai/artifact/fake3", "updated_at": "2026-11-01T10:00:00Z", "kind": "Sheets"},
    ]}))
    dry = os.path.join(base, "launched.txt")
    state = os.path.join(base, "state.json")
    return {"root": root, "dry": dry, "state": state, "xdg": shutil.which("xdg-open") or "xdg-open", "env": {
        "NYXUS_BOARD32_LIBRARY_ROOTS": root, "NYXUS_BOARD32_CLAUDE_PROJECTS": os.path.join(base, "claude"),
        "NYXUS_BOARD32_ARTIFACTS": index, "NYXUS_BOARD32_DRYRUN": dry, "NYXUS_BOARD32_LIBRARY_STATE": state,
        "NYXUS_BOARD32_LOCKED_WORDS": "vault-secret,private-hold", "XDG_CONFIG_HOME": os.path.join(base, "config")}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cols", type=int, default=160)
    ap.add_argument("--rows", type=int, default=39)
    ap.add_argument("--seconds", type=float, default=12.0, help="time spent on each scene")
    ap.add_argument("--png", default="", help="directory for one screenshot per scene")
    ap.add_argument("--resize", action="store_true", help="also exercise live resizes")
    ap.add_argument("--hotswap", default="", metavar="DIR",
                    help="also test live scene plugins, using DIR as a throwaway XDG_CONFIG_HOME")
    ap.add_argument("--library", default="", metavar="DIR",
                    help="also test the Library, as a dry run against made-up projects and artifacts under DIR")
    ap.add_argument("--library-only", action="store_true",
                    help="run just the stand-alone Library against this machine (dry run: nothing is launched)")
    ap.add_argument("--extra-args", default="")
    ap.add_argument("--no-cockpit", action="store_true", help="skip the cockpit pass (mouse, composer, restore)")
    args = ap.parse_args()
    if args.library_only:
        return run(args, None)
    from cockpit_env import World
    world = World()
    try:
        return run(args, world)
    finally:
        world.close()


def run(args, world) -> int:
    master, slave = pty.openpty()
    set_size(slave, args.cols, args.rows)
    err_r, err_w = os.pipe()
    env = dict(world.env if world else os.environ, PYTHONPATH=ROOT, TERM="xterm-ghostty")
    if world and "--view" not in args.extra_args:
        args.extra_args += " --view ambient --project alpha"
    lib: dict = {}
    if args.library:
        os.makedirs(args.library, exist_ok=True)
        lib = library_fixture(tempfile.mkdtemp(prefix="run-", dir=args.library))
        env.update(lib["env"])
    if args.hotswap:
        # A fresh, empty config home each run, so no scene from an earlier
        # run is already there when the board starts. Set after the Library
        # fixture, which brings an XDG_CONFIG_HOME of its own: the board must
        # watch the very scenes folder this test writes into (PRP-0133).
        os.makedirs(args.hotswap, exist_ok=True)
        args.hotswap = tempfile.mkdtemp(prefix="run-", dir=args.hotswap)
        env["XDG_CONFIG_HOME"] = args.hotswap
    module = "nyxus_board32"
    if args.library_only:
        module = "nyxus_board32.library"
        env["NYXUS_BOARD32_DRYRUN"] = os.devnull   # nothing is launched, nothing is remembered
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", module, *args.extra_args.split()],
        stdin=slave, stdout=slave, stderr=err_w, env=env, start_new_session=True, cwd="/",
    )
    os.close(slave)
    os.close(err_w)

    screen = Screen(args.cols, args.rows)
    raw = bytearray()
    pending = b""
    shots: list[tuple[str, str]] = []
    font = subprocess.run(["fc-match", "-f", "%{file}", "JetBrainsMono Nerd Font:style=Regular"],
                          capture_output=True, text=True).stdout.strip()

    def pump(seconds: float, until=None, limit: float = PATIENCE) -> bool:
        """Read what the board draws for `seconds`. With `until`, keep reading after that (`limit` in all)
        while it is not yet true of the text on the screen; returns whether it became true."""
        nonlocal pending
        start = time.monotonic()
        while True:
            now = time.monotonic()
            left = start + seconds - now
            if left <= 0:
                if until is None or until(screen.text()):
                    return True
                if now >= start + limit:
                    return False
                left = 0.1
            r, _, _ = select.select([master], [], [], left)
            if not r:
                continue
            try:
                chunk = os.read(master, 1 << 16)
            except OSError:
                break
            if not chunk:
                break
            raw.extend(chunk)
            data = pending + chunk
            # Hold back a trailing partial escape or UTF-8 sequence.
            cut = len(data)
            esc = data.rfind(b"\x1b")
            if esc != -1 and not any(64 <= b <= 126 for b in data[esc + 2:]):
                cut = esc
            while cut > 0 and (data[cut - 1] & 0xC0) == 0x80:
                cut -= 1
            if cut > 0 and data[cut - 1] >= 0xC0:
                cut -= 1
            pending = data[cut:]
            screen.feed(data[:cut].decode("utf-8", "replace"))
        return until is None or until(screen.text())       # the board is gone: judge what it left

    def shot(name: str) -> None:
        shots.append((name, screen.text()))
        if args.png and font:
            os.makedirs(args.png, exist_ok=True)
            screen.png(os.path.join(args.png, f"{name}.png"), font)

    def press(data: bytes, wait: float = 0.3) -> str:
        os.write(master, data)
        pump(wait)
        return screen.text()

    t0 = time.monotonic()
    if args.library_only:
        pump(1.5)
        opened = screen.text()
        shot("library-projects")
        press(b"\x1b[B")
        press(b"\x1b[B")
        moved = screen.text()
        press(b"\x1b")             # empty search box: Esc closes
        pump(0.5)
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = "TIMEOUT"
        text = bytes(raw).decode("utf-8", "replace")
        frames = text.count("\x1b[?2026h")
        stderr = os.read(err_r, 65536) if select.select([err_r], [], [], 0)[0] else b""
        checks = {
            "exit code 0": rc == 0,
            "nothing on stderr": not stderr.strip(),
            "library drawn": " LIBRARY " in opened and "+ New project" in opened and "L I B R A R Y" in opened,
            "selection moves": opened != moved,
            "every frame inside a synchronized update": screen.unsynced_writes == 0 and frames == text.count("\x1b[?2026l"),
            "screen never erased (no flash)": "\x1b[2J" not in text and "\x1b[J" not in text,
            "nothing drawn off-grid": screen.overflow == 0,
            "no unknown escape sequences": not screen.unknown,
            "alt screen entered and left": text.startswith("\x1b[?1049h") and text.rstrip().endswith("\x1b[?1049l"),
        }
        print(f"library alone: frames={frames}  bytes={len(raw):,}")
        for name, ok in checks.items():
            print(f"  {'PASS' if ok else 'FAIL'}  {name}")
        if stderr.strip():
            print("--- stderr ---\n" + stderr.decode("utf-8", "replace"))
        return 0 if all(checks.values()) else 1

    pump(args.seconds, shows("tasks landed", "ETA"))      # scene 1, once the first board fetch is in
    shot("1-mission")
    for key, name, title in ((b"2", "2-planet", "ROTATING PLANET"), (b"3", "3-starfield", "TWINKLING STARFIELD"),
                             (b"4", "4-wave", "LIVE WAVE"), (b"5", "5-emblem", "NYXUS EMBLEM")):
        os.write(master, key)
        pump(args.seconds, shows(title))
        shot(name)
    os.write(master, b"c")        # cycle wraps back to scene 1
    pump(1.5, shows("MISSION PROGRESS"))
    cycled = screen.text()

    swap: dict[str, bool] = {}
    if args.hotswap:
        d = os.path.join(env["XDG_CONFIG_HOME"], "nyxus-board-32", "scenes")
        swap["scenes folder is the one the board watches"] = os.path.realpath(d).startswith(
            os.path.realpath(args.hotswap) + os.sep)
        os.makedirs(d, exist_ok=True)
        rain = os.path.join(d, "rain.py")

        def write(path: str, src: str) -> None:
            with open(path + ".tmp", "w") as f:
                f.write(src)
            os.replace(path + ".tmp", path)

        def switch_to(key: bytes, *words: str) -> bool:
            """Press a new scene's key until it is up: before the board has found the file, the key does nothing."""
            end = time.monotonic() + PATIENCE
            while time.monotonic() < end:
                os.write(master, key)
                if pump(1.5, shows(*words), 3.0):
                    return True
            return False

        with open(os.path.join(ROOT, "examples", "rain.py")) as f:
            good = f.read()
        write(rain, good)                       # a new plugin appears while running
        pump(2.5)
        swap["new scene file picked up live"] = switch_to(b"6", "PLUM RAIN", "6 Plum Rain")
        write(rain, good.replace('"Plum Rain"', '"Crimson Rain"'))   # edited in place
        swap["edited scene reloads in place"] = pump(2.5, shows("CRIMSON RAIN"))
        write(rain, good.replace("load = ", "load = 1 / 0 + "))      # raises at render time
        swap["scene that raises is contained"] = pump(2.5, shows("ZeroDivisionError", "BOARD FEED"))
        write(rain, "class Broken(:\n")                              # does not even parse
        swap["unparseable scene is reported, board lives"] = pump(2.5, shows("SyntaxError")) and proc.poll() is None
        write(rain, good)                                             # fixed again
        swap["fixed scene recovers by itself"] = pump(2.5, lambda t: "PLUM RAIN" in t and "Error" not in t)
        art = "   _..._\n .'     '.\n:    o    :\n '._   _.'\n"
        write(os.path.join(d, "moon.txt"), art)
        pump(2.5)                               # it sorts after rain (order 50)
        swap["plain .txt art becomes a scene"] = switch_to(b"7", "MOON", "'._   _.'")
        shot("7-textart")
        os.write(master, b"1")
        pump(1.0, shows("MISSION PROGRESS"))

    libc: dict[str, bool] = {}
    if lib:
        root = lib["root"]

        def dry() -> list[str]:
            try:
                with open(lib["dry"]) as f:
                    return f.read().splitlines()
            except OSError:
                return []

        def last() -> str:
            lines = dry()
            return lines[-1] if lines else ""

        def row_of(name: str) -> int:
            """Screen row of a project in the list (the left 70 columns), or -1."""
            for i, ln in enumerate(screen.text().split("\n")):
                if i >= 5 and f" {name} " in ln[:70] + " ":
                    return i
            return -1

        UP, DOWN, RIGHT, LEFT, END = b"\x1b[A", b"\x1b[B", b"\x1b[C", b"\x1b[D", b"\x1b[F"
        ESC, ENTER = b"\x1b", b"\r"

        t = press(b"o", 0.8)
        libc["library opens over the board"] = " LIBRARY " in t and "+ New project" in t and "PROJECTS 5" in t and "BOARD FEED" not in t
        libc["opens on the first project, not the New row"] = "▸ alpha" in t
        if args.png:
            shot("lib-projects")
        press(ENTER)
        libc["Terminal is the first-time action"] = last().endswith(f"--working-directory={root}/alpha") and " -e " not in last()
        press(RIGHT); press(ENTER)
        libc["Claude starts claude there, then a shell"] = f"--working-directory={root}/alpha -e " in last() and "claude; exec " in last()
        press(RIGHT); press(ENTER)
        libc["Resume continues the last session"] = f"--working-directory={root}/alpha -e " in last() and "claude --continue; exec " in last()
        press(RIGHT); press(ENTER)
        libc["Run uses the detected command"] = f"--working-directory={root}/alpha -e " in last() and "npm run dev; exec " in last()
        press(RIGHT); press(ENTER)
        libc["Files opens the folder"] = last().endswith(f"xdg-open {root}/alpha")
        press(DOWN); press(UP); press(ENTER)
        libc["a project remembers its last action"] = last().endswith(f"xdg-open {root}/alpha") and len(dry()) == 6
        press(DOWN); press(ENTER)
        libc["another project still starts on Terminal"] = last().endswith(f"--working-directory={root}/beta")
        libc["most recently opened moves to the top"] = 0 < row_of("beta") < row_of("alpha") < row_of("gamma")
        press(DOWN); press(DOWN)
        press(b"\x10")
        t = screen.text()
        libc["Ctrl-P pins: pinned first, marked"] = 0 < row_of("gamma") < row_of("beta") and "★ gamma" in t
        try:
            with open(lib["state"]) as f:
                st = json.load(f)["projects"]
        except (OSError, ValueError, KeyError):
            st = {}
        libc["pins and recents are saved"] = (st.get(f"{root}/gamma", {}).get("pinned") is True
                                              and st.get(f"{root}/alpha", {}).get("action") == "files"
                                              and st.get(f"{root}/beta", {}).get("opened", 0) > st.get(f"{root}/alpha", {}).get("opened", 0) > 0)
        press(b"\x10")
        libc["Ctrl-P again unpins"] = row_of("beta") < row_of("alpha") < row_of("gamma") and "★" not in screen.text()
        t = press(b"bet", 0.5)
        libc["typing filters the list"] = "▸ beta" in t and row_of("gamma") == -1 and row_of("alpha") == -1 and "+ New project" not in t
        press(ENTER)
        libc["Enter opens the match"] = last().endswith(f"--working-directory={root}/beta")
        t = press(ESC)
        libc["Esc clears the search first"] = row_of("gamma") > 0 and " LIBRARY " in t
        n = len(dry())
        t = press(b"del\r", 0.5)
        libc["pasted text never launches"] = len(dry()) == n and "▸ delta" in t
        press(ESC)
        t = press(END)
        kus = row_of("vault-secret-notes")
        krow = screen.text().split("\n")[kus] if kus > 0 else ""
        libc["locked folder is listed by name only"] = "▸ vault-secret-notes" in t and "locked" in krow and "npm" not in krow and "Locked." in t
        n = len(dry())
        press(ENTER); press(RIGHT); press(ENTER); press(RIGHT); press(ENTER); press(LEFT); press(ENTER)
        kl = dry()[n:]
        libc["locked folder offers only Terminal and Files"] = (
            len(kl) == 4 and all("vault-secret-notes" in ln for ln in kl) and not any(" -e " in ln or "-lc" in ln or "npm" in ln for ln in kl)
            and sum(ln.startswith(lib["xdg"]) for ln in kl) == 2)
        t = press(b"\x0e", 0.5)
        libc["Ctrl-N asks for a name"] = "NEW PROJECT" in t and "Name" in t and "Will create" in t
        t = press(ESC)
        libc["Esc cancels naming, not the library"] = " LIBRARY " in t and "Search" in t and "Will create" not in t
        press(b"\x1b[H")           # Home: the New row
        press(ENTER, 0.5)
        n = len(dry())
        press(b"Alpha", 0.4)
        t = press(ENTER, 0.4)
        libc["an existing name is refused (any case)"] = "That name is taken" in t and len(dry()) == n
        press(b"\x15")
        press(b"my vault-secret/..", 0.4)
        t = press(ENTER, 0.4)
        libc["slashes and spaces cannot be typed; reserved name refused"] = "myvault-secret.." in t and "reserved" in t and len(dry()) == n
        press(b"\x15")
        press(b".hidden", 0.4)
        t = press(ENTER, 0.4)
        libc["a leading dot is refused"] = "Start with a letter or digit" in t and len(dry()) == n
        press(b"\x15")
        t = press(b"fresh-one", 0.5)
        libc["the folder to be created is shown first"] = "Will create" in t and "fresh-one" in t and "mkdir" in t
        if args.png:
            shot("lib-new")
        press(RIGHT)
        t = press(ENTER, 0.8)
        made = dry()[n:]
        libc["new project: mkdir, then the chosen action there"] = (
            len(made) == 2 and made[0] == f"mkdir {root}/fresh-one"
            and f"--working-directory={root}/fresh-one -e " in made[1] and "claude; exec " in made[1])
        libc["a dry run creates nothing"] = not os.path.exists(f"{root}/fresh-one") and not os.path.exists(os.path.expanduser("~/Projects/fresh-one"))
        t = press(b"\t", 0.5)
        libc["Tab shows the artifacts"] = "Zebra Report" in t and "ARTIFACTS 3" in t and "as of" in t and "▸ Zebra Report" in t
        if args.png:
            shot("lib-artifacts")
        press(b"mango", 0.5)
        press(ENTER)
        libc["an artifact opens in the browser"] = last().endswith("xdg-open https://claude.ai/artifact/fake2")
        press(ESC)
        ok = True
        for cols, rows in ((136, 35), (args.cols, args.rows)):
            set_size(master, cols, rows)
            screen = Screen(cols, rows)
            os.kill(proc.pid, signal.SIGWINCH)
            pump(0.4)
            screen.overflow = 0
            pump(1.0)
            ok = ok and screen.overflow == 0 and " LIBRARY " in screen.text() and "Zebra Report" in screen.text()
        libc["resize while the library is open"] = ok
        t = press(ESC, 1.0)
        libc["Esc returns to the board"] = (" LIBRARY " not in t and "Zebra Report" not in t and "BOARD FEED" in t
                                            and "WORKER LANES" in t and "MISSION PROGRESS" in t and proc.poll() is None)
        sys.path.insert(0, ROOT)
        from nyxus_board32.term import _parse_keys
        libc["key names parse"] = (_parse_keys("\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F\x1b[5~\x1b[6~\x1b[15~\x1b[1~\x1b[4~\x1b[200~")
                                   == ["up", "down", "right", "left", "home", "end", "pgup", "pgdn", "f5", "home", "end"]
                                   and _parse_keys("\x1b") == ["\x1b"])

    resize_ok = True
    if args.resize:
        for cols, rows in ((176, 44), (136, 35), (90, 20), (args.cols, args.rows)):
            set_size(master, cols, rows)
            screen = Screen(cols, rows)
            os.kill(proc.pid, signal.SIGWINCH)
            # A frame already in flight was laid out for the old size (a
            # real terminal clips it). Judge only what follows the resize.
            pump(0.4)
            screen.overflow = 0
            pump(1.2)
            if screen.overflow:
                resize_ok = False
            shot(f"resize-{cols}x{rows}")

    os.write(master, b"q")
    pump(1.0)
    try:
        rc = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = "TIMEOUT"
    elapsed = time.monotonic() - t0
    stderr = b""
    while True:
        r, _, _ = select.select([err_r], [], [], 0)
        if not r:
            break
        chunk = os.read(err_r, 65536)
        if not chunk:
            break
        stderr += chunk

    text = bytes(raw).decode("utf-8", "replace")
    frames = text.count("\x1b[?2026h")
    checks = {
        "exit code 0": rc == 0,
        "nothing on stderr": not stderr.strip(),
        "every frame inside a synchronized update": screen.unsynced_writes == 0 and frames == text.count("\x1b[?2026l"),
        "screen never erased (no flash)": "\x1b[2J" not in text and "\x1b[J" not in text,
        "nothing drawn off-grid": screen.overflow == 0 and resize_ok,
        "no unknown escape sequences": not screen.unknown,
        "alt screen entered and left": text.startswith("\x1b[?1049h") and text.rstrip().endswith("\x1b[?1049l"),
        "cursor restored": "\x1b[?25h" in text[-40:],
        "cycle returned to scene 1 (Mission Progress, the default)": "MISSION PROGRESS" in cycled,
        "all five scenes shown, Mission Progress first": all(t in s for (_, s), t in zip(
            shots, ("MISSION PROGRESS", "ROTATING PLANET", "TWINKLING STARFIELD", "LIVE WAVE", "NYXUS EMBLEM"))),
        "mission scene shows live progress": "tasks landed" in shots[0][1] and "ETA" in shots[0][1],
    }
    checks.update(swap)
    checks.update(libc)
    if world and not args.no_cockpit:
        checks.update(cockpit_pass(world, max(args.cols, 200), max(args.rows, 54), args.resize, args.png, font))
    print(f"ran {elapsed:.1f}s  frames={frames}  ({frames / elapsed:.1f} fps avg)  "
          f"bytes={len(raw):,}  ({len(raw) / max(1, frames):,.0f} B/frame)")
    for name, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if stderr.strip():
        print("--- stderr ---\n" + stderr.decode("utf-8", "replace"))
    if screen.unknown:
        print("unknown:", screen.unknown[:10])
    out = os.environ.get("NB32_DUMP")
    if out:
        os.makedirs(out, exist_ok=True)
        for name, s in shots:
            with open(os.path.join(out, name + ".txt"), "w") as f:
                f.write(s + "\n")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
