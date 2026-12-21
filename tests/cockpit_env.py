"""A complete made-up world for cockpit tests: board, vault, config, fake tools.

    World()            a temporary nyxus-board (tests/fakeboard.py), a vault
                       with four projects (two registered, one local, one
                       locked), private XDG folders, and stand-ins for
                       hyprctl / gh / notify-send that only write a log
    world.env          the environment a board process needs to live in it
    world.apply()      put that environment on this process (in-process tests)

Nothing in here points at the real ~/.nyxus/control, ~/Projects or
~/.claude: every path is under one temporary folder.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

from fakeboard import FakeBoard  # noqa: E402

FAKE_HYPRCTL = """#!/usr/bin/env python3
import json, os, sys
log = os.environ["NYXUS_TEST_TOOL_LOG"]
with open(log, "a") as f:
    f.write("hyprctl " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["-j", "clients"]:
    try:
        print(open(os.environ["NYXUS_TEST_CLIENTS"]).read())
    except OSError:
        print("[]")
else:
    print("ok")
"""
FAKE_GH = """#!/usr/bin/env python3
import os, sys
with open(os.environ["NYXUS_TEST_TOOL_LOG"], "a") as f:
    f.write("gh " + " ".join(sys.argv[1:]) + "\\n")
mode = os.environ.get("NYXUS_TEST_GH_MODE", "ok")
a = sys.argv[1:]
if a[:2] == ["auth", "status"]:
    print("github.com\\n  ✓ Logged in to github.com account test-user (keyring)")
elif mode == "offline":
    print("error connecting to api.github.com\\ncheck your internet connection", file=sys.stderr); sys.exit(1)
elif a[:2] == ["pr", "list"]:
    print('[{"number": 7, "title": "Add the widget", "isDraft": false}]')
elif a[:2] == ["issue", "list"]:
    print('[{"number": 3, "title": "Widget is upside down"}]')
elif a[:2] == ["repo", "create"]:
    print("https://github.com/test-user/" + a[2])
"""
FAKE_NOTIFY = """#!/bin/sh
echo "notify-send $*" >> "$NYXUS_TEST_TOOL_LOG"
"""


def git(cwd: str, *args: str) -> str:
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    p = subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr}")
    return p.stdout


def put(path: str, text: str = "x\n", mode: int | None = None) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)
    return path


class World:
    def __init__(self, seed: bool = True):
        self.fb = FakeBoard()
        t = self.tmp = self.fb.tmp
        self.vault = os.path.join(t, "Projects")
        self.tool_log = os.path.join(t, "tools.log")
        self.dry = os.path.join(t, "dryrun.log")
        self.clients = os.path.join(t, "clients.json")
        bin_ = os.path.join(t, "bin")
        for name, src in (("hyprctl", FAKE_HYPRCTL), ("gh", FAKE_GH), ("notify-send", FAKE_NOTIFY)):
            put(os.path.join(bin_, name), src, 0o755)
        put(self.tool_log, "")
        put(self.clients, "[]")
        for name in ("alpha", "beta", "gamma"):
            os.makedirs(os.path.join(self.vault, name))
        put(os.path.join(self.vault, "vault-secret", "model.bin"), "locked\n")
        put(os.path.join(self.vault, "alpha", "README.md"), "alpha\n")
        git(os.path.join(self.vault, "alpha"), "init", "-q")
        git(os.path.join(self.vault, "alpha"), "add", "-A")
        git(os.path.join(self.vault, "alpha"), "commit", "-q", "-m", "first")
        self.env = dict(self.fb.env)
        self.env.update({
            "NYXUS_BOARD32_VAULT": self.vault, "NYXUS_BOARD32_DRYRUN": self.dry,
            "NYXUS_BOARD32_LOCKED_WORDS": "vault-secret,private-hold",
            "NYXUS_BOARD32_TMUX": "off", "NYXUS_BOARD32_TMUX_SOCKET": "nyxus-test-%d" % os.getpid(),
            "NYXUS_BOARD32_HYPRCTL": os.path.join(bin_, "hyprctl"), "NYXUS_BOARD32_GH": os.path.join(bin_, "gh"),
            "NYXUS_BOARD32_NOTIFY_SEND": os.path.join(bin_, "notify-send"),
            "NYXUS_BOARD32_USAGE_HOME": os.path.join(t, "usagehome"), "NYXUS_BOARD32_NO_NOTIFIER": "1",
            "NYXUS_BOARD32_LIBRARY_STATE": os.path.join(t, "state", "library-state.json"),
            "NYXUS_TEST_TOOL_LOG": self.tool_log, "NYXUS_TEST_CLIENTS": self.clients,
            "XDG_STATE_HOME": os.path.join(t, "state"), "XDG_RUNTIME_DIR": os.path.join(t, "run"),
            "XDG_CONFIG_HOME": os.path.join(t, "config"), "XDG_DATA_HOME": os.path.join(t, "data"),
            "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1",
        })
        for d in ("state", "run", "config", "data", "usagehome"):
            os.makedirs(os.path.join(t, d), mode=0o700, exist_ok=True)
        os.chmod(os.path.join(t, "run"), stat.S_IRWXU)
        self._saved: dict | None = None
        self.ids: dict = {}
        if seed:
            self.seed()

    def seed(self) -> None:
        """Two board projects with different work in flight."""
        fb, a, b = self.fb, os.path.join(self.vault, "alpha"), os.path.join(self.vault, "beta")
        fb.project("alpha", a, "Alpha Project")
        fb.project("beta", b, "Beta Project")
        fb.head("alpha")
        fb.head("beta", "head-test-2")
        i = self.ids
        i["landed"] = fb.full_cycle("alpha", "Alpha landed widget", a + "/wt-landed")
        i["building"] = fb.task("alpha", "Alpha theme polish", specialist="fable", tier="flagship")
        i["fable_ticket"] = fb.ticket(i["building"], "builder", a + "/wt-fable", specialist="fable")
        fb.take(i["fable_ticket"], "builder-fable-1", "claude-fable-5-2", "fable")
        i["verify"] = fb.full_cycle("alpha", "Alpha parser rewrite", a + "/wt-verify", upto="STAGE_1_VERIFY")
        i["queued"] = fb.task("alpha", "Alpha queued docs", priority=1)
        for n in range(1, 31):
            fb.post("alpha", "head", "head-test-1", f"alpha status note number {n}: all quiet on the alpha front")
        fb.post("alpha", "builder", "builder-fable-1", "Alpha fable progress: palette half done", task=i["building"])
        i["beta_task"] = fb.task("beta", "Beta only task", "head-test-2")
        bt = fb.ticket(i["beta_task"], "builder", b + "/wt-beta", "head-test-2")
        fb.take(bt, "builder-opus-9", "claude-opus-5-5")
        fb.post("beta", "builder", "builder-opus-9", "Beta builder says hello from beta", task=i["beta_task"])

    def apply(self) -> None:
        """Make this process live in the world (for in-process tests)."""
        self._saved = dict(os.environ)
        for k in [k for k in os.environ if k.startswith(("NYX_BOARD_", "NYXUS_BOARD32_"))]:
            del os.environ[k]
        os.environ.update(self.env)

    def close(self) -> None:
        if self._saved is not None:
            # pytest keeps its own bookkeeping in PYTEST_* variables while a test
            # runs and deletes them afterwards; leave those exactly as they are now.
            runner = {k: v for k, v in os.environ.items() if k.startswith("PYTEST_")}
            os.environ.clear()
            os.environ.update({k: v for k, v in self._saved.items() if not k.startswith("PYTEST_")})
            os.environ.update(runner)
            self._saved = None
        self.fb.stop()

    def tools(self) -> str:
        with open(self.tool_log) as f:
            return f.read()

    def dryrun(self) -> list[str]:
        try:
            with open(self.dry) as f:
                return f.read().splitlines()
        except OSError:
            return []


class WorldProxy:
    """Lifecycle-managed World wrapper so multi-module unittest runs stay isolated."""

    def __init__(self) -> None:
        self._w: World | None = None

    def open(self, extra_env: dict[str, str] | None = None) -> World:
        if self._w is not None:
            self.close()
        saved = dict(os.environ)
        try:
            if extra_env:
                os.environ.update(extra_env)
            w = World()
        except Exception:
            os.environ.clear()
            os.environ.update(saved)
            raise
        os.environ.clear()
        os.environ.update(saved)
        if extra_env:
            w.env.update(extra_env)
        w.apply()
        self._w = w
        return w

    def ensure(self) -> World:
        if self._w is None:
            return self.open()
        return self._w

    def close(self) -> None:
        if self._w is not None:
            w, self._w = self._w, None
            w.close()

    def __getattr__(self, name: str):
        return getattr(self.ensure(), name)
