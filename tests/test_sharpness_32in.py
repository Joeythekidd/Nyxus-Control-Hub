#!/usr/bin/env python3
"""Display profiles, crisp contrast and one-column cells.

    python3 tests/test_sharpness_32in.py [-v]

Covers docs/DISPLAY-SHARPNESS.md: which profile a monitor gets, the font size
and Ghostty settings that follow, the launcher end to end (bin/nyxus-board-32
against a stand-in hyprctl, so no window ever opens), the WCAG contrast of the
crisp palette and of a whole rendered board, and borders that stay in line
whatever text lands beside them.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

from nyxus_board32 import launcher, panels, textutil, theme as T  # noqa: E402
from nyxus_board32.canvas import Canvas  # noqa: E402
from vt import Screen  # noqa: E402

BIN = os.path.join(ROOT, "bin", "nyxus-board-32")


def monitor(name="HDMI-A-1", width=1920, height=1080, scale=1, **more) -> dict:
    return dict(dict(id=1, name=name, width=width, height=height, scale=scale, x=1920, y=0, transform=0,
                     reserved=[0, 0, 0, 0], activeWorkspace={"id": 10, "name": "10"}, focused=True), **more)


TV = monitor()
LAPTOP = monitor("eDP-1", 1920, 1200, id=0, x=0)
UHD = monitor("DP-2", 3840, 2160)

# Keeps the one window it was asked to open, so the launcher sees it appear.
FAKE_HYPRCTL = """#!/usr/bin/env python3
import json, os, sys
d = os.path.dirname(os.path.abspath(__file__))
a = sys.argv[1:]
with open(d + "/calls.log", "a") as f:
    f.write(json.dumps(a) + "\\n")
if a[:2] == ["-j", "monitors"]:
    print(open(d + "/monitors.json").read())
elif a[:2] == ["-j", "clients"]:
    print(open(d + "/clients.json").read())
elif a[:2] == ["-j", "activewindow"]:
    print("{}")
elif a[:2] == ["dispatch", "exec"]:
    cls = [w for w in a[2].split() if w.startswith("--class=")][0][8:]
    with open(d + "/clients.json", "w") as f:
        json.dump([{"class": cls, "address": "0x1", "floating": True, "size": [0, 0], "at": [0, 0], "monitor": 1,
                    "workspace": {"id": 9, "name": "9"}}], f)
elif a[:2] == ["dispatch", "closewindow"]:
    open(d + "/clients.json", "w").write("[]")
"""
# `+validate-config` in Ghostty's own words; REFUSE names keys it "does not know".
FAKE_GHOSTTY = """#!/usr/bin/env python3
import os, sys
if sys.argv[1] != "+validate-config":
    sys.exit("a test must never open a window")
path = sys.argv[2].split("=", 1)[1]
bad = 0
for n, line in enumerate(open(path), 1):
    if line.split(" = ")[0] in os.environ.get("REFUSE", "").split(","):
        print(f"{path}:{n}:{line.split(' = ')[0]}: unknown field")
        bad = 1
sys.exit(bad)
"""


class ProfileChoice(unittest.TestCase):
    def test_auto_goes_by_the_monitor(self) -> None:
        for mon, want in (
            (TV, "tv32"), (monitor("DP-1"), "tv32"), (monitor("DP-3", 2560, 1440), "tv32"),
            (monitor("HDMI-A-2", 1080, 1920), "tv32"),
            (LAPTOP, "laptop"), (monitor("eDP-1", 3840, 2400), "laptop"), (monitor("LVDS-1", 1366, 768), "laptop"),
            (UHD, "4k"), (monitor("HDMI-A-1", 4096, 2160, 2), "4k"), (monitor("DP-1", 2160, 3840), "4k"),
            (monitor("DP-1", 5120, 1440), "tv32"),
        ):
            with self.subTest(mon["name"], size=(mon["width"], mon["height"])):
                self.assertEqual(T.pick_profile(mon), want)

    def test_font_is_a_whole_point_and_on_the_pixel_grid(self) -> None:
        for profile, w, h, lines, scale, want in (
            ("tv32", 1804, 1015, 1080, 1, 15), ("4k", 3609, 2030, 2160, 1, 30),
            ("4k", 1804, 1015, 1080, 2, 15), ("4k", 2406, 1353, 1440, 1.5, 20),
        ):
            with self.subTest(profile, scale=scale):
                size = T.profile_font(profile, w, h, lines, scale)
                self.assertIsInstance(size, int)
                self.assertEqual(size, want)
                px = T.font_px(size, scale)
                self.assertAlmostEqual(px, round(px), msg="em is not whole pixels")
                self.assertAlmostEqual(px * 0.6, round(px * 0.6), msg="advance is not whole pixels")

    def test_every_size_is_whole_and_leaves_the_board_room(self) -> None:
        for profile in T.PROFILES:
            for lines, width in ((720, 1280), (768, 1366), (1080, 1920), (1200, 1920), (1440, 2560), (2160, 3840)):
                for scale in (1, 1.25, 1.5, 2):
                    for cover in (0.82, 0.94, 1.0):
                        w, h, lh = int(width / scale * cover), int(lines / scale * cover), lines / scale
                        size = T.profile_font(profile, w, h, lh, scale)
                        self.assertIsInstance(size, int)
                        self.assertGreaterEqual(size, T.MIN_FONT)
                        cols, rows = T.grid(size, w, h, scale, profile != "laptop")
                        if size > T.MIN_FONT:
                            self.assertGreaterEqual((cols, rows), (T.FIT_COLS, T.FIT_ROWS))
                            self.assertGreaterEqual(rows, T.FIT_ROWS)

    def test_small_window_steps_the_font_down(self) -> None:
        self.assertEqual(T.profile_font("tv32", 1568, 882, 1080), 14)

    def test_laptop_keeps_the_size_it_had(self) -> None:
        self.assertEqual(T.profile_font("laptop", 1843, 1152, 1200), 14)


class GhosttyOptions(unittest.TestCase):
    def test_what_each_profile_sets(self) -> None:
        tv, lap, uhd = (T.ghostty_options(p, 15) for p in ("tv32", "laptop", "4k"))
        for o in (tv, lap, uhd):
            self.assertEqual((o["background-opacity"], o["background-blur"]), ("1", "false"))
            self.assertRegex(o["font-size"], r"^\d+$")
            self.assertNotIn("font-thicken", o, "macOS only: it changes nothing here")
        self.assertEqual((tv["adjust-cell-height"], tv["adjust-box-thickness"]), ("-2", "1"))
        self.assertNotIn("adjust-box-thickness", uhd, "a 4K panel's lines are two pixels already")
        self.assertNotIn("alpha-blending", lap)
        for o in (tv, uhd):     # whole pixels, never percentages
            self.assertRegex(o["adjust-cell-height"], r"^-?\d+$")

    @unittest.skipUnless(shutil.which("ghostty"), "ghostty is not installed")
    def test_the_installed_ghostty_accepts_every_option(self) -> None:
        listed = subprocess.run(["ghostty", "+show-config", "--default"], capture_output=True, text=True, timeout=30)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        known = {ln.split(" = ")[0] for ln in listed.stdout.splitlines() if " = " in ln}
        with tempfile.TemporaryDirectory() as d:
            for profile in T.PROFILES:
                opts = T.ghostty_options(profile, 15)
                self.assertLessEqual(set(opts), known)
                path = os.path.join(d, profile + ".conf")
                with open(path, "w") as f:
                    f.writelines(f"{k} = {v}\n" for k, v in opts.items())
                p = subprocess.run(["ghostty", "+validate-config", f"--config-file={path}"],
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


class LookOfAWindow(unittest.TestCase):
    """launcher.py's own part: which look a board gets, before any window is opened."""

    def setUp(self) -> None:
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(T.set_contrast, "crisp" if T.CRISP else "standard")
        for k in (T.CONTRAST_ENV, T.DPI_PROFILE_ENV):
            os.environ.pop(k, None)

    def look(self, mon: dict, profile: str = "auto", font: float | None = None, cover: float = 0.94) -> tuple:
        out = StringIO()
        with redirect_stdout(out):
            look = launcher.look_for(mon, launcher.geometry(mon, cover), profile, font)
        return look, out.getvalue()

    def test_the_monitor_decides_unless_told_otherwise(self) -> None:
        for mon, profile, font, want in (
            (TV, "auto", None, ("tv32", 15, 1.0, "crisp")), (LAPTOP, "auto", None, ("laptop", 14, 1.0, "standard")),
            (UHD, "auto", None, ("4k", 30, 1.0, "standard")), (UHD, "tv32", None, ("tv32", 30, 1.0, "crisp")),
            (TV, "laptop", 11.5, ("laptop", 11.5, 1.0, "standard")),
        ):
            with self.subTest(mon["name"], profile=profile, font=font):
                look, said = self.look(mon, profile, font)
                self.assertEqual((look.profile, look.font, look.scale, look.contrast), want)
                self.assertEqual(said, "")
        os.environ[T.CONTRAST_ENV] = " Crisp "
        self.assertEqual(self.look(LAPTOP)[0].contrast, "crisp")
        self.assertIn("eDP-1 runs at scale 1.25", self.look(dict(LAPTOP, scale=1.25))[1])

    def test_a_setting_reaches_ghostty_as_one_word(self) -> None:
        with mock.patch.object(launcher, "ghostty_config", side_effect=lambda options, path: options), \
                mock.patch.object(T, "ghostty_options", return_value={"font-family": "Two Words; ls"}):
            cmd = launcher.ghostty_cmd(launcher.APP_ID, launcher.Look("laptop", 14, 1.0, "standard"), ["--project", "demo"])
        words = shlex.split(cmd)
        self.assertIn("--font-family=Two Words; ls", words)
        self.assertIn("--background=#030203", words)
        self.assertEqual(words[words.index("-e"):], ["-e", "env", f"{T.CONTRAST_ENV}=standard", BIN, "--here", "--project", "demo"])

    def test_in_this_terminal_a_profile_sets_the_contrast_and_only_when_asked_for(self) -> None:
        def here(profile: str, mons, asked: bool = True) -> tuple:
            for k in (T.CONTRAST_ENV, T.DPI_PROFILE_ENV):
                os.environ.pop(k, None)
            T.set_contrast("standard")
            if asked:
                os.environ[T.DPI_PROFILE_ENV] = profile
            with mock.patch.object(launcher, "hypr_json", side_effect=mons if isinstance(mons, Exception) else lambda what: mons):
                launcher.contrast_here(profile)
            return os.environ.get(T.CONTRAST_ENV), T.CRISP
        away = dict(LAPTOP, focused=False)
        self.assertEqual(here("tv32", OSError("not needed")), ("crisp", True))
        self.assertEqual(here("4k", OSError("not needed")), ("standard", False))
        self.assertEqual(here("auto", [away, TV]), ("crisp", True), "auto goes by the focused monitor")
        self.assertEqual(here("auto", [LAPTOP, dict(TV, focused=False)]), ("standard", False))
        for nobody in (FileNotFoundError("hyprctl"), RuntimeError("no socket"), subprocess.TimeoutExpired("hyprctl", 5), [], [away]):
            self.assertEqual(here("auto", nobody), ("standard", False), repr(nobody))
        self.assertEqual(here("auto", [TV], asked=False), (None, False), "nobody asked: the board keeps its own colours")
        os.environ.update({T.CONTRAST_ENV: "standard", T.DPI_PROFILE_ENV: "tv32"})
        launcher.contrast_here("tv32")
        self.assertEqual((os.environ[T.CONTRAST_ENV], T.CRISP), ("standard", False), "the user's own contrast wins")


class Launcher(unittest.TestCase):
    """The real script against stand-in tools, up to the command Hyprland would run."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="nyxus-sharp-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(os.path.join(self.tmp, "run"), mode=0o700)
        os.makedirs(self.bin)
        for name, src in (("hyprctl", FAKE_HYPRCTL), ("ghostty", FAKE_GHOSTTY)):
            with open(os.path.join(self.bin, name), "w") as f:
                f.write(src)
            os.chmod(os.path.join(self.bin, name), 0o755)
        self.write("clients.json", "[]")
        self.write("calls.log", "")

    def write(self, name: str, text: str) -> None:
        with open(os.path.join(self.bin, name), "w") as f:
            f.write(text)

    def env(self, **more: str) -> dict:
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("NYXUS_BOARD", "HYPRLAND"))}
        clean.update({"PATH": self.bin + ":" + os.environ["PATH"], "XDG_RUNTIME_DIR": os.path.join(self.tmp, "run"),
                      "XDG_CONFIG_HOME": os.path.join(self.tmp, "config")}, **more)
        return clean

    def run_bin(self, *args: str, mons=(TV,), **env: str) -> subprocess.CompletedProcess:
        self.write("monitors.json", json.dumps(list(mons)))
        return subprocess.run([BIN, *args], env=self.env(**env), capture_output=True, text=True, timeout=60)

    def calls(self) -> list:
        with open(os.path.join(self.bin, "calls.log")) as f:
            return [json.loads(ln) for ln in f]

    def launched(self, *args: str, **kw) -> tuple[dict, str, dict, subprocess.CompletedProcess]:
        """(Ghostty flags, the program after -e, the config file, the finished process)"""
        p = self.run_bin(*args, **kw)
        self.assertEqual(p.returncode, 0, p.stderr)
        cmd = [c[2] for c in self.calls() if c[:2] == ["dispatch", "exec"]][-1]
        head, _, program = cmd.partition(" -e ")
        flags = dict(w[2:].split("=", 1) for w in head.split() if w.startswith("--"))
        conf = {}
        if "config-file" in flags:
            with open(flags["config-file"]) as f:
                conf = dict(ln.rstrip("\n").split(" = ", 1) for ln in f)
        return flags, program, conf, p

    def test_hdmi_1080p_is_tv32(self) -> None:
        flags, program, conf, p = self.launched()
        self.assertEqual((flags["font-size"], flags["font-style"], flags["alpha-blending"]), ("15", "Medium", "linear"))
        self.assertTrue(program.startswith(f"env {T.CONTRAST_ENV}=crisp {BIN} --here"), program)
        self.assertIn("font 15, display profile tv32", p.stdout)
        # The file is what beats an included user config, so it must say everything the flags say.
        for k, v in flags.items():
            if k not in ("class", "title", "config-file"):
                self.assertEqual(conf[k], v, k)
        self.assertEqual((conf["background"], conf["background-opacity"]), ("#030203", "1"))

    def test_edp_is_laptop_and_uhd_is_4k(self) -> None:
        flags, program, _, p = self.launched("--desk", mons=(LAPTOP, TV))
        self.assertEqual(flags["font-size"], "14")
        self.assertNotIn("adjust-cell-height", flags)
        self.assertIn(f"{T.CONTRAST_ENV}=standard", program)
        self.assertIn("--role desk", program)
        self.assertIn("display profile laptop", p.stdout)
        flags, program, _, _ = self.launched("--monitor", "DP-2", mons=(LAPTOP, UHD))
        self.assertEqual((flags["font-size"], flags["adjust-cell-height"]), ("30", "-4"))
        self.assertIn(f"{T.CONTRAST_ENV}=standard", program)

    def test_asking_beats_auto(self) -> None:
        for args, env, profile in (
            (["--dpi-profile", "laptop"], {}, "laptop"), (["--dpi-profile=4k"], {}, "4k"),
            (["--dpi-profile", "auto"], {}, "tv32"), ([], {T.DPI_PROFILE_ENV: "laptop"}, "laptop"),
            (["--dpi-profile", "tv32"], {T.DPI_PROFILE_ENV: "laptop"}, "tv32"),
            (["--sharp", "--dpi-profile", "4k"], {}, "4k"),
        ):
            with self.subTest(args=args, env=env):
                self.assertIn(f"display profile {profile}", self.launched(*args, **env)[3].stdout)
        self.assertIn("display profile tv32", self.launched("--desk", "--sharp", mons=(LAPTOP,))[3].stdout)

    def test_own_font_and_contrast_win(self) -> None:
        flags, program, conf, p = self.launched("--font", "13", **{T.CONTRAST_ENV: "standard"})
        self.assertEqual((flags["font-size"], conf["font-size"]), ("13", "13"))
        self.assertIn(f"{T.CONTRAST_ENV}=standard", program)
        self.assertIn("font 13,", p.stdout)
        self.assertEqual(self.launched(NYXUS_BOARD32_FONT="12")[0]["font-size"], "12")

    def test_an_option_ghostty_refuses_is_never_passed(self) -> None:
        flags, _, conf, p = self.launched(REFUSE="alpha-blending,background-blur")
        for where in (flags, conf):
            self.assertNotIn("alpha-blending", where)
            self.assertNotIn("background-blur", where)
        self.assertEqual(flags["font-style"], "Medium")
        self.assertIn("alpha-blending, background-blur", p.stderr)
        flags, _, conf, _ = self.launched(REFUSE="cursor-style")
        self.assertFalse({"cursor-style"} & (set(flags) | set(conf)), "nor one of the launcher's own")
        self.assertEqual((flags["font-style"], conf["background-image"]), ("Medium", ""))

    def test_no_validation_means_no_extra_flags(self) -> None:
        self.write("ghostty", "#!/bin/sh\necho 'unknown action' >&2\nexit 1\n")
        flags, program, _, p = self.launched()
        self.assertNotIn("config-file", flags)
        self.assertNotIn("font-style", flags)
        self.assertEqual(flags["font-size"], "15")
        self.assertIn("unknown action", p.stderr)
        self.assertIn("--here", program)

    def test_fractional_scale_is_pointed_out(self) -> None:
        self.assertIn("fractional scale", self.launched(mons=(monitor(scale=1.25),))[3].stdout)
        self.assertNotIn("fractional scale", self.launched()[3].stdout)

    def test_existing_options_still_work(self) -> None:
        program = self.launched("--scene", "wave", "--fps=12", "--view", "ambient", "--project", "demo")[1]
        self.assertTrue(program.endswith("--here --scene wave --fps=12 --view ambient --project demo"), program)
        self.assertEqual(self.run_bin("--monitor", "DP-9", "--if-present", mons=()).returncode, 0)
        missing = self.run_bin("--monitor", "DP-9")
        self.assertEqual((missing.returncode, "not connected" in missing.stderr), (3, True))
        self.assertEqual(self.run_bin("--status").returncode, 0)
        self.assertIn("closed 1 board window", self.run_bin("--stop").stdout)
        self.assertEqual(self.launched("--show")[3].returncode, 0)
        for args in (["--bogus"], ["--dpi-profile", "8k"], ["--dpi-profile"]):
            self.assertEqual(self.run_bin(*args).returncode, 2, args)
        text = self.run_bin("--help").stdout
        for word in ("--here", "--desk", "--if-present", "--dpi-profile", "--sharp"):
            self.assertIn(word, text)

    def test_the_script_only_starts_the_launcher(self) -> None:
        """PRP-0135: display profiles are part of launcher.py, not patched into it by the shell script."""
        with open(BIN) as f:
            code = [ln for ln in f.read().splitlines() if ln.strip() and not ln.startswith("#")]
        self.assertEqual(code[-1], 'exec python3 -P -m nyxus_board32.launcher "$@"')
        self.assertLessEqual(len(code), 5, code)

    def test_autostart_says_that_it_picks_by_monitor(self) -> None:
        p = self.run_bin("--autostart", "status", "--sharp")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"{T.DPI_PROFILE_ENV}=tv32", p.stderr)
        self.assertEqual(self.run_bin("--autostart", "status").stderr, "")

    def test_the_watcher_is_recognised_and_hands_its_profile_to_the_boards(self) -> None:
        hypr = os.path.join(self.tmp, "run", "hypr", "test")
        os.makedirs(hypr)
        self.write("monitors.json", json.dumps([LAPTOP, TV]))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as events:
            events.bind(os.path.join(hypr, ".socket2.sock"))
            events.listen(1)
            watcher = subprocess.Popen([BIN, "--watch", "--dpi-profile", "4k"], env=self.env(NYXUS_BOARD32_NOTIFIER="off"),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                end = time.monotonic() + 60
                log = ""
                while log.count(" -> rc ") < 2 and watcher.poll() is None and time.monotonic() < end:
                    time.sleep(0.1)
                    try:
                        with open(os.path.join(self.tmp, "run", "nyxus-board-32", "watch.log")) as f:
                            log = f.read()
                    except OSError:
                        pass
                self.assertEqual(log.count("display profile 4k"), 2, f"the parked and the pinned board: {log}")
                # launcher.watcher_pid() looks for this program's name in /proc/<pid>/cmdline.
                self.assertIn(f"watcher running (pid {watcher.pid})", self.run_bin("--status", mons=(LAPTOP, TV)).stdout)
            finally:
                watcher.terminate()
                out = watcher.communicate(timeout=20)
        self.assertEqual((watcher.returncode, *out), (0, "", ""))


class CrispPalette(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(T.set_contrast, "crisp" if T.CRISP else "standard")

    def test_ratio_matches_wcag(self) -> None:
        self.assertAlmostEqual(T.contrast(0xFFFFFF, 0x000000), 21.0)
        self.assertAlmostEqual(T.contrast(0x777777, 0xFFFFFF), 4.48, places=2)

    def test_standard_is_untouched(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != T.CONTRAST_ENV}
        code = "from nyxus_board32 import theme as T; print(T.CRISP, *(hex(c) for c in (T.PLUM, T.INK, T.MUTED, T.FAINT)))"
        for extra, want in (({}, "False 0x630e3c 0xefe6ec 0xa08c9a 0x5e4756"),
                            ({T.CONTRAST_ENV: "crisp"}, "True 0xa63a74 0xf8f3f6 0xc9b8c3 0x9f8897")):
            out = subprocess.run([sys.executable, "-P", "-c", code], capture_output=True, text=True, check=True,
                                 env=dict(env, PYTHONPATH=ROOT, **extra)).stdout.strip()
            self.assertEqual(out, want)

    def test_text_clears_aa_on_every_surface(self) -> None:
        T.set_contrast("crisp")
        surfaces = ("OBSIDIAN", "GLASS", "GLASS_HI", "GLASS_LO", "SHEET_BG", "ACTIVE_BG", "SEL_BG", "TRACK")
        for ink in ("WHITE", "INK", "MUTED", "FAINT", "BRIGHT", "ROSE", "RED", "EMERALD", "AMBER", "GREEN", "MAGENTA"):
            for bg in surfaces:
                self.assertGreaterEqual(T.contrast(getattr(T, ink), getattr(T, bg)), T.AA_TEXT, f"{ink} on {bg}")
        self.assertGreaterEqual(T.contrast(T.WHITE, T.PLUM), T.AA_TEXT, "white label on a plum chip")

    def test_lines_clear_three_to_one(self) -> None:
        T.set_contrast("crisp")
        for edge in ("PLUM", "EDGE_HI", "EDGE_LO"):
            for bg in ("OBSIDIAN", "GLASS", "GLASS_HI", "GLASS_LO"):
                self.assertGreaterEqual(T.contrast(getattr(T, edge), getattr(T, bg)), T.AA_GRAPHIC, f"{edge} on {bg}")

    def test_the_order_of_the_tones_and_the_anchors_stay(self) -> None:
        T.set_contrast("crisp")
        lum = [T.luminance(c) for c in (T.FAINT, T.MUTED, T.INK, T.WHITE)]
        self.assertEqual(lum, sorted(lum))
        self.assertEqual((T.OBSIDIAN, T.GLASS, T.WHITE), (0x030203, 0x150613, 0xFFFFFF))

    def test_legible_moves_a_colour_only_as_far_as_needed(self) -> None:
        self.assertEqual(T.legible(T.WHITE, T.GLASS), T.WHITE)
        for fg, bg in ((0x5E1040, T.GLASS), (0x8A1856, T.SEL_BG), (0x000000, 0x222222), (0x999999, 0xAAAAAA),
                       (0xFFFFFF, 0xEEEEEE)):
            out = T.legible(fg, bg)
            self.assertGreaterEqual(T.contrast(out, bg), T.AA_TEXT, hex(fg))
        self.assertLess(T.contrast(T.legible(0x5E1040, T.GLASS), T.GLASS), 5.5)

    def test_text_is_lifted_in_crisp_only_and_art_never(self) -> None:
        for mode, lifted in (("standard", False), ("crisp", True)):
            T.set_contrast(mode)
            c = Canvas(10, 2, T.GLASS)
            c.view().text(0, 0, "dim", 0x5E1040)
            c.view().put(0, 1, "#", 0x5E1040)
            self.assertEqual(c.cells[0][1] != 0x5E1040, lifted)
            self.assertEqual(c.cells[10][1], 0x5E1040)

    def test_panel_edges_are_one_colour_per_row(self) -> None:
        T.set_contrast("crisp")
        c = Canvas(40, 12, T.OBSIDIAN)
        panels.panel(c.view(), 0, 0, 40, 12, "HEAD")
        for y in range(12):
            left, right = c.cells[y * 40], c.cells[y * 40 + 39]
            self.assertEqual(left[1], right[1])
            self.assertGreaterEqual(T.contrast(left[1], left[2]), T.AA_GRAPHIC)
            self.assertEqual(left[1], T.mix(T.EDGE_HI, T.EDGE_LO, y / 11))


class OneColumnCells(unittest.TestCase):
    HOSTILE = "漢字 🚀 e\u0301 👨\u200d👩\u200d👧 ✅ 🇺🇸 \u1100\u1161 \x1b[2J \u200b ⸺ ok"

    def test_cell_width(self) -> None:
        for ch, w in (("a", 1), ("é", 1), ("─", 1), ("█", 1), ("●", 1), ("…", 1), ("\ue0b0", 1), ("漢", 2), ("🚀", 2),
                      ("✅", 2), ("⸺", 2), ("\u0301", 0), ("\u200d", 0), ("\u1161", 0), ("\x1b", 0), ("\x9b", 0)):
            self.assertEqual(textutil.cell_width(ch), w, repr(ch))
        for ch in ("a", "│", "▏"):
            self.assertEqual(textutil.glyph(ch), ch)
        self.assertEqual([textutil.glyph(c) for c in ("🚀", "\u0301", "", "ab")], ["·", " ", " ", "a"])

    def test_clean_gives_one_dot_per_emoji(self) -> None:
        for raw, want in (("ship 🚀 it", "ship · it"), ("👨\u200d👩\u200d👧!", "·!"), ("👍🏽 ok", "· ok"), ("🇺🇸🇫🇷", "··"),
                          ("cafe\u0301", "café"), ("1\ufe0f\u20e3 one", "1 one"), ("a\nb\t**c**", "a b c"), (None, "")):
            self.assertEqual(textutil.clean(raw), want, repr(raw))
        self.assertTrue(all(textutil.cell_width(c) == 1 for c in textutil.clean(self.HOSTILE)))

    def test_borders_stay_put_beside_any_text(self) -> None:
        w, h = 44, 5
        c = Canvas(w, h, T.OBSIDIAN)
        v = panels.panel(c.view(), 0, 0, w, h, "TITLE 🚀 漢")
        v.text(0, 0, self.HOSTILE, T.INK)       # straight to the canvas, past clean()
        v.text(0, 1, "plain", T.INK)
        out = c.render()
        printed = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)
        self.assertEqual(len(printed), w * h)
        self.assertEqual({textutil.cell_width(ch) for ch in printed}, {1})
        scr = Screen(w, h)
        scr.feed(out)
        rows = ["".join(cell[0] for cell in row) for row in scr.cells]
        self.assertEqual((rows[0][0], rows[0][-1], rows[-1]), ("╭", "╮", "╰" + "─" * (w - 2) + "╯"))
        for row in rows[1:-1]:
            self.assertEqual((row[0], row[-1]), ("│", "│"))
        self.assertEqual((scr.overflow, scr.unknown, scr.clears), (0, [], 0))

    def test_every_symbol_the_board_draws_is_one_column(self) -> None:
        wide = set()
        for base, _, names in os.walk(os.path.join(ROOT, "nyxus_board32")):
            for name in names:
                if name.endswith(".py"):
                    with open(os.path.join(base, name), encoding="utf-8") as f:
                        wide |= {(name, ch) for ch in f.read() if ord(ch) > 0xA0 and textutil.cell_width(ch) != 1}
        self.assertEqual(wide, set())


class WholeBoard(unittest.TestCase):
    """The board itself, in a pseudo-terminal the size tv32 gives it."""

    COLS, ROWS = 147, 38

    def frame(self, *args: str, **env: str) -> Screen:
        from cockpit_env import World
        world = World()
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", self.ROWS, self.COLS, 0, 0))
            base = {k: v for k, v in world.env.items() if k != T.CONTRAST_ENV}
            proc = subprocess.Popen([BIN, "--here", *args, "--project", "alpha", "--frames", "72"], stdin=slave,
                                    stdout=slave, stderr=subprocess.PIPE, env=dict(base, TERM="xterm-256color", **env))
            os.close(slave)
            slave = -1
            data, end = b"", time.monotonic() + 40
            while time.monotonic() < end:
                if select.select([master], [], [], 0.2)[0]:
                    try:
                        data += os.read(master, 1 << 16)
                    except OSError:
                        break
                elif proc.poll() is not None:
                    break
            err = proc.communicate(timeout=10)[1].decode()
            self.assertEqual((proc.returncode, err), (0, ""))
        finally:
            os.close(master)
            if slave != -1:
                os.close(slave)
            world.close()
        scr = Screen(self.COLS, self.ROWS)
        scr.feed(data.decode("utf-8"))
        self.assertIn("MESSAGE BOARD", scr.text())
        return scr

    @staticmethod
    def dim(scr: Screen) -> list:
        return [(y, x, ch, hex(fg), hex(bg)) for y, row in enumerate(scr.cells) for x, (ch, fg, bg, _) in enumerate(row)
                if ch.isalnum() and T.contrast(fg, bg) < T.AA_TEXT]

    def test_every_letter_clears_aa_with_the_tv_profile(self) -> None:
        scr = self.frame("--dpi-profile", "tv32")
        self.assertEqual(self.dim(scr), [])
        for title in ("PROJECTS", "PIPELINE", "NEEDS OWNER"):
            self.assertIn(title, scr.text())

    def test_the_ordinary_board_keeps_its_own_colours(self) -> None:
        scr = self.frame()
        self.assertIn(0x5E4756, {cell[1] for row in scr.cells for cell in row})


class Guide(unittest.TestCase):
    def test_the_guide_covers_what_it_should(self) -> None:
        with open(os.path.join(ROOT, "docs", "DISPLAY-SHARPNESS.md"), encoding="utf-8") as f:
            text = f.read()
        for word in ("--dpi-profile", "--sharp", "tv32", "laptop", "4k", "PC mode", "4:4:4", "Sharpness", "font-thicken",
                     T.CONTRAST_ENV, T.DPI_PROFILE_ENV):
            self.assertIn(word, text)
        for key in T.ghostty_options("tv32", 15):
            self.assertIn(key, text, "the guide should explain every setting tv32 makes")


if __name__ == "__main__":
    unittest.main()
