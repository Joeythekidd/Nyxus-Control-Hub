"""Optional live audio spectrum, borrowed from cava in raw-output mode.

cava listens to the monitor of the default output (what is playing, not
the microphone) and prints one line of bar heights per frame. It is only
running while a scene that asked for it is on screen.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

_CONF = """[general]
framerate = 30
bars = {bars}
autosens = 1
[output]
method = raw
raw_target = /dev/stdout
data_format = ascii
ascii_max_range = 1000
bar_delimiter = 59
frame_delimiter = 10
channels = mono
mono_option = average
[smoothing]
noise_reduction = 70
"""


def runtime_dir() -> str:
    d = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/nyxus-board-32-{os.getuid()}", "nyxus-board-32")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


class Spectrum:
    """Latest spectrum frame from cava, as floats in 0..1."""

    def __init__(self, bars: int):
        self.bars = bars
        self.levels: list[float] = []
        self.heard_at = 0.0  # monotonic time of the last non-silent frame
        self._proc: subprocess.Popen | None = None

    def start(self) -> bool:
        exe = shutil.which("cava")
        if not exe:
            return False
        conf = os.path.join(runtime_dir(), f"cava-{os.getpid()}.conf")
        try:
            with open(conf, "w") as f:
                f.write(_CONF.format(bars=self.bars))
            self._proc = subprocess.Popen(
                [exe, "-p", conf], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, text=True,
            )
        except OSError:
            self._proc = None
            return False
        threading.Thread(target=self._read, name="cava", daemon=True).start()
        return True

    def _read(self) -> None:
        p = self._proc
        try:
            for line in p.stdout:
                try:
                    vals = [int(v) / 1000 for v in line.strip().strip(";").split(";") if v]
                except ValueError:
                    continue
                if not vals:
                    continue
                self.levels = vals
                if max(vals) > 0.02:
                    self.heard_at = time.monotonic()
        except (OSError, ValueError):
            pass

    @property
    def live(self) -> bool:
        """True while something audible was playing in the last few seconds."""
        return self.heard_at > 0 and time.monotonic() - self.heard_at < 2.5

    def stop(self) -> None:
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                p.kill()
        try:
            os.unlink(os.path.join(runtime_dir(), f"cava-{os.getpid()}.conf"))
        except OSError:
            pass
