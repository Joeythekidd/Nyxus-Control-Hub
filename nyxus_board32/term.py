"""Terminal session: alternate screen, raw keys, SGR mouse, atomic frames.

Everything the board asks of the terminal is switched on in one place and
switched off again in one place, and the "off" half runs however the board
ends: a normal quit, Ctrl-C, SIGTERM, SIGHUP, an exception, Ctrl-Z, or the
interpreter exiting for any other reason (atexit). A terminal left in mouse
mode prints garbage on every click, so this is not optional.
"""

from __future__ import annotations

import atexit
import os
import select
import signal
import sys
import termios
import time
import tty
from typing import NamedTuple

# Synchronized output (DEC mode 2026): the terminal holds the frame back
# until it is complete, so a repaint can never be seen half-way through.
SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"

# 1000: press/release · 1002: motion while a button is held (drag) ·
# 1006: SGR coordinates (no 223-column limit, release tells its button).
MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1002l\x1b[?1000l"
# 2004: bracketed paste, so pasted text is one event and never "keys".
PASTE_ON = "\x1b[?2004h"
PASTE_OFF = "\x1b[?2004l"

_ENTER = "\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[0m"
_LEAVE = "\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l"


class Mouse(NamedTuple):
    """One mouse event, in 0-based cell coordinates.

    kind: "press", "release", "drag", "wheel_up", "wheel_down"
    button: 0 left, 1 middle, 2 right (wheel events carry 0)
    """
    kind: str
    x: int
    y: int
    button: int = 0
    shift: bool = False
    alt: bool = False
    ctrl: bool = False


class Paste(NamedTuple):
    """Text that arrived as one bracketed paste."""
    text: str


class Terminal:
    def __init__(self, mouse: bool = True) -> None:
        self.out_fd = sys.stdout.fileno()
        self.in_fd = sys.stdin.fileno() if sys.stdin.isatty() else None
        self.mouse = mouse
        self._saved = None
        self._active = False
        self._old_handlers: dict[int, object] = {}
        self._pending = ""       # an escape sequence still arriving
        self._pending_at = 0.0
        self._paste: list[str] | None = None
        self.resized = True
        self.stop = False
        self.stop_reason = ""

    # ── lifecycle ────────────────────────────────────────────────────
    def __enter__(self) -> "Terminal":
        if not os.isatty(self.out_fd):
            raise RuntimeError("stdout is not a terminal")
        if self.in_fd is not None:
            self._saved = termios.tcgetattr(self.in_fd)
        self._install(signal.SIGWINCH, self._on_winch)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            self._install(sig, self._on_stop)
        self._install(signal.SIGTSTP, self._on_tstp)
        self._install(signal.SIGCONT, self._on_cont)
        atexit.register(self.restore)
        self._enter()
        return self

    def _install(self, sig: int, handler) -> None:
        try:
            self._old_handlers[sig] = signal.signal(sig, handler)
        except (ValueError, OSError):
            pass  # not the main thread, or not a signal this platform has

    def _enter(self) -> None:
        if self.in_fd is not None:
            tty.setcbreak(self.in_fd)
        self._active = True
        self._write(_ENTER + (MOUSE_ON if self.mouse else "") + PASTE_ON)

    def __exit__(self, *exc) -> None:
        self.restore()

    def restore(self) -> None:
        """Hand the terminal back exactly as it was found. Safe to call twice."""
        if not self._active:
            return
        self._active = False
        try:
            self._write(PASTE_OFF + (MOUSE_OFF if self.mouse else "") + _LEAVE)
        except OSError:
            pass  # the terminal is already gone (window closed)
        if self._saved is not None:
            try:
                termios.tcsetattr(self.in_fd, termios.TCSADRAIN, self._saved)
            except (termios.error, OSError):
                pass

    def _on_winch(self, *_):
        self.resized = True

    def _on_stop(self, signum, _frame):
        self.stop = True
        self.stop_reason = signal.Signals(signum).name

    def _on_tstp(self, *_):
        # Ctrl-Z: give the shell a clean terminal, then really stop.
        self.restore()
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTSTP)

    def _on_cont(self, *_):
        if not self._active and not self.stop:
            signal.signal(signal.SIGTSTP, self._on_tstp)
            try:
                self._enter()
            except (termios.error, OSError):
                return
            self.resized = True

    # ── io ───────────────────────────────────────────────────────────
    def size(self) -> tuple[int, int]:
        try:
            s = os.get_terminal_size(self.out_fd)
            return s.columns, s.lines
        except OSError:
            return 80, 24

    def _write(self, s: str) -> None:
        data = s.encode("utf-8", "replace")
        view = memoryview(data)
        while view:
            n = os.write(self.out_fd, view)
            view = view[n:]

    def frame(self, payload: str) -> None:
        """Write one whole frame atomically. An empty payload is a no-op."""
        if payload:
            self._write(SYNC_BEGIN + payload + SYNC_END)

    def events(self, timeout: float) -> list:
        """Wait up to `timeout` for input. Returns keys (str), Mouse and Paste events."""
        if self.in_fd is None:
            if timeout > 0:
                select.select([], [], [], timeout)
            return []
        if self._pending:
            # Part of an escape sequence is waiting for its tail: do not
            # sit out a whole frame before deciding it was a bare Esc.
            timeout = min(timeout, 0.03)
        try:
            ready, _, _ = select.select([self.in_fd], [], [], max(0.0, timeout))
        except (OSError, ValueError):
            return []
        if not ready:
            if self._pending and time.monotonic() - self._pending_at > 0.05:
                data, self._pending = self._pending, ""
                return _parse(data, final=True)[0]
            return []
        try:
            raw = os.read(self.in_fd, 4096)
        except OSError:
            return []
        if not raw:  # EOF: the terminal went away
            self.stop = True
            self.stop_reason = "EOF"
            return []
        data = self._pending + raw.decode("utf-8", "replace")
        self._pending = ""
        return self._feed(data)

    def _feed(self, data: str) -> list:
        out: list = []
        while data:
            if self._paste is not None:
                end = data.find("\x1b[201~")
                if end == -1:
                    # Keep a possible split terminator out of the pasted text.
                    cut = len(data)
                    for n in range(1, 6):
                        if data.endswith("\x1b[201~"[:n]):
                            cut = len(data) - n
                            break
                    self._paste.append(data[:cut])
                    self._pending, self._pending_at = data[cut:], time.monotonic()
                    return out
                self._paste.append(data[:end])
                out.append(Paste("".join(self._paste)))
                self._paste = None
                data = data[end + 6:]
                continue
            start = data.find("\x1b[200~")
            chunk = data if start == -1 else data[:start]
            events, rest = _parse(chunk, final=False)
            out.extend(events)
            if start == -1:
                if rest:
                    self._pending, self._pending_at = rest, time.monotonic()
                return out
            self._paste = []
            data = data[start + 6:]
        return out

    def keys(self, timeout: float) -> list[str]:
        """Keys only (mouse and paste dropped): what a plain picker needs."""
        return [e for e in self.events(timeout) if isinstance(e, str)]


# Named keys. Anything else that arrives as an escape sequence is dropped.
_FINAL = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "Z": "backtab"}
_TILDE = {"1": "home", "7": "home", "4": "end", "8": "end", "5": "pgup", "6": "pgdn", "15": "f5", "3": "delete"}


def _mouse(params: str, final: str) -> Mouse | None:
    try:
        b, x, y = (int(v) for v in params.split(";"))
    except ValueError:
        return None
    shift, alt, ctrl = bool(b & 4), bool(b & 8), bool(b & 16)
    if b & 64:
        kind = "wheel_down" if b & 1 else "wheel_up"
        return Mouse(kind, x - 1, y - 1, 0, shift, alt, ctrl)
    button = b & 3
    if final == "m":
        kind = "release"
    elif b & 32:
        kind = "drag"
    else:
        kind = "press"
    if button == 3:   # motion with no button held: not something we asked for
        return None
    return Mouse(kind, x - 1, y - 1, button, shift, alt, ctrl)


def _parse(s: str, final: bool) -> tuple[list, str]:
    """Split input into events. Returns (events, unfinished tail).

    With final=False an escape sequence that has not finished arriving is
    handed back as the tail instead of being guessed at.
    """
    out: list = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "\x1b":
            if i + 1 >= n:
                if final or n == 1:
                    out.append("\x1b")   # a bare Esc key
                    return out, ""
                return out, s[i:]
            if s[i + 1] in "[O":
                j = i + 2
                while j < n and not ("@" <= s[j] <= "~"):
                    j += 1
                if j >= n:
                    if final:
                        return out, ""       # a truncated sequence: drop it
                    return out, s[i:]
                params, fin = s[i + 2:j], s[j]
                if params.startswith("<") and fin in "Mm":
                    ev = _mouse(params[1:], fin)
                    if ev is not None:
                        out.append(ev)
                elif fin == "~":
                    name = _TILDE.get(params.split(";")[0], "")
                    if name:
                        out.append(name)
                else:
                    name = _FINAL.get(fin, "")
                    if name:
                        out.append(name)
                i = j + 1
                continue
            out.append("\x1b")
            i += 1
            continue
        out.append(ch)
        i += 1
    return out, ""


def _parse_keys(s: str) -> list[str]:
    """Keys only, from a complete chunk of input (kept for the tests)."""
    return [e for e in _parse(s, final=True)[0] if isinstance(e, str)]
