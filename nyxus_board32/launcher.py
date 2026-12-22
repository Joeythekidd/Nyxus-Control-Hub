"""nyxus-board-32: put the board on the 32-inch monitor and leave it there.

    nyxus-board-32               pin it, detached, onto HDMI-A-1
    nyxus-board-32 --here        run it in this terminal instead (blocks)
    nyxus-board-32 --desk        park a copy on this machine, in its own
                                 pull-down workspace (off the numbered 1-10)
    nyxus-board-32 --show        show / hide that parked copy. Super+F12 does
                                 the same while the watcher is running, and
                                 H or Esc on the board itself puts it away
    nyxus-board-32 --library     the Library on its own, in this terminal: your
                                 project list and every Claude artifact, to
                                 search, open, or start a new project from
                                 (on the board itself: press O)
    nyxus-board-32 --show library   show the parked copy with the Library open
                                 (Super+Shift+F12 while the watcher is running)
    nyxus-board-32 --import-artifacts FILE
                                 refresh the Library's artifact list from the
                                 artifact list tool's JSON
    nyxus-board-32 --stop        take the pinned board down
                                 (--stop desk: the parked one; --stop all: both)
    nyxus-board-32 --status      what is up, how big, how fast
    nyxus-board-32 --scene NAME  change the art on every running board
                                 (mission, planet, starfield, wave, emblem, next, prev, 1-9)
    nyxus-board-32 --notify      the alert watcher on its own: tells the Owner
                                 when the board needs them, wakes waiting agents
                                 (--watch and every open board already run it)
    nyxus-board-32 --which-project   which board project the board would open
                                 from this folder, and why (see Project below)
    nyxus-board-32 --usage       local token usage as text (same as the U drawer)
    nyxus-board-32 --pocket-setup   choose the PIN and what the phone app may do
    nyxus-board-32 --pocket      Nyxus Pocket, the phone companion, on 127.0.0.1
                                 (reach it over Tailscale; see docs/COCKPIT-V2.md)

Always on:
    nyxus-board-32 --autostart on    from now on and at every login: keep the
                                     parked copy up, and pin the board to the
                                     monitor whenever it is plugged in
    nyxus-board-32 --autostart off   stop doing that
    nyxus-board-32 --watch           the watcher itself (what autostart runs);
                                     it also runs the alert watcher

The pinned board is a floating ghostty window covering 94% of the monitor,
centred, so the wallpaper frames it. It opens without taking keyboard focus
and lives under the compositor, not under the shell that launched it.

Options for pinning:
    --monitor NAME   output to use (default HDMI-A-1; env NYXUS_BOARD32_MONITOR)
    --cover 0.94     fraction of the monitor to cover (env NYXUS_BOARD32_COVER)
    --font PT        font size; default: what the display profile picks for
                     the window (env NYXUS_BOARD32_FONT)
    --if-present     exit quietly when the monitor is not connected

Options for the parked copy:
    --workspace W    where to park: 9 (default) or another workspace;
                     env NYXUS_BOARD32_DESK, where "off" tells the watcher
                     not to park one

Options passed on to the board (any mode):
    --scene NAME     scene to open on         --cycle SECS   rotate scenes
    --fps N          hero frame rate (24)     --project ID   board project
    --view mission|ambient   the clickable cockpit (default) or the showcase
                             with the ASCII hero; V switches on the board

Project (no --project needed):
    --project ID, else $NYXUS_BOARD_PROJECT, else the registered project the
    current folder (or its git repo, or a worktree's main checkout) belongs
    to, else the board's project with an active Head or the latest activity.
    With no projects registered yet the board opens on a short how-to-start
    note. Pinning or parking from inside a repo keeps that repo's project.

Sharpness (see docs/DISPLAY-SHARPNESS.md):
    --dpi-profile P  auto (default), tv32, laptop or 4k: font size, stroke
                     weight, line thickness and contrast for that kind of
                     screen. auto goes by the monitor the board opens on:
                     eDP-* is laptop, 3840x2160 and up is 4k, any other
                     external monitor is tv32 (env NYXUS_BOARD32_DPI_PROFILE)
    --sharp          the same as --dpi-profile tv32
    --font PT        still wins over the profile's font size
    With --here only the contrast changes; the terminal's font is its own.
    NYXUS_BOARD_CONTRAST=crisp|standard overrides the profile's contrast.
"""

from __future__ import annotations

import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

from . import theme

APP_ID = "com.nyxus.board32"        # the pinned board (reverse-DNS, or GTK ignores it)
DESK_ID = "com.nyxus.board32.desk"  # the copy parked on a laptop workspace
TITLE = "NYXUS-BOARD-32"
DEFAULT_MONITOR = "HDMI-A-1"
DEFAULT_HOTKEY = "SUPER, F12"    # shows / hides the parked copy; env NYXUS_BOARD32_HOTKEY ("off" = none)
DEFAULT_LIBRARY_HOTKEY = "SUPER SHIFT, F12"   # shows it with the Library open; env NYXUS_BOARD32_LIBRARY_HOTKEY
DEFAULT_DESK = "9"               # parked on workspace 9; stays wherever you move it (never follows you)
AUTOSTART = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                         "autostart", "nyxus-board-32.desktop")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELF = os.path.join(ROOT, "bin", "nyxus-board-32")


def say(msg: str) -> None:
    print(f"nyxus-board-32: {msg}")


def die(msg: str, code: int = 1) -> "NoReturn":
    print(f"nyxus-board-32: {msg}", file=sys.stderr)
    sys.exit(code)


def hypr(*args: str) -> str:
    p = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=5)
    if p.returncode != 0:
        raise RuntimeError(f"hyprctl {' '.join(args)}: {(p.stderr or p.stdout).strip()}")
    return p.stdout


def hypr_json(what: str):
    return json.loads(hypr("-j", what))


def board_windows(app_id: str = APP_ID) -> list[dict]:
    return [c for c in hypr_json("clients") if c.get("class") == app_id]


def wait_for_window(app_id: str, seconds: float = 8) -> dict | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        wins = board_windows(app_id)
        if wins:
            return wins[0]
        time.sleep(0.15)
    return None


def runtime_dir() -> str:
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/nyxus-board-32-{os.getuid()}", "nyxus-board-32")


def live_status() -> list[dict]:
    out = []
    for path in glob.glob(os.path.join(runtime_dir(), "status-*.json")):
        try:
            with open(path) as f:
                st = json.load(f)
            os.kill(int(st["pid"]), 0)
        except (OSError, ValueError, KeyError):
            continue  # stale file from a board that is gone
        out.append(st)
    return out


# ── --stop ───────────────────────────────────────────────────────────
def stop(which: str = "pinned", quiet: bool = False) -> int:
    """Close a board window. Only ever touches windows with our app ids."""
    if not shutil.which("hyprctl"):
        die("hyprctl not found; a board started with --here is closed with Q")
    ids = {"pinned": [APP_ID], "desk": [DESK_ID], "all": [APP_ID, DESK_ID]}.get(which)
    if ids is None:
        die("--stop takes nothing, 'desk' or 'all'", 2)
    closed = 0
    for app_id in ids:
        wins = board_windows(app_id)
        for c in wins:
            hypr("dispatch", "closewindow", f"address:{c['address']}")
            closed += 1
        deadline = time.monotonic() + 3
        while wins and time.monotonic() < deadline and board_windows(app_id):
            time.sleep(0.1)
    if not quiet:
        say(f"closed {closed} board window{'s' if closed != 1 else ''}" if closed else "nothing to close")
    return 0


# ── --status ─────────────────────────────────────────────────────────
def status() -> int:
    wins = []
    if shutil.which("hyprctl"):
        mons = {m["id"]: m["name"] for m in hypr_json("monitors")}
        for app_id, kind in ((APP_ID, "pinned"), (DESK_ID, "parked")):
            for c in board_windows(app_id):
                wins.append(c)
                say(f"{kind} on {mons.get(c.get('monitor'), '?')}: {c['size'][0]}x{c['size'][1]} "
                    f"at +{c['at'][0]}+{c['at'][1]}, workspace {c['workspace']['name']}")
    sts = live_status()
    for st in sts:
        age = st.get("board_age")
        link = f"board synced {age:.0f}s ago" if st.get("board_ok") and age is not None else f"board: {st.get('board_error')}"
        say(f"pid {st['pid']}: {st['cols']}x{st['rows']} cells, scene {st['scene']}, "
            f"{st['fps']:.1f} fps, {st['frame_ms']:.1f} ms/frame (max {st['frame_ms_max']:.1f}), "
            f"up {time.time() - st['started']:.0f}s, {link}")
        for err in [st.get("scene_error")] + list(st.get("scene_load_errors") or []):
            if err:
                say(f"  scene error: {err}")
    wpid = watcher_pid()
    say(f"watcher running (pid {wpid})" if wpid else "watcher not running")
    say(f"autostart at login: {autostart_state()}")
    if not wins and not sts:
        say("no board is up")
        return 1
    return 0


# ── --scene ──────────────────────────────────────────────────────────
def tell_boards(word: str) -> None:
    """Leave one word for the running boards; they read it within a frame."""
    d = runtime_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = os.path.join(d, "control.tmp")
    with open(tmp, "w") as f:
        f.write(word.strip() + "\n")
    os.replace(tmp, os.path.join(d, "control"))


def remote_scene(name: str) -> int:
    if not live_status():
        die("no running board to tell")
    tell_boards(name)
    say(f"scene → {name}")
    return 0


# ── the look of a window ─────────────────────────────────────────────
# Sharp text on whatever monitor a board lands on. theme.py knows what each
# display profile sets (pure arithmetic); here the monitor picks the profile,
# the installed Ghostty has its say, and the result goes on the command line.
# The reasons are in docs/DISPLAY-SHARPNESS.md.

# Ghostty settings of every board window, whichever profile it gets. Plain words for the shell, all of them.
WINDOW = {
    "background": "#030203", "foreground": "#efe6ec", "background-opacity": "1", "background-image": "",
    "window-padding-x": "14", "window-padding-y": "10", "window-padding-color": "background",
    "window-decoration": "false", "confirm-close-surface": "false", "cursor-style": "bar",
}


@dataclass(frozen=True)
class Look:
    """How one board window is drawn."""
    profile: str      # one of theme.PROFILES
    font: float       # points
    scale: float      # of the monitor
    contrast: str     # crisp | standard


def look_for(mon: dict, geo: tuple, profile: str, font: float | None) -> Look:
    """The look of a window of this geometry() on this monitor.

    `profile` may be "auto" (the monitor decides); a font size given by the
    user wins over the profile's, NYXUS_BOARD_CONTRAST over its contrast.
    """
    if profile == "auto":
        profile = theme.pick_profile(mon)
    scale = float(mon.get("scale") or 1)
    if abs(scale - round(scale)) > 0.01:
        say(f"{mon.get('name')} runs at scale {scale:g}; a fractional scale softens every window on it "
            "(docs/DISPLAY-SHARPNESS.md)")
    if font is None:
        font = theme.profile_font(profile, geo[0], geo[1], geo[-1], scale)
    contrast = os.environ.get(theme.CONTRAST_ENV) or theme.profile_contrast(profile)
    return Look(profile, font, scale, "crisp" if contrast.strip().lower() == "crisp" else "standard")


def ghostty_config(options: dict[str, str], path: str) -> dict[str, str]:
    """Write options to a Ghostty config file, minus any this Ghostty refuses; returns the ones it took.

    A file, because a config the user's own config includes is read after the
    command line and would win over plain flags; a --config-file is read last.
    """
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    keep = dict(options)
    for _ in range(2):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(f"{k} = {v}\n" for k, v in keep.items())
        os.replace(tmp, path)
        p = subprocess.run(["ghostty", "+validate-config", f"--config-file={path}"],
                           capture_output=True, text=True, timeout=10)
        if p.returncode == 0:
            return keep
        keys = list(keep)
        bad = {keys[int(n) - 1] for n in re.findall(re.escape(path) + r":(\d+):", p.stdout + p.stderr)
               if 0 < int(n) <= len(keys)}
        if not bad:
            break
        print(f"nyxus-board-32: this Ghostty does not take {', '.join(sorted(bad))}; left out", file=sys.stderr)
        keep = {k: v for k, v in keep.items() if k not in bad}
    raise ValueError((p.stdout + p.stderr).strip() or f"ghostty +validate-config: exit {p.returncode}")


def ghostty_cmd(app_id: str, look: Look, passthrough: list[str]) -> str:
    """The shell command that opens a board window with this look."""
    options, config = {"font-size": f"{look.font:g}", **WINDOW}, []
    path = os.path.join(runtime_dir(), f"ghostty-{app_id.rsplit('.', 1)[-1]}.conf")
    try:
        options = ghostty_config({**options, **theme.ghostty_options(look.profile, look.font, look.scale)}, path)
        config = [f"--config-file={shlex.quote(path)}"]
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"nyxus-board-32: display profile not applied, plain window instead: {e}", file=sys.stderr)
    flags = [f"--{k}={v if k in WINDOW else shlex.quote(v)}" for k, v in options.items()]
    return " ".join([
        "ghostty", f"--class={app_id}", f"--title={TITLE}", *flags, *config,
        "-e", "env", f"{theme.CONTRAST_ENV}={look.contrast}", SELF, "--here", *passthrough,
    ])


def take_profile(argv: list[str]) -> tuple[str, bool]:
    """Remove --dpi-profile and --sharp from argv. Returns (profile or "auto", was one asked for?)."""
    asked, sharp, rest = None, False, []
    it = iter(argv)
    for a in it:
        if a == "--sharp":
            sharp = True
        elif a == "--dpi-profile":
            asked = next(it, None)
            if asked is None:
                die("--dpi-profile needs a value", 2)
        elif a.startswith("--dpi-profile="):
            asked = a.split("=", 1)[1]
        else:
            rest.append(a)
    argv[:] = rest
    if asked is None and sharp:
        asked = "tv32"
    profile = (asked or os.environ.get(theme.DPI_PROFILE_ENV) or "auto").strip().lower()
    if profile not in ("auto", *theme.PROFILES):
        die(f"unknown display profile {profile!r} (auto, {', '.join(theme.PROFILES)})", 2)
    return profile, asked is not None


def contrast_here(profile: str) -> None:
    """A board in an existing terminal: a profile that was asked for sets the contrast, nothing else.

    Call it before the panels are imported: they copy some of the palette.
    """
    if os.environ.get(theme.CONTRAST_ENV) or not os.environ.get(theme.DPI_PROFILE_ENV):
        return
    if profile == "auto":
        try:
            profile = theme.pick_profile(next(m for m in hypr_json("monitors") if m.get("focused")))
        except (OSError, RuntimeError, ValueError, StopIteration, subprocess.SubprocessError):
            profile = "laptop"      # no compositor to ask, or no monitor in use
    os.environ[theme.CONTRAST_ENV] = theme.profile_contrast(profile)
    theme.set_contrast(os.environ[theme.CONTRAST_ENV])


# ── placing a window ─────────────────────────────────────────────────
def geometry(mon: dict, cover: float) -> tuple[int, int, int, int, int, int, float]:
    """Size and position of a window covering `cover` of a monitor, centred.

    Logical size is the mode divided by the scale, swapped if rotated,
    minus whatever bars have reserved along the edges. Returns
    (w, h, x and y relative to the monitor, x and y in the global layout,
    logical height).
    """
    scale = mon.get("scale") or 1
    lw, lh = mon["width"] / scale, mon["height"] / scale
    if mon.get("transform", 0) % 2 == 1:
        lw, lh = lh, lw
    rl, rt, rr, rb = (mon.get("reserved") or [0, 0, 0, 0])[:4]
    aw, ah = lw - rl - rr, lh - rt - rb
    w, h = int(aw * cover), int(ah * cover)
    rx, ry = int(rl + (aw - w) / 2), int(rt + (ah - h) / 2)
    return w, h, rx, ry, mon["x"] + rx, mon["y"] + ry, lh


def open_placed(app_id: str, workspace: str, mon: dict, geo: tuple, look: Look, passthrough: list[str]) -> dict:
    """Open a board window floating at an exact place, without taking focus.

    silent + noinitialfocus: open there without dragging the keyboard
    along. float + size/move: a panel, not a tile fighting whatever else
    lives on that workspace.
    """
    w, h, rx, ry, gx, gy, _ = geo
    try:
        prev_focus = (hypr_json("activewindow") or {}).get("address")
    except (RuntimeError, ValueError):
        prev_focus = None
    rules = f"[workspace {workspace} silent; float; noinitialfocus; size {w} {h}; move {rx} {ry}]"
    hypr("dispatch", "exec", f"{rules} {ghostty_cmd(app_id, look, passthrough)}")
    win = wait_for_window(app_id)
    if win is None:
        die("the board window never appeared; run with --here to see why")
    # Trust, then verify: whatever the compositor made of the rules, put
    # the window exactly where it belongs, in global coordinates.
    addr = f"address:{win['address']}"
    if not win.get("floating"):
        hypr("dispatch", "setfloating", addr)
    if list(win.get("size", [])) != [w, h]:
        hypr("dispatch", "resizewindowpixel", f"exact {w} {h},{addr}")
    if win.get("monitor") == mon["id"] and list(win.get("at", [])) != [gx, gy]:
        hypr("dispatch", "movewindowpixel", f"exact {gx} {gy},{addr}")
    try:
        now_focus = (hypr_json("activewindow") or {}).get("address")
        if prev_focus and now_focus == win["address"] and prev_focus != now_focus:
            hypr("dispatch", "focuswindow", f"address:{prev_focus}")
    except (RuntimeError, ValueError):
        pass
    return win


# ── pin ──────────────────────────────────────────────────────────────
def pin(monitor: str, cover: float, font: float | None, if_present: bool, passthrough: list[str],
        profile: str = "auto") -> int:
    for exe in ("hyprctl", "ghostty"):
        if not shutil.which(exe):
            die(f"{exe} not found; try --here")
    if not 0.2 <= cover <= 1.0:
        die("--cover must be between 0.2 and 1.0")

    mons = hypr_json("monitors")
    if if_present:
        # Autostart races the compositor: give a plugged-in monitor a
        # moment to show up before deciding it is not there.
        for attempt in range(10):
            if any(m["name"] == monitor for m in mons):
                if attempt:
                    # It appeared while we waited, so it may still be
                    # settling on its mode: read it again in a moment.
                    time.sleep(2)
                    mons = hypr_json("monitors")
                break
            time.sleep(1)
            mons = hypr_json("monitors")
    mon = next((m for m in mons if m["name"] == monitor), None)
    if mon is None:
        if if_present:
            return 0
        have = ", ".join(m["name"] for m in mons) or "none"
        die(f"{monitor} is not connected (connected: {have}).\n"
            f"  Plug it in, pick another with --monitor NAME, or run in this terminal with --here.", 3)

    geo = geometry(mon, cover)
    w, h, _, _, gx, gy, _ = geo
    ws = mon["activeWorkspace"]["id"]
    look = look_for(mon, geo, profile, font)
    stop("pinned", quiet=True)  # replace a board that is already up
    win = open_placed(APP_ID, str(ws), mon, geo, look, passthrough)
    if win.get("monitor") != mon["id"]:
        hypr("dispatch", "movetoworkspacesilent", f"{ws},address:{win['address']}")
        hypr("dispatch", "movewindowpixel", f"exact {gx} {gy},address:{win['address']}")

    say(f"board up on {monitor} (workspace {ws}): {w}x{h} at +{gx}+{gy}, "
        f"{cover:.0%} cover, font {look.font:g}, display profile {look.profile}")
    say("take it down with  nyxus-board-32 --stop")
    return 0


# ── --desk ───────────────────────────────────────────────────────────
def desk(workspace: str, font: float | None, passthrough: list[str], quiet: bool = False,
         profile: str = "auto") -> int:
    """Park a copy of the board on this machine without switching to it.

    By default it gets a special workspace of its own, which slides over
    whatever you are doing and away again (--show), so none of the numbered
    workspaces is used up. --workspace N parks it on a numbered one instead.
    """
    for exe in ("hyprctl", "ghostty"):
        if not shutil.which(exe):
            die(f"{exe} not found; try --here")
    if not re.fullmatch(r"\d+|special:[A-Za-z0-9_-]+", workspace):
        die("--workspace takes a number or special:NAME", 2)
    mons = hypr_json("monitors")
    mon = next((m for m in mons if m["name"].startswith("eDP")), None) or next((m for m in mons if m.get("focused")), mons[0])
    geo = geometry(mon, 0.96)
    w, h, _, _, gx, gy, _ = geo
    look = look_for(mon, geo, profile, font)
    stop("desk", quiet=True)
    win = open_placed(DESK_ID, workspace, mon, geo, look, ["--role", "desk", *passthrough])
    # A numbered workspace belongs on the laptop panel, wherever it was made.
    if workspace.isdigit() and win.get("monitor") != mon["id"]:
        hypr("dispatch", "moveworkspacetomonitor", f"{workspace} {mon['name']}")
        hypr("dispatch", "movewindowpixel", f"exact {gx} {gy},address:{win['address']}")
    if not quiet:
        say(f"board parked on {workspace}: {w}x{h}, font {look.font:g}, display profile {look.profile}")
        say("show or hide it with  nyxus-board-32 --show   (close it with --stop desk)")
    return 0


def desk_showing(name: str) -> bool:
    """Is this special workspace pulled down over a monitor right now?"""
    return any((m.get("specialWorkspace") or {}).get("name") == name for m in hypr_json("monitors"))


def hide_desk() -> None:
    """Put the parked copy away if it is showing. Never brings it out."""
    for win in board_windows(DESK_ID):
        name = win["workspace"]["name"]
        if name.startswith("special:") and desk_showing(name):
            hypr("dispatch", "togglespecialworkspace", name.split(":", 1)[1])
        return


def show(default_ws: str, font: float | None, passthrough: list[str], library: bool = False,
         profile: str = "auto") -> int:
    """Bring the parked copy into view, or put it away again.

    With library=True it is always brought into view, with the Library
    open: asking for the Library never hides the board.
    """
    if not shutil.which("hyprctl"):
        die("hyprctl not found; try --here")
    wins = board_windows(DESK_ID)
    if not wins:
        # A board that starts now would miss a word left for it, so a new
        # one is told on its command line instead.
        desk(default_ws, font, [*passthrough, "--open", "library"] if library else passthrough, quiet=True,
             profile=profile)
        wins = board_windows(DESK_ID)
        if not wins:
            die("could not park a board to show")
    elif library:
        tell_boards("library")
    name = wins[0]["workspace"]["name"]
    if name.startswith("special:"):
        showing = desk_showing(name)
        if not library and not showing:
            tell_boards("board")   # the plain hotkey always brings out the board itself
        if not (library and showing):
            hypr("dispatch", "togglespecialworkspace", name.split(":", 1)[1])
    else:
        if not library:
            tell_boards("board")
        hypr("dispatch", "workspace", name)
    return 0


# ── --watch ──────────────────────────────────────────────────────────
def _pidfile() -> str:
    return os.path.join(runtime_dir(), "watch.pid")


def watcher_pid() -> int | None:
    try:
        with open(_pidfile()) as f:
            pid = int(f.read().strip())
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if b"nyxus_board32" in f.read():
                return pid
    except (OSError, ValueError):
        pass
    return None


def _find_hyprland() -> str | None:
    """Path of the running Hyprland's event socket, setting its signature."""
    base = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "", "hypr")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if sig and os.path.exists(os.path.join(base, sig, ".socket2.sock")):
        return os.path.join(base, sig, ".socket2.sock")
    socks = sorted(glob.glob(os.path.join(base, "*", ".socket2.sock")), key=os.path.getmtime)
    if not socks:
        return None
    os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = os.path.basename(os.path.dirname(socks[-1]))
    return socks[-1]


def watch(monitor: str, desk_ws: str, passthrough: list[str]) -> int:
    """Keep the boards where they belong, for as long as the session lasts.

    On start, and again whenever the monitor is plugged in: pin the board
    to it. When it is unplugged: take the pinned board down, so it is not
    left stranded over the laptop screen. Also parks the laptop copy once
    at start. A board you close yourself stays closed until the next
    plug-in or login.
    """
    os.makedirs(runtime_dir(), mode=0o700, exist_ok=True)
    lock = open(os.path.join(runtime_dir(), "watch.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # a watcher is already running
    with open(_pidfile(), "w") as f:
        f.write(str(os.getpid()))
    log_path = os.path.join(runtime_dir(), "watch.log")
    log_file = open(log_path, "w", buffering=1)

    def log(msg: str) -> None:
        log_file.write(time.strftime("%H:%M:%S ") + msg + "\n")

    def run(*args: str) -> None:
        p = subprocess.run([SELF, *args], capture_output=True, text=True)
        out = (p.stdout + p.stderr).strip().replace("\n", " | ")
        log(f"{' '.join(args)} -> rc {p.returncode}  {out}")

    def on_stop(*_):
        raise SystemExit(0)

    # The show/hide hotkey is registered with the running compositor by
    # the watcher itself, so no Hyprland config file has to be edited. A
    # config reload wipes runtime binds, so it is put back after each one.
    hotkey = os.environ.get("NYXUS_BOARD32_HOTKEY") or DEFAULT_HOTKEY
    lib_hotkey = os.environ.get("NYXUS_BOARD32_LIBRARY_HOTKEY") or DEFAULT_LIBRARY_HOTKEY
    if desk_ws == "off":
        hotkey = lib_hotkey = "off"

    def set_hotkey(bound: bool) -> None:
        for keys, what in ((hotkey, "--show"), (lib_hotkey, "--show library")):
            if keys.lower() == "off":
                continue
            try:
                hypr("keyword", "unbind", keys)
                if bound:
                    hypr("keyword", "bind", f"{keys}, exec, {SELF} {what}")
                log(f"hotkey {keys} {'bound' if bound else 'released'}")
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                log(f"hotkey {keys}: {e}")

    # Alerts do not depend on a board being on screen: the watcher carries
    # the notifier too (one per machine; a second copy stays silent).
    if os.environ.get("NYXUS_BOARD32_NOTIFIER", "on") != "off":
        try:
            from .notify import Notifier
            from .watchdog import project_health
            Notifier(health_fn=project_health).start()
            log("alert watcher started")
        except Exception as e:  # alerts are an extra; the watcher's own job goes on
            log(f"alert watcher failed to start: {e}")

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    log(f"watching for {monitor}; parked copy: workspace {desk_ws}; hotkeys: {hotkey} / {lib_hotkey}")
    first = True
    try:
        while True:
            path = _find_hyprland()
            if not path:
                time.sleep(2)
                continue
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(path)
            except OSError:
                sock.close()
                time.sleep(2)
                continue
            try:
                if first:
                    first = False
                    if desk_ws != "off" and not board_windows(DESK_ID):
                        run("--desk", "--workspace", desk_ws, *passthrough)
                set_hotkey(True)
                if not board_windows(APP_ID):
                    run("--monitor", monitor, "--if-present", *passthrough)
                buf = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break  # the compositor went away; wait for the next one
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        event, _, data = line.decode("utf-8", "replace").partition(">>")
                        if event == "configreloaded":
                            set_hotkey(True)
                            continue
                        if data != monitor:
                            continue
                        if event == "monitoradded":
                            log(f"{monitor} connected")
                            time.sleep(2)  # let the output finish coming up
                            run("--monitor", monitor, "--if-present", *passthrough)
                        elif event == "monitorremoved":
                            log(f"{monitor} disconnected")
                            run("--stop")
            except (OSError, RuntimeError, ValueError) as e:
                log(f"error: {e}")
            finally:
                sock.close()
            time.sleep(2)
    finally:
        set_hotkey(False)
        try:
            os.unlink(_pidfile())
        except OSError:
            pass


# ── --autostart ──────────────────────────────────────────────────────
_DESKTOP = """[Desktop Entry]
Type=Application
Name=Nyxus Board 32
Comment=Keep the Nyxus Control Board parked on the laptop and pinned to the 32-inch monitor whenever it is connected
Exec={self} --watch
Icon=nyxus
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
Hidden={hidden}
"""


def autostart_state() -> str:
    try:
        with open(AUTOSTART) as f:
            txt = f.read()
    except OSError:
        return "off"
    return "off" if "Hidden=true" in txt else "on"


def autostart(mode: str) -> int:
    if mode == "status":
        say(f"autostart at login: {autostart_state()}")
        return 0
    if mode not in ("on", "off"):
        die("--autostart takes on, off or status", 2)
    os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
    # "off" keeps the file and marks it Hidden, which is how an XDG
    # autostart entry is disabled; nothing is deleted.
    tmp = AUTOSTART + ".tmp"
    with open(tmp, "w") as f:
        f.write(_DESKTOP.format(self=SELF, hidden="false" if mode == "on" else "true"))
    os.replace(tmp, AUTOSTART)
    pid = watcher_pid()
    if mode == "on":
        if pid:
            say(f"autostart on; watcher already running (pid {pid})")
        elif shutil.which("hyprctl"):
            hypr("dispatch", "exec", f"{SELF} --watch")  # under the compositor, as at login
            say("autostart on; watcher started")
        else:
            say("autostart on; the watcher starts at next login")
    else:
        if pid:
            os.kill(pid, signal.SIGTERM)
        say("autostart off; watcher stopped. Boards that are up stay up (--stop all closes them)")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "-h" in argv or "--help" in argv:
        print(__doc__.strip())
        return 0
    profile, asked = take_profile(argv)
    if asked:
        os.environ[theme.DPI_PROFILE_ENV] = profile     # --watch starts its boards as child processes

    def take_flag(name: str) -> bool:
        if name in argv:
            argv.remove(name)
            return True
        return False

    def take_value(name: str, default: str | None = None) -> str | None:
        for i, a in enumerate(argv):
            if a == name:
                if i + 1 >= len(argv):
                    die(f"{name} needs a value")
                val = argv[i + 1]
                del argv[i:i + 2]
                return val
            if a.startswith(name + "="):
                del argv[i]
                return a.split("=", 1)[1]
        return default

    if take_flag("--here"):
        contrast_here(profile)
        from .app import main as app_main
        return app_main(argv)
    if take_flag("--which-project"):
        return which_project(take_value("--project"))
    if "--stop" in argv:
        i = argv.index("--stop")
        which = argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("-") else "pinned"
        return stop(which)
    if take_flag("--status"):
        return status()
    if take_flag("--pocket-setup"):
        from .pocket import setup
        return setup()
    if take_flag("--pocket-status"):
        from .pocket import status as pocket_status
        return pocket_status()
    if take_flag("--pocket"):
        from .pocket import main as pocket_main
        return pocket_main(argv)
    if take_flag("--notify"):
        from .notify import main as notify_main
        return notify_main(argv)
    if take_flag("--usage"):
        from .usage import main as usage_main
        return usage_main(argv)
    if take_flag("--library"):
        contrast_here(profile)
        from .library import main as library_main
        return library_main(argv)
    if "--import-artifacts" in argv:
        from .library import import_artifacts
        src = take_value("--import-artifacts")
        try:
            n, dest = import_artifacts(src)
        except (OSError, ValueError) as e:
            die(f"could not import {src}: {e}")
        say(f"{n} artifacts indexed in {dest}")
        return 0
    if "--autostart" in argv:
        if asked:
            print(f"nyxus-board-32: autostart picks the profile by monitor; to fix one, set "
                  f"{theme.DPI_PROFILE_ENV}={profile} in the session's environment", file=sys.stderr)
        return autostart(take_value("--autostart") or "status")

    if_present = take_flag("--if-present")
    monitor = take_value("--monitor", os.environ.get("NYXUS_BOARD32_MONITOR") or DEFAULT_MONITOR)
    try:
        cover = float(take_value("--cover", os.environ.get("NYXUS_BOARD32_COVER") or "0.94"))
        font_s = take_value("--font", os.environ.get("NYXUS_BOARD32_FONT"))
        font = float(font_s) if font_s else None
    except ValueError:
        die("--cover and --font take numbers")

    want_desk = take_flag("--desk")
    want_show = take_flag("--show")
    show_library = want_show and take_flag("library")
    want_watch = take_flag("--watch")
    desk_ws = take_value("--workspace", os.environ.get("NYXUS_BOARD32_DESK") or DEFAULT_DESK)

    # --scene on its own, while a board is running, means "change the
    # scene on the running boards".
    if "--scene" in argv and live_status() and not (want_desk or want_show or want_watch or board_only_flags(argv)):
        return remote_scene(take_value("--scene") or "next")

    known = {"--scene", "--cycle", "--fps", "--project", "--view"}
    i = 0
    while i < len(argv):
        if argv[i].split("=", 1)[0] not in known:
            die(f"unknown option {argv[i]} (see --help)", 2)
        i += 1 if "=" in argv[i] else 2
    if want_watch:
        return watch(monitor, desk_ws, argv)
    if want_show:          # the hotkey path: no board query here, it must be instant
        return show(desk_ws, font, argv, library=show_library, profile=profile)
    # The pinned and parked copies start in the compositor's folder, not
    # this one: if this folder is a registered project, say so up front.
    argv = with_here_project(argv)
    if want_desk:
        return desk(desk_ws, font, argv, profile=profile)
    return pin(monitor, cover, font, if_present, argv, profile=profile)


def which_project(explicit: str | None) -> int:
    from .autoproject import resolve
    pick = resolve(explicit)
    print(json.dumps({"project": pick.project, "how": pick.how, "detail": pick.detail, "note": pick.note}))
    return 0 if pick.project else 1


def with_here_project(argv: list[str]) -> list[str]:
    """argv, plus --project <id> when this folder belongs to a registered project."""
    if any(a.split("=", 1)[0] == "--project" for a in argv):
        return argv
    from .autoproject import resolve
    pick = resolve(None)
    return argv + ["--project", pick.project] if pick.how in ("cwd", "env") else argv


def board_only_flags(argv: list[str]) -> bool:
    return any(a.split("=", 1)[0] in ("--cycle", "--fps", "--project", "--view") for a in argv)


if __name__ == "__main__":
    sys.exit(main())
