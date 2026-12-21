"""Local usage telemetry: token counts from logs the agents already write.

100% local and read-only. It reads the session logs each CLI keeps on this
machine and adds up the token counts in them:

    Claude (Main and 2nd account)   ~/.claude/projects/**.jsonl
    Codex                           ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
    Antigravity                     ~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl

It never reads a sign-in file, never touches an API key or OAuth token,
and never calls a billing or usage endpoint. The exact server-side figures
live on each provider's own usage page; the [Usage] drawer opens those in
the browser. What is shown here is an estimate from local logs, and says so.

Of each log line only the token counts, the model name, the timestamp and
ids used to avoid double counting are read. Message text is never kept.
Any private locked path is skipped before it is opened.

The two Claude accounts share one projects folder (the second account's
is a symlink to the first), so each session is attributed by where its
session marker lives (~/.claude-ultra/session-env/<id> → 2nd,
~/.claude/session-env/<id> → Main), then by the account id recorded in the
log, matched against sessions already attributed.

Dollar figures use list prices per million tokens (PRICES below, from the
public Anthropic pricing page; override or extend in
~/.config/nyxus-board-32/pricing.json). A subscription is not billed per
token: the column says what the same tokens would cost on the API.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

from .projects import HOME, config_dir, is_locked, runtime_dir, state_dir

BUCKET = 600                 # ten-minute buckets
KEEP = 8 * 86400
SOURCES = ("claude-main", "claude-2nd", "codex", "antigravity")
LABEL = {"claude-main": "Claude · Main", "claude-2nd": "Claude · 2nd", "codex": "Codex", "antigravity": "Antigravity"}
LINKS = [
    ("Claude Usage & Billing", "https://claude.ai/settings/usage"),
    ("Anthropic API Console", "https://console.anthropic.com/settings/billing"),
    ("OpenAI / Codex Usage", "https://platform.openai.com/usage"),
    ("Google One AI Credits (Antigravity)", "https://one.google.com/ai"),
    ("xAI / Grok Console", "https://console.x.ai"),
]
# USD per million tokens: (input, cache write, cache read, output). First match wins.
# Claude rows: platform.claude.com/docs/en/about-claude/pricing, read 2026-12-20 (5-minute cache writes).
PRICES: list[tuple[str, tuple[float, float, float, float]]] = [
    ("fable-5-2", (8, 10, 0.20, 40)), ("mythos-5-2", (8, 10, 0.20, 40)),
    ("fable-5-1", (10, 12.5, 0.25, 50)), ("mythos-5-1", (10, 12.5, 0.25, 50)),
    ("fable-5", (10, 12.5, 1, 50)), ("mythos-5", (10, 12.5, 1, 50)),
    ("opus-5-5", (4, 5, 0.20, 20)), ("opus-5", (5, 6.25, 0.50, 25)),
    ("opus-4-8", (5, 6.25, 0.50, 25)), ("opus-4-7", (5, 6.25, 0.50, 25)), ("opus-4-6", (5, 6.25, 0.50, 25)),
    ("opus-4-5", (5, 6.25, 0.50, 25)), ("opus-4", (15, 18.75, 1.50, 75)),
    ("sonnet-5-5", (2, 2.5, 0.10, 10)), ("sonnet-5", (2, 2.5, 0.20, 10)), ("sonnet-4", (3, 3.75, 0.30, 15)),
    ("haiku-5-5", (0.10, 0.125, 0.01, 0.50)), ("haiku-4-5", (1, 1.25, 0.10, 5)),
]
# Other providers are left out on purpose: no price is invented. Add yours to pricing.json:
#   {"gpt-5": [1.25, 1.25, 0.125, 10]}


def _roots() -> dict:
    over = os.environ.get("NYXUS_BOARD32_USAGE_HOME")
    h = over or HOME
    return {"claude": os.path.join(h, ".claude", "projects"),
            "main_env": os.path.join(h, ".claude", "session-env"),
            "ultra_env": os.path.join(h, ".claude-ultra", "session-env"),
            "codex": os.path.join(h, ".codex", "sessions"),
            "agy": os.path.join(h, ".gemini", "antigravity-cli", "brain")}


def load_prices() -> list[tuple[str, tuple]]:
    out = []
    try:
        with open(os.path.join(config_dir(), "pricing.json")) as f:
            raw = json.load(f)
        for k, v in raw.items() if isinstance(raw, dict) else []:
            if isinstance(v, list) and len(v) == 4 and all(isinstance(x, (int, float)) for x in v):
                out.append((str(k).lower(), tuple(float(x) for x in v)))
    except (OSError, ValueError):
        pass
    return out + PRICES


def price_of(model: str, prices: list) -> tuple | None:
    m = (model or "").lower().replace(".", "-")
    for pat, p in prices:
        if pat in m:
            return p
    return None


def cost(tok: list, model: str, prices: list) -> float | None:
    """tok = [input, cache write, cache read, output] → USD at list price, or None if the model is not priced."""
    p = price_of(model, prices)
    if p is None:
        return None
    return sum(t * r for t, r in zip(tok, p)) / 1e6


def _ts(s) -> float | None:
    if isinstance(s, (int, float)):
        return float(s) / (1000 if s > 1e11 else 1)
    if isinstance(s, str):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


class Store:
    """Buckets of tokens per (source, model), built incrementally and kept between runs."""

    def __init__(self, path: str | None = None):
        self.path = path or os.environ.get("NYXUS_BOARD32_USAGE_CACHE") or os.path.join(state_dir(), "usage-cache.json")
        self.files: dict[str, dict] = {}      # path → {size, off, src, model, sid, prev, ids, b: {"bucket|model": [4]}}
        self.accounts: dict[str, str] = {}    # account id → claude-main / claude-2nd (never shown)
        self.codex_limits: dict = {}
        self.load()

    def load(self) -> None:
        try:
            with open(self.path) as f:
                raw = json.load(f)
            if raw.get("v") == 3:
                self.files, self.accounts = raw.get("files") or {}, raw.get("accounts") or {}
                self.codex_limits = raw.get("codex_limits") or {}
        except (OSError, ValueError, AttributeError):
            pass

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            tmp = f"{self.path}.tmp-{os.getpid()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"v": 3, "files": self.files, "accounts": self.accounts, "codex_limits": self.codex_limits}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    # ── finding the logs ─────────────────────────────────────────────
    def _candidates(self, now: float) -> list[tuple[str, str]]:
        r, out, old = _roots(), [], now - KEEP

        def walk(root: str, kind: str, depth: int, want) -> None:
            stack = [(root, 0)]
            while stack:
                d, lvl = stack.pop()
                if is_locked(d):
                    continue
                try:
                    entries = list(os.scandir(d))
                except OSError:
                    continue
                for e in entries:
                    if is_locked(e.name):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if lvl < depth:
                                stack.append((e.path, lvl + 1))
                        elif want(e.name) and e.stat().st_mtime >= old:
                            out.append((e.path, kind))
                    except OSError:
                        continue

        walk(r["claude"], "claude", 3, lambda n: n.endswith(".jsonl"))
        walk(r["codex"], "codex", 3, lambda n: n.startswith("rollout-") and n.endswith(".jsonl"))
        try:
            for e in os.scandir(r["agy"]):
                p = os.path.join(e.path, ".system_generated", "logs", "transcript.jsonl")
                try:
                    if not is_locked(p) and os.stat(p).st_mtime >= old:
                        out.append((p, "agy"))
                except OSError:
                    continue
        except OSError:
            pass
        return out

    def _env_ids(self) -> tuple[set, set]:
        r = _roots()

        def names(d: str) -> set:
            try:
                return set(os.listdir(d))
            except OSError:
                return set()
        return names(r["main_env"]), names(r["ultra_env"])

    # ── reading ──────────────────────────────────────────────────────
    def refresh(self, now: float | None = None, budget: float = 4.0) -> bool:
        """Read what is new. Stops after `budget` seconds; the next call carries on. True if anything changed."""
        now = time.time() if now is None else now
        t0, changed = time.monotonic(), False
        main_ids, ultra_ids = self._env_ids()
        live = set()
        for path, kind in self._candidates(now):
            live.add(path)
            try:
                size = os.stat(path).st_size
            except OSError:
                continue
            ent = self.files.get(path)
            if ent is None or size < ent.get("off", 0):
                ent = {"off": 0, "src": "", "model": "", "sid": "", "prev": None, "ids": [], "acct": "", "b": {}}
                self.files[path] = ent
            if size == ent["off"]:
                continue
            if time.monotonic() - t0 > budget:
                continue
            try:
                with open(path, "rb") as f:
                    f.seek(ent["off"])
                    data = f.read(64_000_000)
            except OSError:
                continue
            cut = data.rfind(b"\n")
            if cut < 0:
                continue
            ent["off"] += cut + 1
            reader = {"claude": self._claude, "codex": self._codex, "agy": self._agy}[kind]
            reader(ent, data[:cut].decode("utf-8", "replace"), path)
            changed = True
        # Attribute Claude sessions to an account.
        for path, ent in self.files.items():
            if ent.get("src") not in ("claude", "claude-main", "claude-2nd"):
                continue
            sid = ent.get("sid") or os.path.basename(path)[:-6]
            src = "claude-2nd" if sid in ultra_ids else "claude-main" if sid in main_ids else ""
            if src and ent.get("acct"):
                self.accounts[ent["acct"]] = src
            ent["_want"] = src
        for ent in self.files.values():
            if "_want" in ent:
                src = ent.pop("_want") or self.accounts.get(ent.get("acct") or "", "") or "claude-main"
                if ent["src"] != src:
                    ent["src"], changed = src, True
        horizon = int((now - KEEP) // BUCKET)
        for path in list(self.files):
            ent = self.files[path]
            if path not in live:
                del self.files[path]
                changed = True
                continue
            for k in [k for k in ent["b"] if int(k.split("|", 1)[0]) < horizon]:
                del ent["b"][k]
        if changed:
            self.save()
        return changed

    @staticmethod
    def _add(ent: dict, ts: float | None, model: str, tok: list) -> None:
        if ts is None or not any(tok):
            return
        key = f"{int(ts // BUCKET)}|{model or '?'}"
        cur = ent["b"].get(key)
        ent["b"][key] = [a + b for a, b in zip(cur, tok)] if cur else list(tok)

    def _claude(self, ent: dict, text: str, path: str) -> None:
        ent["src"] = ent["src"] or "claude"
        ids = ent["ids"]
        for line in text.split("\n"):
            if '"session-owner"' in line and '"accountUuid"' in line:
                try:
                    ent["acct"] = str(json.loads(line).get("accountUuid") or "")[:64]
                except ValueError:
                    pass
                continue
            if '"usage"' not in line or '"assistant"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            msg = rec.get("message") if isinstance(rec, dict) else None
            if not isinstance(msg, dict) or rec.get("type") != "assistant":
                continue
            u = msg.get("usage")
            if not isinstance(u, dict):
                continue
            mid = str(msg.get("id") or rec.get("requestId") or "")
            if mid:
                if mid in ids:
                    continue           # the same reply, logged once per content block
                ids.append(mid)
                del ids[:-80]
            if not ent["sid"] and isinstance(rec.get("sessionId"), str):
                ent["sid"] = rec["sessionId"]
            model = str(msg.get("model") or "")
            if model.startswith("<"):
                continue
            self._add(ent, _ts(rec.get("timestamp")), model,
                      [int(u.get("input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0),
                       int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0)])

    def _codex(self, ent: dict, text: str, path: str) -> None:
        ent["src"] = "codex"
        for line in text.split("\n"):
            if '"turn_context"' in line:
                try:
                    p = json.loads(line).get("payload") or {}
                    ent["model"] = str(p.get("model") or ent["model"])
                except (ValueError, AttributeError):
                    pass
                continue
            if '"token_count"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            p = rec.get("payload") if isinstance(rec, dict) else None
            if not isinstance(p, dict) or p.get("type") != "token_count":
                continue
            ts = _ts(rec.get("timestamp"))
            rl = p.get("rate_limits")
            if isinstance(rl, dict) and ts and ts >= float(self.codex_limits.get("ts") or 0):
                lim = {"ts": ts}
                for name in ("primary", "secondary"):
                    w = rl.get(name)
                    if isinstance(w, dict) and w.get("used_percent") is not None:
                        lim[name] = {"used": float(w["used_percent"]), "minutes": w.get("window_minutes"),
                                     "resets": w.get("resets_at")}
                self.codex_limits = lim
            info = p.get("info") if isinstance(p.get("info"), dict) else {}
            tot = info.get("total_token_usage")
            if not isinstance(tot, dict):
                continue
            cur = [int(tot.get("input_tokens") or 0), int(tot.get("cached_input_tokens") or 0),
                   int(tot.get("output_tokens") or 0)]
            prev = ent.get("prev") or [0, 0, 0]
            if cur == prev or any(c < p_ for c, p_ in zip(cur, prev)):
                ent["prev"] = cur
                continue
            d_in, d_cached, d_out = (c - p_ for c, p_ in zip(cur, prev))
            ent["prev"] = cur
            # OpenAI counts cached input inside input: split them apart.
            self._add(ent, ts, ent["model"], [max(0, d_in - d_cached), 0, d_cached, d_out])

    def _agy(self, ent: dict, text: str, path: str) -> None:
        ent["src"] = "antigravity"
        for line in text.split("\n"):
            if '"PLANNER_RESPONSE"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("type") != "PLANNER_RESPONSE":
                continue
            self._add(ent, _ts(rec.get("created_at")), str(rec.get("model") or ""),
                      [int(rec.get("input_tokens") or 0), 0, int(rec.get("cache_read_tokens") or 0),
                       int(rec.get("output_tokens") or 0)])

    # ── answers ──────────────────────────────────────────────────────
    def summary(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        prices = load_prices()
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        windows = {"5h": now - 5 * 3600, "today": midnight, "7d": now - 7 * 86400, "1h": now - 3600}
        out = {s: {"label": LABEL[s], "models": {}, "spark": [0] * 24, "unpriced": False,
                   **{w: {"tok": [0, 0, 0, 0], "usd": 0.0} for w in windows}} for s in SOURCES}
        for ent in self.files.values():
            src = ent.get("src")
            if src not in out:
                continue
            o = out[src]
            for key, tok in ent["b"].items():
                b, model = key.split("|", 1)
                t = (int(b) + 1) * BUCKET       # the bucket counts once it is in the window
                usd = cost(tok, model, prices)
                for w, since in windows.items():
                    if t > since:
                        o[w]["tok"] = [a + c for a, c in zip(o[w]["tok"], tok)]
                        if usd is None:
                            if w == "7d":
                                o["unpriced"] = True
                        else:
                            o[w]["usd"] += usd
                if t > windows["7d"]:
                    m = o["models"].setdefault(model, [0, 0, 0, 0])
                    o["models"][model] = [a + c for a, c in zip(m, tok)]
                hours_ago = int((now - t) // 3600)
                if 0 <= hours_ago < 24:
                    o["spark"][23 - hours_ago] += tok[0] + tok[1] + tok[3]
        for s in SOURCES:
            o = out[s]
            for w in windows:
                tok = o[w]["tok"]
                o[w]["total"] = sum(tok)                      # everything, cache reads included
                o[w]["work"] = tok[0] + tok[1] + tok[3]       # what was actually processed fresh
            o["burn"] = o["1h"]["work"]                       # tokens per hour, right now
            o["top_model"] = max(o["models"], key=lambda m: sum(o["models"][m]), default="")
        return {"sources": out, "at": now, "codex_limits": self.codex_limits, "files": len(self.files)}


def human(n: float) -> str:
    """1234 → 1.2K · 4_560_000 → 4.6M · 2_300_000_000 → 2.3B"""
    n = float(n)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= div:
            v = n / div
            return f"{v:.0f}{unit}" if v >= 100 else f"{v:.1f}{unit}"
    return f"{n:.0f}"


def money(v: float | None) -> str:
    if v is None:
        return "—"
    return f"${v:,.0f}" if v >= 100 else f"${v:.2f}"


def statusline_dir() -> str:
    return os.environ.get("NYXUS_BOARD32_STATUSLINE") or os.path.join(runtime_dir(), "statusline")


def live_sessions(now: float | None = None, fresh: float = 900) -> list[dict]:
    """What the statusLine collector wrote: one entry per running Claude session, newest first."""
    now = time.time() if now is None else now
    out = []
    d = statusline_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, n)) as f:
                s = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(s, dict) or now - float(s.get("updated") or 0) > fresh or is_locked(str(s.get("cwd") or "")):
            continue
        out.append(s)
    out.sort(key=lambda s: -float(s.get("updated") or 0))
    return out


class Usage(threading.Thread):
    """Keeps the summary fresh in the background. The UI only ever reads `.snap`."""

    def __init__(self, interval: float = 45.0):
        super().__init__(name="usage", daemon=True)
        self.interval = interval
        self.snap: dict = {"sources": {}, "at": None, "codex_limits": {}, "files": 0, "loading": True}
        self.live: list[dict] = []
        self.version = 0
        self._stop = threading.Event()
        self._wake = threading.Event()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh(self) -> None:
        self._wake.set()

    def run(self) -> None:
        store = Store()
        try:
            os.nice(10)        # never compete with the frame loop
        except OSError:
            pass
        while not self._stop.is_set():
            try:
                store.refresh(budget=3.0)
                self.snap = store.summary()
                self.live = live_sessions()
            except Exception as e:      # a log in a shape we did not expect
                self.snap = dict(self.snap, error=f"{type(e).__name__}: {e}", loading=False)
            self.version += 1
            self._wake.wait(self.interval)
            self._wake.clear()


def main(argv: list[str] | None = None) -> int:
    """`nyxus-board-32 --usage`: the same numbers as the panel, as text."""
    store = Store()
    while store.refresh(budget=20.0):
        pass
    s = store.summary()
    print(f"{'':16}{'5h':>10}{'today':>10}{'7d':>10}{'burn/h':>10}{'est. 7d':>10}")
    for key in SOURCES:
        o = s["sources"][key]
        usd = money(o["7d"]["usd"]) + ("+" if o["unpriced"] else "") if o["7d"]["usd"] or not o["unpriced"] else "—"
        print(f"{o['label']:16}{human(o['5h']['work']):>10}{human(o['today']['work']):>10}"
              f"{human(o['7d']['work']):>10}{human(o['burn']):>10}{usd:>10}")
    print("\nTokens processed (input + cache writes + output; cache reads left out). Estimated from local logs;")
    print("dollars are API list prices, not what a subscription is billed. Exact figures:")
    for name, url in LINKS:
        print(f"  {name:38} {url}")
    return 0
