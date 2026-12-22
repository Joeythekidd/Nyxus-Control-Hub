"""macOS peer credentials and Owner TTY checks, run on any OS (PRP-0132).

The daemon asks the kernel who is on the other end of its socket. On macOS
that is LOCAL_PEERCRED (struct xucred: uid, groups) and LOCAL_PEERPID (pid);
the Owner's terminal is confirmed with `ps -o uid=,tty=` (a real controlling
terminal, same uid) and `lsof -a -p PID -d 0,1` (stdin and stdout are terminal
devices, the macOS equivalent of /proc/<pid>/fd on Linux).

Everything macOS-specific is mocked here: sys.platform, getsockopt, the ps and
lsof output and the /dev entries. What is proven: a real macOS terminal
passes; no terminal (??), a different uid, a recycled pid, stdin/stdout that
are pipes, a missing lsof and every malformed answer are refused; nothing in
the engine needs SO_PEERCRED or /proc to import or run on macOS.
"""

from __future__ import annotations

import json
import os
import stat
import struct
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from nyxus_board import protocol
from nyxus_board.daemon import ControlPlaneDaemon
from nyxus_board.errors import PermissionDeniedError
from nyxus_board.protocol import PeerCredentials, get_peer_credentials, verify_peer_interactive_tty
from nyxus_board.writegate import ProcTree, pick_harness

SRC = str(Path(__file__).resolve().parent.parent / "src")
UID, GID, PID = 501, 20, 4242
TTY = "/dev/ttys003"


def xucred(uid: int = UID, groups: tuple[int, ...] = (GID, 12, 61), version: int = 0, ngroups: int | None = None) -> bytes:
    gs = list(groups) + [0] * (16 - len(groups))
    return struct.pack("=IIhxx16I", version, uid, len(groups) if ngroups is None else ngroups, *gs)


class FakeConn:
    """Answers getsockopt the way a macOS AF_UNIX socket does, and records every call."""

    def __init__(self, cred: object = None, pid: object = PID, cred_exc: BaseException | None = None,
                 pid_exc: BaseException | None = None) -> None:
        self.cred = xucred() if cred is None else cred
        self.pid, self.cred_exc, self.pid_exc = pid, cred_exc, pid_exc
        self.calls: list[tuple] = []

    def getsockopt(self, level: int, opt: int, buflen: int | None = None):
        self.calls.append((level, opt, buflen))
        if (level, opt) == (0, 0x001):
            if self.cred_exc:
                raise self.cred_exc
            return self.cred
        if (level, opt) == (0, 0x002):
            if self.pid_exc:
                raise self.pid_exc
            return self.pid
        raise OSError(92, "Protocol not available")


def runner(ps: str | None = f"  {UID} ttys003\n",
           lsof: str | None = f"p{PID}\nf0\nn{TTY}\nf1\nn{TTY}\n",
           parent: str | None = "1 Mon Dec 21 18:10:02 2026 /bin/zsh\n"):
    """A fake for protocol._run_tool: canned ps / lsof output, and a log of what was run."""
    log: list[list[str]] = []

    def run(argv: list[str]) -> str | None:
        log.append(list(argv))
        if argv[:3] == ["ps", "-o", "ppid=,lstart=,comm="]:
            return parent            # who started it: the other question asked of an Owner's terminal
        return {"ps": ps, "lsof": lsof}.get(argv[0])
    run.log = log  # type: ignore[attr-defined]
    return run


def fake_stat(char_devices: tuple[str, ...] = (TTY,), regular: tuple[str, ...] = ()):
    real = os.stat

    def st(path, *a, **kw):
        p = os.fspath(path)
        if p in char_devices:
            return os.stat_result((stat.S_IFCHR | 0o620, 0, 0, 1, UID, 4, 0, 0, 0, 0))
        if p in regular:
            return os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, UID, 20, 0, 0, 0, 0))
        if p.startswith("/dev/tty") or p.startswith("/dev/pts"):
            raise FileNotFoundError(2, "No such file or directory", p)
        return real(path, *a, **kw)
    return mock.patch.object(protocol.os, "stat", st)


# ── LOCAL_PEERCRED + LOCAL_PEERPID ───────────────────────────────────────
class DarwinPeerCredentials(unittest.TestCase):
    def test_valid_xucred_and_pid(self) -> None:
        conn = FakeConn()
        peer = get_peer_credentials(conn, platform="darwin")
        self.assertEqual(peer, PeerCredentials(pid=PID, uid=UID, gid=GID))
        self.assertEqual(conn.calls, [(0, 0x001, 76), (0, 0x002, None)], "SOL_LOCAL/LOCAL_PEERCRED, then LOCAL_PEERPID")

    def test_sys_platform_darwin_is_detected_by_default(self) -> None:
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(get_peer_credentials(FakeConn()), PeerCredentials(PID, UID, GID))

    def test_pid_given_as_bytes(self) -> None:
        peer = get_peer_credentials(FakeConn(pid=struct.pack("=i", 777)), platform="darwin")
        self.assertEqual(peer, PeerCredentials(pid=777, uid=UID, gid=GID))

    def test_malformed_credentials_are_refused(self) -> None:
        for label, conn in (
            ("short buffer", FakeConn(cred=xucred()[:40])),
            ("empty", FakeConn(cred=b"")),
            ("not bytes", FakeConn(cred=12345)),
            ("unknown xucred version", FakeConn(cred=xucred(version=1))),
            ("no groups", FakeConn(cred=xucred(ngroups=0))),
            ("negative groups", FakeConn(cred=xucred(ngroups=-1))),
            ("too many groups", FakeConn(cred=xucred(ngroups=17))),
            ("getsockopt fails", FakeConn(cred_exc=OSError(22, "Invalid argument"))),
        ):
            with self.subTest(label):
                self.assertIsNone(get_peer_credentials(conn, platform="darwin"))

    def test_no_pid_means_uid_only_and_never_an_owner_tty(self) -> None:
        for conn in (FakeConn(pid_exc=OSError(42, "Protocol not available")), FakeConn(pid=0), FakeConn(pid=-5),
                     FakeConn(pid=b"\x01")):
            peer = get_peer_credentials(conn, platform="darwin")
            self.assertEqual((peer.uid, peer.pid), (UID, 0))
            run = runner()
            with fake_stat():
                self.assertFalse(verify_peer_interactive_tty(peer, platform="darwin", run=run))
            self.assertEqual(run.log, [], "no pid: nothing to look up, nothing passes")

    def test_linux_path_without_so_peercred_is_none_not_attributeerror(self) -> None:
        saved = socket_attr = getattr(protocol.socket, "SO_PEERCRED", None)
        try:
            if socket_attr is not None:
                delattr(protocol.socket, "SO_PEERCRED")
            self.assertIsNone(get_peer_credentials(FakeConn(), platform="linux"))
            # The macOS path never reaches for the Linux constant at all.
            self.assertEqual(get_peer_credentials(FakeConn(), platform="darwin"), PeerCredentials(PID, UID, GID))
        finally:
            if saved is not None:
                protocol.socket.SO_PEERCRED = saved

    def test_other_platforms_are_unknown(self) -> None:
        for plat in ("win32", "freebsd14", "cygwin", ""):
            with self.subTest(plat=plat):
                self.assertIsNone(get_peer_credentials(FakeConn(), platform=plat))
                self.assertFalse(verify_peer_interactive_tty(PeerCredentials(PID, UID, GID), platform=plat,
                                                             run=runner()))

    def test_engine_imports_and_runs_with_a_macos_socket_module(self) -> None:
        """A fresh interpreter where `socket` has no SO_PEERCRED and sys.platform is darwin."""
        code = (
            "import socket, sys\n"
            "if hasattr(socket, 'SO_PEERCRED'): del socket.SO_PEERCRED\n"
            "sys.platform = 'darwin'\n"
            "import nyxus_board.protocol as p, nyxus_board.daemon, nyxus_board.client, nyxus_board.cli\n"
            "import nyxus_board.writegate, nyxus_board.writegate_engine, nyxus_board.hooks, nyxus_board.mcp_server\n"
            "class C:\n"
            "    def getsockopt(self, level, opt, n=None):\n"
            "        import struct\n"
            "        if (level, opt) == (0, 1): return struct.pack('=IIhxx16I', 0, 501, 1, 20, *[0]*15)\n"
            "        if (level, opt) == (0, 2): return 99\n"
            "        raise OSError('no')\n"
            "print(p.get_peer_credentials(C()))\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, PYTHONPATH=SRC),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(proc.stdout.strip(), "PeerCredentials(pid=99, uid=501, gid=20)")


# ── the Owner's terminal: ps + lsof ──────────────────────────────────────
class DarwinInteractiveTTY(unittest.TestCase):
    peer = PeerCredentials(pid=PID, uid=UID, gid=GID)

    def check(self, run, **stat_kw) -> bool:
        with fake_stat(**stat_kw):
            return verify_peer_interactive_tty(self.peer, platform="darwin", run=run)

    def test_a_real_macos_terminal_passes(self) -> None:
        run = runner()
        self.assertTrue(self.check(run))
        self.assertEqual(run.log, [["ps", "-o", "uid=,tty=", "-p", str(PID)],
                                   ["lsof", "-n", "-P", "-w", "-a", "-p", str(PID), "-d", "0,1", "-F", "pfn"]])

    def test_default_platform_follows_sys_platform(self) -> None:
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(protocol, "_run_tool", runner()), \
                fake_stat():
            self.assertTrue(verify_peer_interactive_tty(self.peer))
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(protocol, "_run_tool", runner(ps=f"{UID} ??\n")), fake_stat():
            self.assertFalse(verify_peer_interactive_tty(self.peer))

    def test_console_and_tmux_style_names(self) -> None:
        self.assertTrue(self.check(runner(ps=f"{UID} console\n", lsof=f"p{PID}\nf0\nn/dev/console\nf1\nn/dev/console\n"),
                                   char_devices=("/dev/console",)))
        self.assertTrue(self.check(runner(ps=f"{UID} ttys012\n", lsof=f"p{PID}\nf0\nn/dev/ttys012\nf1\nn/dev/ttys012\n"),
                                   char_devices=("/dev/ttys012",)))

    def test_no_controlling_terminal_is_refused(self) -> None:
        for tty in ("??", "?", "-", ""):
            with self.subTest(tty=tty):
                self.assertFalse(self.check(runner(ps=f"  {UID} {tty}\n")))

    def test_wrong_uid_is_refused(self) -> None:
        self.assertFalse(self.check(runner(ps="  0 ttys003\n")), "root's process on that pid")
        self.assertFalse(self.check(runner(ps="  502 ttys003\n")), "another user's process on that pid")

    def test_malformed_ps_output_is_refused(self) -> None:
        for out in (None, "", "\n", f"{UID}\n", "ttys003\n", f"{UID} ttys003 extra\n",
                    f"{UID} ttys003\n{UID} ttys004\n", f"x{UID} ttys003\n", f"{UID} ../../etc/passwd\n",
                    f"{UID} pts/3\n", f"{UID} tty.usbserial-1\n", f"{UID} TTYS003X!\n", f"-{UID} ttys003\n"):
            with self.subTest(out=out):
                self.assertFalse(self.check(runner(ps=out)))

    def test_terminal_name_must_be_a_character_device(self) -> None:
        self.assertFalse(self.check(runner(), char_devices=()), "/dev/ttys003 missing")
        self.assertFalse(self.check(runner(), char_devices=(), regular=(TTY,)), "/dev/ttys003 is a plain file")

    def test_stdin_or_stdout_not_a_terminal_is_refused(self) -> None:
        """Inherited controlling terminal, but piped stdio: the agent-subprocess case Linux refuses too."""
        for lsof in (f"p{PID}\nf0\nnpipe\nf1\nn{TTY}\n",
                     f"p{PID}\nf0\nn{TTY}\nf1\nn->0x1234567890abcdef\n",
                     f"p{PID}\nf0\nn/dev/null\nf1\nn/dev/null\n",
                     f"p{PID}\nf0\nn/private/var/tmp/agent-log.txt\nf1\nn{TTY}\n"):
            with self.subTest(lsof=lsof):
                self.assertFalse(self.check(runner(lsof=lsof)))

    def test_malformed_or_missing_lsof_output_fails_closed(self) -> None:
        for lsof in (None, "", f"p{PID}\n", f"p{PID}\nf0\nn{TTY}\n", f"f0\nn{TTY}\nf1\nn{TTY}\n",
                     f"p{PID + 1}\nf0\nn{TTY}\nf1\nn{TTY}\n",
                     f"p{PID}\nf0\nn{TTY}\nf1\nn{TTY}\np999\nf0\nn{TTY}\n",
                     f"p{PID}\nf0\nn{TTY}\nf0\nn{TTY}\nf1\nn{TTY}\n"):
            with self.subTest(lsof=lsof):
                self.assertFalse(self.check(runner(lsof=lsof)))

    def test_bad_pid_never_runs_anything(self) -> None:
        for pid in (0, -1):
            run = runner()
            with fake_stat():
                self.assertFalse(verify_peer_interactive_tty(PeerCredentials(pid, UID, GID), platform="darwin", run=run))
            self.assertEqual(run.log, [])
        self.assertFalse(verify_peer_interactive_tty(None, platform="darwin", run=runner()))


class SystemToolsOnly(unittest.TestCase):
    def test_a_tool_on_the_callers_path_is_never_run(self) -> None:
        """An agent can put a lying `ps` or `lsof` first on PATH; the check only runs the system's copies."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "nyx-shadow-tool")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\necho 501 ttys003\n")
            os.chmod(fake, 0o755)
            with mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ.get("PATH", "")}):
                self.assertIsNone(protocol._run_tool(["nyx-shadow-tool"]))
        self.assertEqual(protocol.SYSTEM_TOOL_PATH.split(os.pathsep), ["/bin", "/usr/bin", "/usr/sbin", "/sbin"])

    def test_system_tools_run_with_a_clean_environment(self) -> None:
        with mock.patch.object(protocol.subprocess, "run") as run, \
                mock.patch.object(protocol.shutil, "which", return_value="/bin/ps"):
            run.return_value = subprocess.CompletedProcess(["/bin/ps"], 0, "501 ttys003\n", "")
            self.assertEqual(protocol._run_tool(["ps", "-o", "uid=,tty=", "-p", "1"]), "501 ttys003\n")
            kw = run.call_args.kwargs
            self.assertEqual(kw["env"], {"PATH": protocol.SYSTEM_TOOL_PATH, "LC_ALL": "C"})
            self.assertEqual(run.call_args.args[0], ["/bin/ps", "-o", "uid=,tty=", "-p", "1"])
            run.return_value = subprocess.CompletedProcess(["/bin/ps"], 1, "", "no such process")
            self.assertIsNone(protocol._run_tool(["ps", "-p", "1"]), "a failing tool is no answer")
            run.side_effect = subprocess.TimeoutExpired(["/bin/ps"], 5)
            self.assertIsNone(protocol._run_tool(["ps", "-p", "1"]), "a hung tool is no answer")


# ── the daemon's Owner checks, end to end on the macOS path ──────────────
class DarwinOwnerChallenge(unittest.TestCase):
    def daemon(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(allowed_owner_uids={UID}, _challenge_lock=threading.Lock(), _owner_challenges={})

    def run_as_mac(self, run):
        return mock.patch.multiple(protocol, _run_tool=run, _platform=lambda p: "darwin")

    def test_owner_challenge_round_trip_on_macos(self) -> None:
        d = self.daemon()
        peer = get_peer_credentials(FakeConn(), platform="darwin")
        with self.run_as_mac(runner()), fake_stat():
            ch = ControlPlaneDaemon._issue_owner_challenge(d, "unlock", {"client_kind": "cli_owner_tty"}, peer)
            meta = {"client_kind": "cli_owner_tty", "claim_owner_tty": True,
                    "owner_challenge_id": ch["challenge_id"], "owner_challenge_code": ch["code"].lower()}
            self.assertTrue(ControlPlaneDaemon._compute_verified_owner_tty(d, meta, peer))
            self.assertFalse(ControlPlaneDaemon._compute_verified_owner_tty(d, meta, peer), "single use")

    def test_a_terminal_an_agent_opened_gets_no_challenge(self) -> None:
        d = self.daemon()
        peer = get_peer_credentials(FakeConn(), platform="darwin")
        for parent, why in (("1 Mon Dec 21 18:10:02 2026 /usr/local/bin/claude\n", "claude"),
                            (None, "an unknown program"), ("not a ps line\n", "an unknown program")):
            with self.subTest(parent=parent), self.run_as_mac(runner(parent=parent)), fake_stat():
                with self.assertRaisesRegex(PermissionDeniedError, why):
                    ControlPlaneDaemon._issue_owner_challenge(d, "unlock", {"client_kind": "cli_owner_tty"}, peer)

    def test_wrong_uid_gets_no_challenge(self) -> None:
        d = self.daemon()
        peer = get_peer_credentials(FakeConn(cred=xucred(uid=502)), platform="darwin")
        with self.run_as_mac(runner(ps="  502 ttys003\n")), fake_stat():
            with self.assertRaises(PermissionDeniedError):
                ControlPlaneDaemon._issue_owner_challenge(d, "unlock", {"client_kind": "cli_owner_tty"}, peer)

    def test_no_terminal_gets_no_challenge_and_no_owner_flag(self) -> None:
        d = self.daemon()
        peer = get_peer_credentials(FakeConn(), platform="darwin")
        with self.run_as_mac(runner(ps=f"{UID} ??\n")), fake_stat():
            with self.assertRaises(PermissionDeniedError) as ctx:
                ControlPlaneDaemon._issue_owner_challenge(d, "unlock", {"client_kind": "cli_owner_tty"}, peer)
            self.assertIn("ps + lsof on macOS", str(ctx.exception))
        # A challenge issued while on a terminal does not survive stdio switching to pipes.
        with self.run_as_mac(runner()), fake_stat():
            ch = ControlPlaneDaemon._issue_owner_challenge(d, "unlock", {"client_kind": "cli_owner_tty"}, peer)
        meta = {"client_kind": "cli_owner_tty", "claim_owner_tty": True,
                "owner_challenge_id": ch["challenge_id"], "owner_challenge_code": ch["code"]}
        with self.run_as_mac(runner(lsof=f"p{PID}\nf0\nnpipe\nf1\nnpipe\n")), fake_stat():
            self.assertFalse(ControlPlaneDaemon._compute_verified_owner_tty(d, meta, peer))

    def test_mcp_and_plain_cli_clients_are_never_owner(self) -> None:
        d = self.daemon()
        peer = get_peer_credentials(FakeConn(), platform="darwin")
        with self.run_as_mac(runner()), fake_stat():
            for kind in ("mcp", "cli", ""):
                self.assertFalse(ControlPlaneDaemon._compute_verified_owner_tty(
                    d, {"client_kind": kind, "claim_owner_tty": True}, peer))
                with self.assertRaises(PermissionDeniedError):
                    ControlPlaneDaemon._issue_owner_challenge(d, "unlock", {"client_kind": kind}, peer)


# ── the write gate's process tree: ps instead of /proc/<pid>/stat ────────
class DarwinProcTree(unittest.TestCase):
    TABLE = {
        4242: "  4200 Mon Dec 21 18:17:33 2026 /usr/local/bin/nyx-board-gate\n",
        4200: "  4100 Mon Dec 21 18:17:30 2026 /opt/homebrew/bin/python3.12\n",
        4100: "  4000 Mon Dec 21 18:10:02 2026 -zsh\n",
        4000: "   400 Mon Dec 21 18:00:00 2026 /usr/local/bin/claude\n",
        400: "     1 Mon Dec 21 17:59:59 2026 /Applications/Visual Studio Code.app/Contents/MacOS/Electron\n",
    }

    def tree(self, table=None) -> tuple[ProcTree, list]:
        log: list = []
        table = self.TABLE if table is None else table

        def run(argv):
            log.append(argv)
            self.assertEqual(argv[:3], ["ps", "-o", "ppid=,lstart=,comm="])
            return table.get(int(argv[-1]))
        return ProcTree(platform="darwin", run=run), log

    def test_stat_parses_ps(self) -> None:
        t, log = self.tree()
        self.assertEqual(t.stat(4100), (4000, "Mon Dec 21 18:10:02 2026", "zsh"))
        self.assertEqual(t.stat(400), (1, "Mon Dec 21 17:59:59 2026", "Electron"))
        self.assertEqual(log[0], ["ps", "-o", "ppid=,lstart=,comm=", "-p", "4100"])

    def test_ancestry_walk_and_harness(self) -> None:
        t, _ = self.tree()
        chain = t.ancestry(4242)
        self.assertEqual([c[0] for c in chain], [4242, 4200, 4100, 4000, 400])
        self.assertEqual(pick_harness(chain)[2], "claude")
        self.assertTrue(t.alive(4000, "Mon Dec 21 18:10:02 2026") is False)   # start time of 4100, not 4000
        self.assertTrue(t.alive(4000, "Mon Dec 21 18:00:00 2026"))
        self.assertFalse(t.alive(9999, None))

    def test_ancestry_is_cycle_safe_and_stops_on_garbage(self) -> None:
        loop = {10: "  11 Mon Dec 21 18:00:00 2026 a\n", 11: "  10 Mon Dec 21 18:00:00 2026 b\n"}
        t, log = self.tree(loop)
        self.assertEqual([c[0] for c in t.ancestry(10)], [10, 11])
        self.assertLessEqual(len(log), 3)
        for bad in ("", "\n", "garbage\n", "  12 yesterday sometime\n", "12 Mon Dec 21 1817 2026 x\n",
                    "  12 Mon Dec 21 18:00:00 2026 a\n  13 Mon Dec 21 18:00:00 2026 b\n", None):
            with self.subTest(bad=bad):
                t, _ = self.tree({20: bad})
                self.assertIsNone(t.stat(20))
                self.assertEqual(t.ancestry(20), [])
        t, log = self.tree()
        self.assertIsNone(t.stat(0))
        self.assertIsNone(t.stat(-3))
        self.assertEqual(log, [])

    def test_a_fake_without_init_still_works(self) -> None:
        class Fake(ProcTree):
            def __init__(self) -> None:          # no super().__init__(), as older fakes do
                pass
        if sys.platform.startswith("linux"):
            self.assertEqual(Fake().stat(os.getpid())[0], os.getppid())

    def test_linux_still_reads_proc(self) -> None:
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc")
        t = ProcTree(platform="linux", run=lambda argv: self.fail("ps must not run on Linux"))
        me = t.stat(os.getpid())
        self.assertIsNotNone(me)
        self.assertEqual(me[0], os.getppid())


if __name__ == "__main__":
    unittest.main()
