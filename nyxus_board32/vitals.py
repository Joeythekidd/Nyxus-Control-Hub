"""Live machine vitals: CPU, GPU, memory, disk, temperatures, fans, network.

Everything comes from /proc and /sys except the NVIDIA card, which is read
from one long-lived `nvidia-smi -l` stream rather than a new process per
sample. If the dashboard dies, that stream's pipe closes and it exits too.

Network: bytes in and out of the interface that carries the default route,
turned into a rate each second. "Online" is decided locally: a default
route on a link that is up. If NetworkManager is running, its own verdict
(full / limited / sign-in page) is read with `nmcli`. This module never
contacts anything on the network itself.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import threading
import time
from collections import deque

HISTORY = 90
NM_EVERY = 20.0      # seconds between asking NetworkManager what it thinks
_GPU_QUERY = "utilization.gpu,temperature.gpu,memory.used,memory.total,power.draw,name"


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _num(s: object) -> float | None:
    try:
        return float(str(s).strip())
    except (TypeError, ValueError):
        return None


def _hwmon() -> dict[str, str]:
    """hwmon chip name → directory (first one wins)."""
    out: dict[str, str] = {}
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = _read(os.path.join(d, "name"))
        if name and name not in out:
            out[name] = d
    return out


def parse_net_dev(text: str) -> dict[str, tuple[int, int]]:
    """/proc/net/dev → interface: (bytes received, bytes sent)."""
    out: dict[str, tuple[int, int]] = {}
    for line in (text or "").splitlines()[2:]:
        name, _, rest = line.partition(":")
        f = rest.split()
        if len(f) >= 9:
            try:
                out[name.strip()] = (int(f[0]), int(f[8]))
            except ValueError:
                pass
    return out


def default_iface(route4: str, route6: str = "") -> str | None:
    """The interface the default route leaves by (IPv4 first, lowest metric), or None."""
    best: tuple[int, str] | None = None
    for line in (route4 or "").splitlines()[1:]:
        f = line.split()
        if len(f) >= 8 and f[1] == "00000000" and f[7] == "00000000":
            try:
                up = int(f[3], 16) & 1
                metric = int(f[6])
            except ValueError:
                continue
            if up and (best is None or metric < best[0]):
                best = (metric, f[0])
    if best:
        return best[1]
    for line in (route6 or "").splitlines():
        f = line.split()
        if len(f) >= 10 and f[0] == "0" * 32 and f[1] == "00" and f[-1] != "lo":
            return f[-1]
    return None


def human_rate(bps: float | None) -> str:
    """Bytes per second, short: 0 B/s, 840 B/s, 12 kB/s, 1.4 MB/s, 1.2 GB/s."""
    if bps is None:
        return "—"
    for unit, size in (("GB/s", 1e9), ("MB/s", 1e6), ("kB/s", 1e3)):
        if bps >= size:
            v = bps / size
            return f"{v:.1f} {unit}" if v < 10 else f"{v:.0f} {unit}"
    return f"{bps:.0f} B/s"


def human_size(n: float | None) -> str:
    if n is None:
        return "—"
    for unit, size in (("T", 2**40), ("G", 2**30), ("M", 2**20), ("K", 2**10)):
        if n >= size:
            v = n / size
            return f"{v:.1f}{unit}" if v < 10 else f"{v:.0f}{unit}"
    return f"{n:.0f}B"


NET_WORDS = {"online": "ONLINE", "limited": "NO INTERNET", "portal": "SIGN-IN PAGE", "offline": "OFFLINE"}


def net_state(iface: str | None, link_up: bool, nm: str | None) -> tuple[str, str]:
    """(state, why). state is one of online / limited / portal / offline."""
    if not iface:
        return "offline", "no default route"
    if not link_up:
        return "offline", f"{iface} is down"
    if nm == "full":
        return "online", "internet reachable (NetworkManager)"
    if nm == "limited":
        return "limited", "connected, but no internet (NetworkManager)"
    if nm == "portal":
        return "portal", "a sign-in page is in the way (NetworkManager)"
    if nm == "none":
        return "offline", "NetworkManager reports no connection"
    return "online", "link up with a default route (not verified further)"


class Vitals(threading.Thread):
    def __init__(self, proc: str = "/proc", sys_net: str = "/sys/class/net", disk_path: str | None = None) -> None:
        super().__init__(name="vitals", daemon=True)
        self.snap: dict = {
            "cpu": None, "cpu_temp": None, "cpu_hist": [],
            "gpu": None, "gpu_hist": [],
            "mem_used": None, "mem_total": None,
            "fans": [], "nvme_temp": None,
            "net": None, "disk": None,
        }
        self._proc, self._sys_net = proc, sys_net
        self._disk_path = disk_path
        self._down_hist: deque = deque(maxlen=HISTORY)
        self._up_hist: deque = deque(maxlen=HISTORY)
        self._net_prev: tuple[str, int, int, float] | None = None
        self._net_total = [0, 0]
        self._nm: str | None = None
        self._nm_at = 0.0
        self._stop = threading.Event()
        self._cpu_hist: deque = deque(maxlen=HISTORY)
        self._gpu_hist: deque = deque(maxlen=HISTORY)
        self._gpu: dict | None = None
        self._gpu_at = 0.0
        self._smi: subprocess.Popen | None = None
        self._prev_cpu: tuple[int, int] | None = None
        self._hw = _hwmon()

    def stop(self) -> None:
        self._stop.set()
        p = self._smi
        if p and p.poll() is None:
            p.terminate()

    # ── gpu ──────────────────────────────────────────────────────────
    def _start_smi(self) -> None:
        exe = shutil.which("nvidia-smi")
        if not exe:
            return
        try:
            self._smi = subprocess.Popen(
                [exe, f"--query-gpu={_GPU_QUERY}", "--format=csv,noheader,nounits", "-l", "2"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True,
            )
        except OSError:
            self._smi = None
            return
        threading.Thread(target=self._read_smi, name="nvidia-smi", daemon=True).start()

    def _read_smi(self) -> None:
        p = self._smi
        try:
            for line in p.stdout:
                f = [x.strip() for x in line.split(",")]
                if len(f) < 6:
                    continue
                self._gpu = {
                    "util": _num(f[0]), "temp": _num(f[1]),
                    "mem_used": _num(f[2]), "mem_total": _num(f[3]),
                    "power": _num(f[4]),
                    "name": f[5].replace("NVIDIA ", "").replace("GeForce ", "").replace(" Laptop GPU", ""),
                }
                self._gpu_at = time.monotonic()
        except (OSError, ValueError):
            pass

    def _amd_gpu(self) -> dict | None:
        """Fallback when there is no NVIDIA card: the amdgpu sysfs nodes."""
        for dev in sorted(glob.glob("/sys/class/drm/card[0-9]/device")):
            util = _num(_read(os.path.join(dev, "gpu_busy_percent")))
            if util is None:
                continue
            used = _num(_read(os.path.join(dev, "mem_info_vram_used")))
            total = _num(_read(os.path.join(dev, "mem_info_vram_total")))
            temp = None
            hw = self._hw.get("amdgpu")
            if hw:
                t = _num(_read(os.path.join(hw, "temp1_input")))
                temp = t / 1000 if t is not None else None
            return {
                "util": util, "temp": temp,
                "mem_used": used / 2**20 if used is not None else None,
                "mem_total": total / 2**20 if total is not None else None,
                "power": None, "name": "Radeon",
            }
        return None

    # ── cpu / memory / sensors ───────────────────────────────────────
    def _cpu(self) -> float | None:
        line = _read("/proc/stat")
        if not line:
            return None
        f = line.split("\n", 1)[0].split()[1:]
        try:
            vals = [int(x) for x in f]
        except ValueError:
            return None
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals[:8])
        prev, self._prev_cpu = self._prev_cpu, (idle, total)
        if prev is None or total == prev[1]:
            return None
        return max(0.0, min(100.0, 100.0 * (1 - (idle - prev[0]) / (total - prev[1]))))

    def _cpu_temp(self) -> float | None:
        for chip in ("k10temp", "zenpower", "coretemp"):
            hw = self._hw.get(chip)
            if hw:
                t = _num(_read(os.path.join(hw, "temp1_input")))
                if t is not None:
                    return t / 1000
        t = _num(_read("/sys/class/thermal/thermal_zone0/temp"))
        return t / 1000 if t is not None else None

    def _mem(self) -> tuple[float | None, float | None]:
        txt = _read("/proc/meminfo")
        if not txt:
            return None, None
        kv = {}
        for line in txt.splitlines():
            k, _, v = line.partition(":")
            kv[k] = _num(v.split()[0]) if v.split() else None
        total, avail = kv.get("MemTotal"), kv.get("MemAvailable")
        if not total or avail is None:
            return None, None
        return (total - avail) / 2**20, total / 2**20  # GiB

    def _fans(self) -> list[int]:
        hw = self._hw.get("dell_smm")
        if not hw:
            return []
        out = []
        for p in sorted(glob.glob(os.path.join(hw, "fan*_input"))):
            v = _num(_read(p))
            if v is not None:
                out.append(int(v))
        return out

    def _nvme(self) -> float | None:
        hw = self._hw.get("nvme")
        t = _num(_read(os.path.join(hw, "temp1_input"))) if hw else None
        return t / 1000 if t is not None else None

    # ── network / disk ───────────────────────────────────────────────
    def _nm_connectivity(self) -> str | None:
        """NetworkManager's own verdict, asked at most every NM_EVERY seconds. None if there is no nmcli."""
        if time.monotonic() - self._nm_at < NM_EVERY and self._nm_at:
            return self._nm
        self._nm_at = time.monotonic()
        tool = os.environ.get("NYXUS_BOARD32_NMCLI")
        if tool == "off":
            self._nm = None
            return None
        tool = tool or shutil.which("nmcli")
        if not tool:
            self._nm = None
            return None
        try:
            out = subprocess.run([tool, "-t", "-f", "CONNECTIVITY", "general", "status"], capture_output=True, text=True,
                                 timeout=3, stdin=subprocess.DEVNULL).stdout.strip().lower()
        except (OSError, subprocess.SubprocessError):
            out = ""
        self._nm = out if out in ("full", "limited", "portal", "none") else None
        return self._nm

    def net(self, now: float | None = None) -> dict:
        """One network sample: state, interface, rates, history, totals since the board started."""
        now = time.monotonic() if now is None else now
        iface = default_iface(_read(os.path.join(self._proc, "net", "route")) or "",
                              _read(os.path.join(self._proc, "net", "ipv6_route")) or "")
        counts = parse_net_dev(_read(os.path.join(self._proc, "net", "dev")) or "")
        link_up = bool(iface) and (_read(os.path.join(self._sys_net, iface, "operstate")) or "unknown") != "down"
        state, why = net_state(iface, link_up, self._nm_connectivity() if iface and link_up else None)
        down = up = None
        if iface and iface in counts:
            rx, tx = counts[iface]
            prev = self._net_prev
            if prev and prev[0] == iface and now > prev[3] and rx >= prev[1] and tx >= prev[2]:
                dt = now - prev[3]
                down, up = (rx - prev[1]) / dt, (tx - prev[2]) / dt
                self._net_total[0] += rx - prev[1]
                self._net_total[1] += tx - prev[2]
                self._down_hist.append(down)
                self._up_hist.append(up)
            self._net_prev = (iface, rx, tx, now)
        else:
            self._net_prev = None
        return {"iface": iface or "", "state": state, "why": why, "down": down, "up": up,
                "down_hist": list(self._down_hist), "up_hist": list(self._up_hist),
                "rx_total": self._net_total[0], "tx_total": self._net_total[1]}

    def disk(self) -> dict | None:
        """Space on the filesystem that holds the projects vault."""
        path = self._disk_path
        if path is None:
            from .projects import vault_root
            path = self._disk_path = vault_root()
        for p in (path, os.path.dirname(path) or "/", "/"):
            try:
                st = os.statvfs(p)
            except OSError:
                continue
            total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
            if total:
                return {"path": p, "total": total, "free": free, "used": total - free, "pct": 100.0 * (total - free) / total}
        return None

    def run(self) -> None:
        self._start_smi()
        self._cpu()  # prime the delta
        while not self._stop.wait(1.0):
            try:
                cpu = self._cpu()
                if cpu is not None:
                    self._cpu_hist.append(cpu)
                gpu = self._gpu if time.monotonic() - self._gpu_at < 8 else None
                if gpu is None and self._smi is None:
                    gpu = self._amd_gpu()
                if gpu and gpu.get("util") is not None:
                    self._gpu_hist.append(gpu["util"])
                used, total = self._mem()
                self.snap = {
                    "cpu": cpu if cpu is not None else self.snap.get("cpu"),
                    "cpu_temp": self._cpu_temp(),
                    "cpu_hist": list(self._cpu_hist),
                    "gpu": gpu,
                    "gpu_hist": list(self._gpu_hist),
                    "mem_used": used, "mem_total": total,
                    "fans": self._fans(),
                    "nvme_temp": self._nvme(),
                    "net": self.net(),
                    "disk": self.disk(),
                }
            except Exception:
                pass  # a sensor vanished mid-read; try again next second
