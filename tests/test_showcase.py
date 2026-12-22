#!/usr/bin/env python3
"""Checks for the self-contained Control Hub v2.2 showcase page and the README.

    python3 -m unittest tests/test_showcase.py [-v]

The page: balanced and accessible HTML, JavaScript that compiles, no external
resource, tracker, CDN or private name, no stale wording, live status badges,
every v2.2 section. Then both the page and the README against the code they
describe: display profiles against theme.py, commands and flags against the
real programs, Pocket cards against pocket_rich.py, platforms against the CI
workflow, and test counts against the test files. With Chrome or Chromium
installed it also opens the page headless, on a desktop and a 390-pixel phone.

What cannot run here is skipped with its reason (no node, no browser, or a
checkout where Pocket does not serve the rich views yet).
"""

from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import fcntl
import functools
from html.parser import HTMLParser
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import quote
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from nyxus_board32 import pocket_rich, theme as T  # noqa: E402

ROOT_SHOWCASE = os.path.join(ROOT, "docs", "index.html")
SHOWCASE = os.path.join(ROOT, "docs", "showcase", "index.html")
SHOWCASE_FILES = (
    ("docs/index.html", ROOT_SHOWCASE),
    ("docs/showcase/index.html", SHOWCASE),
)
REQUIRED_PLAIN_LINKS = (
    "https://youtu.be/duV3TDRZ49k",
    "https://youtu.be/qmyNnICf97c",
    "https://www.youtube.com/@NyxusSuxyn",
    "https://github.com/Joeythekidd/Nyxus-Control-Hub",
    "https://joeythekidd.github.io/Nyxus-Suxyn/",
    "https://joeythekidd.github.io/Nyxus-Suxyn/pocket/",
)
FORBIDDEN_EMBED_TAGS = frozenset({"iframe", "embed", "object", "video", "audio"})


def _external_refuse_words() -> list[str]:
    path = os.environ.get("NYXUS_REFUSE_LIST") or os.path.expanduser("~/.config/nyxus/bake-refuse.list")
    if not path or not os.path.isfile(path):
        return []
    out: list[str] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if s and not s.startswith("#"):
                    out.append(s.lower())
    except OSError:
        return []
    return out


VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _ShowcaseParser(HTMLParser):
    """Lightweight HTML/SVG structure and section inspector."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, int]] = []
        self.mismatches: list[str] = []
        self.meta_csp: list[str] = []
        self.external_resources: list[str] = []
        self.embed_tags: list[str] = []
        self.anchor_hrefs: set[str] = set()
        self.style_blocks: list[str] = []
        self._in_style = False
        self._current_section: str | None = None
        self._capture_status: dict | None = None
        self.status_badges: list[dict] = []
        self.section_text: dict[str, list[str]] = {}
        self.section_headings: dict[str, list[str]] = {}
        self._in_h3 = False
        self._h3_buf: list[str] = []
        self._in_suite_table = False
        self._in_suite_tbody = False
        self._suite_row_is_sum = False
        self._suite_row_cells: list[str] = []
        self._in_suite_td = False
        self._td_buf: list[str] = []
        self.suite_rows: list[tuple[str, int, bool]] = []
        self._in_total_p = False
        self._total_buf: list[str] = []
        self.total_text: str | None = None

    @staticmethod
    def _is_external(value: str | None) -> bool:
        if not value:
            return False
        v = value.strip().lower()
        return v.startswith(("http://", "https://", "//"))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect_attrs(tag.lower(), dict(attrs))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = dict(attrs)
        self._inspect_attrs(t, attr_map)

        if t not in VOID_ELEMENTS:
            self.stack.append((t, self.getpos()[0]))

        if t == "style":
            self._in_style = True
        elif t == "section" and attr_map.get("id"):
            self._current_section = attr_map["id"]
            self.section_text.setdefault(self._current_section, [])
            self.section_headings.setdefault(self._current_section, [])
        elif t == "p":
            classes = (attr_map.get("class") or "").split()
            if "status" in classes:
                self._capture_status = {
                    "section": self._current_section,
                    "classes": classes,
                    "text": [],
                }
            if "total" in classes and self._current_section == "tests":
                self._in_total_p = True
                self._total_buf = []
        elif t == "h3" and self._current_section is not None:
            self._in_h3 = True
            self._h3_buf = []
        elif t == "table" and "suite" in (attr_map.get("class") or "").split():
            self._in_suite_table = True
        elif t == "tbody" and self._in_suite_table:
            self._in_suite_tbody = True
        elif t == "tr" and self._in_suite_tbody:
            self._suite_row_is_sum = "sum" in (attr_map.get("class") or "").split()
            self._suite_row_cells = []
        elif t == "td" and self._in_suite_tbody:
            self._in_suite_td = True
            self._td_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in VOID_ELEMENTS:
            return
        if not self.stack or self.stack[-1][0] != t:
            top = self.stack[-1] if self.stack else None
            self.mismatches.append(f"line {self.getpos()[0]}: unexpected </{t}> (stack top: {top})")
        else:
            self.stack.pop()

        if t == "style":
            self._in_style = False
        elif t == "p":
            if self._capture_status is not None:
                self._capture_status["text"] = " ".join("".join(self._capture_status["text"]).split())
                self.status_badges.append(self._capture_status)
                self._capture_status = None
            if self._in_total_p:
                self.total_text = "".join(self._total_buf).strip()
                self._in_total_p = False
                self._total_buf = []
        elif t == "h3" and self._in_h3:
            if self._current_section is not None:
                self.section_headings[self._current_section].append(" ".join("".join(self._h3_buf).split()))
            self._in_h3 = False
            self._h3_buf = []
        elif t == "td" and self._in_suite_td:
            self._suite_row_cells.append(" ".join("".join(self._td_buf).split()))
            self._in_suite_td = False
            self._td_buf = []
        elif t == "tr" and self._in_suite_tbody:
            if len(self._suite_row_cells) == 2 and self._suite_row_cells[1].isdigit():
                self.suite_rows.append(
                    (self._suite_row_cells[0], int(self._suite_row_cells[1]), self._suite_row_is_sum)
                )
            self._suite_row_cells = []
            self._suite_row_is_sum = False
        elif t == "tbody" and self._in_suite_tbody:
            self._in_suite_tbody = False
        elif t == "table" and self._in_suite_table:
            self._in_suite_table = False
        elif t == "section":
            self._current_section = None

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.style_blocks.append(data)
        if self._current_section is not None:
            self.section_text[self._current_section].append(data)
        if self._capture_status is not None:
            self._capture_status["text"].append(data)
        if self._in_h3:
            self._h3_buf.append(data)
        if self._in_total_p:
            self._total_buf.append(data)
        if self._in_suite_td:
            self._td_buf.append(data)

    def _inspect_attrs(self, tag: str, attr_map: dict[str, str | None]) -> None:
        if tag in FORBIDDEN_EMBED_TAGS:
            self.embed_tags.append(f"<{tag} {attr_map!r}>")
        if tag == "a" and attr_map.get("href"):
            self.anchor_hrefs.add(attr_map["href"].strip())
        if tag == "meta" and (attr_map.get("http-equiv") or "").lower() == "content-security-policy":
            self.meta_csp.append(attr_map.get("content") or "")
        elif tag == "script" and attr_map.get("src"):
            self.external_resources.append(f"<script src={attr_map['src']!r}>")
        elif tag == "link":
            rel = (attr_map.get("rel") or "").lower()
            href = attr_map.get("href") or ""
            if "stylesheet" in rel or "preload" in rel or "preconnect" in rel or self._is_external(href):
                self.external_resources.append(f"<link rel={rel!r} href={href!r}>")
        elif tag in ("img", "iframe", "audio", "video", "source", "embed") and self._is_external(attr_map.get("src")):
            self.external_resources.append(f"<{tag} src={attr_map['src']!r}>")
        elif tag == "object" and self._is_external(attr_map.get("data")):
            self.external_resources.append(f"<object data={attr_map['data']!r}>")


class ShowcasePage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pages: list[dict] = []
        for label, path in SHOWCASE_FILES:
            with open(path, "r", encoding="utf-8") as fh:
                html = fh.read()
            parser = _ShowcaseParser()
            parser.feed(html)
            parser.close()
            cls.pages.append({
                "label": label,
                "path": path,
                "html": html,
                "lower": html.lower(),
                "parser": parser,
            })

    def test_exists_and_has_balanced_structure(self) -> None:
        for page in self.pages:
            with self.subTest(page=page["label"]):
                self.assertTrue(os.path.isfile(page["path"]))
                self.assertTrue(page["html"].lstrip().startswith("<!DOCTYPE html>"))
                self.assertEqual(page["parser"].mismatches, [],
                                 f"HTML tag mismatches in {page['label']}: {page['parser'].mismatches}")
                self.assertEqual(page["parser"].stack, [],
                                 f"Unclosed HTML tags in {page['label']}: {page['parser'].stack}")
        self.assertEqual(
            self.pages[0]["html"],
            self.pages[1]["html"],
            "docs/index.html and docs/showcase/index.html must remain byte-for-byte identical",
        )

    def test_loads_no_external_scripts_stylesheets_or_fonts(self) -> None:
        for page in self.pages:
            parser = page["parser"]
            low = page["lower"]
            with self.subTest(page=page["label"]):
                self.assertEqual(parser.external_resources, [],
                                 f"Unexpected external resources: {parser.external_resources}")
                self.assertEqual(parser.embed_tags, [],
                                 f"Forbidden embed/iframe/media tags found: {parser.embed_tags}")
                self.assertNotIn("youtube.com/embed", low, "YouTube embeds are forbidden; use plain watch links")
                self.assertNotIn("youtube-nocookie.com", low, "YouTube embeds are forbidden; use plain watch links")
                self.assertTrue(any("default-src 'none'" in csp for csp in parser.meta_csp),
                                "Expected a strict Content-Security-Policy with default-src 'none'")
                css = "\n".join(parser.style_blocks)
                self.assertIsNone(re.search(r"@import\b", css, re.IGNORECASE), "CSS must not use @import")
                self.assertIsNone(re.search(r"url\(\s*['\"]?(?:https?:)?//", css, re.IGNORECASE),
                                  "CSS must not load external URLs or web fonts")
                self.assertIsNone(re.search(r"@font-face\b", css, re.IGNORECASE),
                                  "CSS must not declare external @font-face rules")
                for url in REQUIRED_PLAIN_LINKS:
                    self.assertIn(url, parser.anchor_hrefs,
                                  f"Missing required plain <a href> link {url!r} in {page['label']}")

    def test_zero_stale_pre_cutover_phrases(self) -> None:
        stale = (
            "not yet on the live board",
            "waiting for cutover",
            "waiting for the owner's cutover",
            "not yet tried over tailscale",
            "built and tested, each on its own branch",
            "built and tested on its own branch",
            "rolls out in observe mode first",
        )
        for page in self.pages:
            with self.subTest(page=page["label"]):
                for phrase in stale:
                    self.assertNotIn(phrase, page["lower"], f"Stale pre-cutover phrase found: {phrase!r}")

    def test_zero_privacy_leaks(self) -> None:
        forbidden = (
            "/home/",
            "tailscale funnel",
            "funnel",
        )
        refuse = _external_refuse_words()
        for page in self.pages:
            low = page["lower"]
            with self.subTest(page=page["label"]):
                for token in forbidden:
                    self.assertNotIn(token, low, f"Forbidden privacy/security token found: {token!r}")
                self.assertIsNone(re.search(r"/home/[a-z0-9._-]+", low), "Hardcoded /home/<user> path found")
                for word in refuse:
                    self.assertNotIn(word, low, "Showcase matched an external refuse-list entry")

    def test_all_live_status_badges_present(self) -> None:
        expected_sections = ("gate", "write-gate", "deck", "cockpit", "pocket")
        for page in self.pages:
            parser = page["parser"]
            with self.subTest(page=page["label"]):
                by_section = {b["section"]: b for b in parser.status_badges}
                for sec in expected_sections:
                    self.assertIn(sec, by_section, f"Missing status badge in section #{sec}")
                    badge = by_section[sec]
                    self.assertIn("live", badge["classes"],
                                  f"Section #{sec} badge must have class 'status live': {badge}")
                    self.assertTrue(badge["text"].lower().startswith("live"),
                                    f"Section #{sec} badge text should lead with Live: {badge['text']!r}")

                non_live = [b for b in parser.status_badges if "live" not in b["classes"]]
                self.assertEqual(non_live, [], f"Non-live status badges remain: {non_live}")

                self.assertIn("observe mode", by_section["write-gate"]["text"].lower())
                self.assertIn("enforce", by_section["write-gate"]["text"].lower())
                self.assertIn("control board", by_section["deck"]["text"].lower())
                self.assertIn("32-inch", by_section["cockpit"]["text"].lower())
                self.assertIn("tailscale serve", by_section["pocket"]["text"].lower())
                self.assertIn("iphone", by_section["pocket"]["text"].lower())

    def test_status_section_reflects_live_today_and_next(self) -> None:
        for page in self.pages:
            parser = page["parser"]
            with self.subTest(page=page["label"]):
                self.assertIn("status", parser.section_headings)
                self.assertEqual(parser.section_headings["status"], ["Live today", "Next"])
                status_text = " ".join("".join(parser.section_text["status"]).split()).lower()
                for needle in (
                    "write gate in observe mode",
                    "queue deck engine",
                    "control hub v2 cockpit",
                    "nyxus pocket",
                    "tailscale serve",
                    "iphone",
                    "enforce",
                    "autostart",
                ):
                    self.assertIn(needle, status_text, f"Expected {needle!r} in #status section")

                # The rows add up to the total shown. The rows themselves are checked against the code further down.
                data_rows = [(name, count) for name, count, is_sum in parser.suite_rows if not is_sum]
                sum_rows = [count for _, count, is_sum in parser.suite_rows if is_sum]
                self.assertEqual(len(sum_rows), 1, "Expected exactly one summary total row in #tests table")
                computed_total = sum(count for _, count in data_rows)
                self.assertEqual(sum_rows[0], computed_total)
                self.assertEqual(parser.total_text, str(computed_total))
                self.assertTrue(
                    any("public hygiene" in name.lower() for name, _ in data_rows),
                    f"Expected a 'Public hygiene' row in {data_rows}",
                )

    def test_quick_start_is_the_one_command_drop_in_install(self) -> None:
        with open(ROOT_SHOWCASE, "rb") as a, open(SHOWCASE, "rb") as b:
            self.assertEqual(a.read(), b.read(), "the two showcase pages must be byte-identical")
        for page in self.pages:
            parser = page["parser"]
            with self.subTest(page=page["label"]):
                self.assertIn("get", parser.section_text)
                get_text = " ".join("".join(parser.section_text["get"]).split())
                for needle in (
                    "git clone https://github.com/Joeythekidd/Nyxus-Control-Hub cd Nyxus-Control-Hub",
                    "./install.sh",
                    "cd /path/to/your/repo && nyx-hub-init nyxus-board-32 --here",
                    "no sudo, no network",
                    "--uninstall",
                ):
                    self.assertIn(needle, get_text, f"#get is missing {needle!r}")
                self.assertNotIn("bin/nyxus-board-32 --here", get_text,
                                 "the Quick Start should use the installed command, not the checkout path")
                self.assertTrue(os.access(os.path.join(ROOT, "install.sh"), os.X_OK), "install.sh must be executable")
                self.assertTrue(os.access(os.path.join(ROOT, "bin", "nyx-hub-init"), os.X_OK),
                                "bin/nyx-hub-init must be executable")


# ── v2.2: the page and the README against the code they describe ─────

PAGE_HOSTS = frozenset({"github.com", "joeythekidd.github.io", "youtu.be", "www.youtube.com", "www.w3.org"})
TRACKERS_AND_CDNS = (
    "googletagmanager", "google-analytics", "gtag(", "googleapis", "gstatic", "doubleclick", "connect.facebook",
    "hotjar", "mixpanel", "segment.io", "segment.com", "amplitude", "plausible", "umami", "matomo", "posthog",
    "sentry", "clarity.ms", "cloudflareinsights", "newrelic", "datadog", "jsdelivr", "unpkg", "cdnjs",
    "esm.sh", "skypack", "bootstrapcdn", "fontawesome", "typekit", "://cdn.",
)
# Anything a script could use to call out, keep something, or run text as code.
FORBIDDEN_JS = (
    r"\bfetch\s*\(", r"\bXMLHttpRequest\b", r"\bWebSocket\b", r"\bEventSource\b", r"\bsendBeacon\b",
    r"\bWebTransport\b", r"\bRTCPeerConnection\b", r"\bimportScripts\b", r"\bimport\s*\(", r"\bnew\s+Image\b",
    r"\b(?:Shared)?Worker\s*\(", r"\bserviceWorker\b", r"\blocalStorage\b", r"\bsessionStorage\b", r"\bindexedDB\b",
    r"\bdocument\.cookie\b", r"\bgeolocation\b", r"\beval\s*\(", r"\bnew\s+Function\b", r"\bdocument\.write\b",
)
SCREENS = {"tv32": (1920, 1080), "laptop": (1920, 1200), "4k": (3840, 2160)}     # what the page and README name
COVER = 0.94                                                                     # the launcher's default --cover
CLONE_URL = "https://github.com/Joeythekidd/Nyxus-Control-Hub"
SHOWCASE_URL = "https://joeythekidd.github.io/Nyxus-Control-Hub/"


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _squash(text: str) -> str:
    return " ".join(text.split())


class _Node:
    """One element. `kids` holds elements and plain strings, in order."""

    __slots__ = ("tag", "attrs", "kids", "parent", "line")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "_Node | None", line: int) -> None:
        self.tag, self.attrs, self.parent, self.line = tag, attrs, parent, line
        self.kids: list = []

    def walk(self):
        yield self
        for kid in self.kids:
            if isinstance(kid, _Node):
                yield from kid.walk()

    def text(self) -> str:
        return "".join(k if isinstance(k, str) else k.text() for k in self.kids)

    @property
    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def all(self, tag: str | None = None, cls: str | None = None, attr: str | None = None) -> list["_Node"]:
        return [n for n in self.walk() if n is not self and (tag is None or n.tag == tag)
                and (cls is None or cls in n.classes) and (attr is None or attr in n.attrs)]

    def above(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent

    def __str__(self) -> str:
        return f"line {self.line}: <{self.tag} {self.attrs}>"


class _Tree(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.root = self.cur = _Node("", {}, None, 0)
        self.feed(html)
        self.close()
        self.ids = {n.attrs["id"]: n for n in self.root.walk() if "id" in n.attrs}

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, {k: v or "" for k, v in attrs}, self.cur, self.getpos()[0])
        self.cur.kids.append(node)
        if tag not in VOID_ELEMENTS:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(_Node(tag, {k: v or "" for k, v in attrs}, self.cur, self.getpos()[0]))

    def handle_endtag(self, tag):
        if tag not in VOID_ELEMENTS and self.cur.parent is not None:
            self.cur = self.cur.parent

    def handle_data(self, data):
        self.cur.kids.append(data)


@functools.lru_cache(maxsize=1)
def _page() -> tuple[str, _Tree]:
    html = _read("docs", "index.html")
    return html, _Tree(html)


def _page_js(tree: _Tree) -> str:
    return "\n".join(s.text() for s in tree.root.all("script") if s.attrs.get("type", "") != "application/json")


# ── what the programs really accept ──────────────────────────────────

def _board_cli() -> dict[tuple[str, ...], set[str]]:
    """nyx-board's own parser, as {(): options, ("ticket",): ..., ("ticket", "submit-build"): ...}."""
    src = os.path.join(ROOT, "engine", "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from nyxus_board.cli import _build_parser
    table: dict[tuple[str, ...], set[str]] = {}

    def walk(parser: argparse.ArgumentParser, path: tuple[str, ...], inherited: set[str]) -> None:
        table[path] = inherited | {o for a in parser._actions for o in a.option_strings}
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, sub in action.choices.items():
                    walk(sub, (*path, name), table[path])

    walk(_build_parser(), (), set())
    return table


def _quoted_flags(*paths: str) -> set[str]:
    return {f for p in paths for f in re.findall(r"""["'](--[a-z][a-z0-9-]*)=?["']""", _read(p))}


def _case_flags(*paths: str) -> set[str]:
    return {f for p in paths for f in re.findall(r"(--[a-z][a-z0-9-]*)(?==?\*?[|)])", _read(p))}


@functools.lru_cache(maxsize=1)
def _programs() -> dict[str, object]:
    hub = ("bin/nyxus-board-32", *(f"nyxus_board32/{n}" for n in
                                   ("launcher.py", "app.py", "pocket.py", "notify.py", "usage.py", "library.py")))
    return {
        "nyx-board": _board_cli(),
        "nyxus-board-32": _quoted_flags(*hub) | {"--help"},
        "nyxus-pocket": _quoted_flags("nyxus_board32/pocket.py") | {"--help"},
        "nyxus-wake": _quoted_flags("nyxus_board32/wake.py") | {"--help"},
        "nyx-hub-init": _quoted_flags("bin/nyx-hub-init") | {"--help"},
        "nyx-board-wait": _quoted_flags("engine/bin/nyx-board-wait") | {"--help"},
        "nyx-board-mcp": set(),
        "install.sh": _case_flags("install.sh") | {"--help"},
        "install-pocket-service.sh": _case_flags("scripts/install-pocket-service.sh"),
        "owner-setup-projects-vault.sh": _case_flags("scripts/owner-setup-projects-vault.sh"),
        "nyxus-root-run": _case_flags("bin/nyxus-root-run"),
    }


def _commands(text: str) -> list[tuple[str, list[str], str]]:
    """(program, arguments, line) for each of our own programs in a piece of shell text."""
    found = []
    for line in text.splitlines():
        shown = re.split(r"\s{2,}|\s#", line.strip().removeprefix("$ "))[0]         # what follows is a comment column
        for piece in re.split(r"&&|\|\||[|;]", shown):
            words = piece.split()
            if words and os.path.basename(words[0]) in _programs():
                found.append((os.path.basename(words[0]), words[1:], line.strip()))
    return found


def _command_problem(program: str, args: list[str]) -> str | None:
    known = _programs()[program]
    if isinstance(known, dict):
        path: tuple[str, ...] = ()
        for word in args:
            if (*path, word) in known:
                path = (*path, word)
            elif not path and not word.startswith("-") and word[:1].isalpha():
                return f"{program} has no command {word!r}"
        known = known[path]
    flags = [re.split(r"[=|\]]", a.lstrip("["))[0] for a in args if a.lstrip("[").startswith("--") and len(a) > 2]
    bad = [f for f in flags if f not in known]
    return f"{program} does not know {bad}" if bad else None


def _all_flags() -> set[str]:
    out: set[str] = set()
    for known in _programs().values():
        out |= set().union(*known.values()) if isinstance(known, dict) else known
    # Documented flags of the other programs in the repository.
    out |= _quoted_flags("bin/nyxus-agent-jail", "tests/preview_scene.py", *(f"nyxus_board32/{n}" for n in os.listdir(os.path.join(ROOT, "nyxus_board32"))
                                                   if n.endswith(".py")))
    return out


@functools.lru_cache(maxsize=1)
def _code_text() -> str:
    """Every program file in the repository except the tests, for 'does this name exist at all'."""
    chunks = [_read("install.sh")]
    for top in ("bin", "nyxus_board32", "scripts", "engine/bin", "engine/src", "engine/contrib"):
        for folder, _dirs, names in os.walk(os.path.join(ROOT, top)):
            for name in names:
                if not name.endswith((".pyc", ".png")):
                    with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as fh:
                        chunks.append(fh.read())
    return "\n".join(chunks)


# ── what the display profiles really do ──────────────────────────────

@contextlib.contextmanager
def _contrast_mode(mode: str):
    before = "crisp" if T.CRISP else "standard"
    T.set_contrast(mode)
    try:
        yield
    finally:
        T.set_contrast(before)


def _profile_facts(profile: str) -> dict:
    w, h = SCREENS[profile]
    inner_w, inner_h = int(w * COVER), int(h * COVER)
    pt = T.profile_font(profile, inner_w, inner_h, h, 1.0)
    cols, rows = T.grid(pt, inner_w, inner_h, 1.0, profile != "laptop")
    options, mode = T.ghostty_options(profile, pt, 1.0), T.profile_contrast(profile)
    with _contrast_mode(mode):
        ratios = {name: f"{T.contrast(getattr(T, name), T.GLASS_HI):.1f}:1" for name in ("EDGE_HI", "MUTED", "FAINT")}
    return {"pt": pt, "cols": cols, "rows": rows, "medium": options.get("font-style") == "Medium",
            "contrast": mode, "ratios": ratios}


def _lowest_crisp_text() -> float:
    with _contrast_mode("crisp"):
        inks = ("WHITE", "INK", "MUTED", "FAINT", "BRIGHT", "ROSE", "RED", "EMERALD", "AMBER", "GREEN", "MAGENTA")
        surfaces = ("OBSIDIAN", "GLASS", "GLASS_HI", "GLASS_LO", "SHEET_BG", "ACTIVE_BG", "SEL_BG", "TRACK")
        return min(T.contrast(getattr(T, i), getattr(T, s)) for i in inks for s in surfaces)


def _test_count(rel: str) -> int:
    """Test methods in a file, read from its source."""
    tree = ast.parse(_read(*rel.split("/")))
    return sum(isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test")
               for node in tree.body if isinstance(node, ast.ClassDef) for item in node.body)


class PageMarkup(unittest.TestCase):
    def setUp(self) -> None:
        self.html, self.tree = _page()
        self.root = self.tree.root

    def test_ids_are_unique_and_every_reference_resolves(self) -> None:
        ids = [n.attrs["id"] for n in self.root.walk() if "id" in n.attrs]
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [], "duplicate ids")
        for node in self.root.walk():
            targets = [t for a in ("aria-controls", "aria-labelledby", "aria-describedby", "for")
                       for t in node.attrs.get(a, "").split()]
            if node.tag == "a" and node.attrs.get("href", "").startswith("#"):
                targets.append(node.attrs["href"][1:])
            for target in targets:
                self.assertIn(target, self.tree.ids, f"{node} points at nothing")

    def test_the_scripts_only_look_up_ids_that_exist(self) -> None:
        wanted = set(re.findall(r"getElementById\('([^']+)'\)", _page_js(self.tree)))
        self.assertGreater(len(wanted), 5)
        self.assertEqual(sorted(wanted - set(self.tree.ids)), [])

    def test_controls_pictures_and_tables_have_names(self) -> None:
        hidden = lambda n: any(p.attrs.get("aria-hidden") == "true" for p in (n, *n.above()))   # noqa: E731
        for node in self.root.walk():
            a = node.attrs
            if node.tag == "button":
                self.assertEqual(a.get("type"), "button", str(node))
                self.assertTrue(node.text().strip() or a.get("aria-label"), f"{node} has no name")
            elif node.tag == "img":
                self.assertTrue(a.get("alt", "").strip(), f"{node} has no alt text")
                self.assertTrue(a.get("width", "").isdigit() and a.get("height", "").isdigit(), f"{node} will jump")
            elif node.tag in ("canvas", "svg"):
                named = a.get("role") == "img" and (a.get("aria-label") or a.get("aria-labelledby"))
                self.assertTrue(named or hidden(node), f"{node} has no name")
            elif node.tag == "th":
                self.assertIn(a.get("scope"), ("col", "row"), str(node))
            elif node.tag == "a" and a.get("target") == "_blank":
                self.assertIn("noopener", a.get("rel", ""), str(node))

    def test_document_head_and_heading_order(self) -> None:
        html = self.root.all("html")[0]
        self.assertEqual(html.attrs.get("lang"), "en")
        self.assertTrue(self.root.all("title")[0].text().strip())
        metas = {n.attrs.get("name"): n.attrs.get("content", "") for n in self.root.all("meta")}
        self.assertIn("width=device-width", metas.get("viewport", ""))
        self.assertTrue(metas.get("description", "").strip())
        levels = [(int(n.tag[1]), n) for n in self.root.walk() if re.fullmatch(r"h[1-6]", n.tag)]
        self.assertEqual(sum(level == 1 for level, _ in levels), 1, "one h1")
        for (before, _), (level, node) in zip(levels, levels[1:]):
            self.assertLessEqual(level, before + 1, f"{node} skips a heading level")

    def test_reduced_motion_and_the_phone_layout_are_there(self) -> None:
        css = "\n".join(s.text() for s in self.root.all("style"))
        self.assertIn("prefers-reduced-motion", css)
        self.assertRegex(css, r"@media[^{]*max-width:\s*640px")


class PageLoadsNothing(unittest.TestCase):
    def setUp(self) -> None:
        self.html, self.tree = _page()

    def test_the_content_policy_allows_no_address_at_all(self) -> None:
        policies = [n.attrs.get("content", "") for n in self.tree.root.all("meta")
                    if n.attrs.get("http-equiv", "").lower() == "content-security-policy"]
        self.assertEqual(len(policies), 1)
        rules = {p.split()[0]: p.split()[1:] for p in policies[0].split(";") if p.strip()}
        self.assertEqual(rules.pop("default-src"), ["'none'"])
        for name, sources in rules.items():
            self.assertIn(name, {"img-src", "style-src", "script-src", "base-uri", "form-action"})
            self.assertLessEqual(set(sources), {"'none'", "data:", "'unsafe-inline'"}, name)

    def test_scripts_cannot_call_out_store_or_evaluate(self) -> None:
        source = _page_js(self.tree)
        self.assertGreater(len(source), 2000, "the page lost its script")
        for pattern in FORBIDDEN_JS:
            self.assertIsNone(re.search(pattern, source), f"the page script uses {pattern}")

    def test_every_address_is_a_link_to_a_known_host(self) -> None:
        hosts = {h.lower() for h in re.findall(r"(?:https?:)?//([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)", self.html)}
        self.assertEqual(sorted(hosts - PAGE_HOSTS), [], "an address nobody approved")
        for node in self.tree.root.walk():
            for name in ("src", "srcset", "poster", "action", "formaction", "ping", "background", "xlink:href"):
                self.assertFalse(node.attrs.get(name, "data:").strip() and not node.attrs.get(name, "data:").startswith("data:"),
                                 f"{node} loads {node.attrs.get(name)!r}")
            for name in node.attrs:
                self.assertFalse(name.startswith("on"), f"{node} carries an inline {name} handler")

    def test_no_tracker_or_cdn_is_named(self) -> None:
        for name, text in (("docs/index.html", self.html), ("README.md", _read("README.md"))):
            for word in TRACKERS_AND_CDNS:
                self.assertNotIn(word, text.lower(), f"{name} names {word}")

    def test_the_page_stays_light(self) -> None:
        raw = self.html.encode()
        self.assertLess(len(raw), 400_000)
        self.assertLess(len(zlib.compress(raw, 6)), 150_000, "too heavy for a phone")

    @unittest.skipUnless(shutil.which("node"), "node is not installed, so the page's JavaScript was not compiled")
    def test_inline_javascript_compiles(self) -> None:
        done = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "check_inline_js.py")],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class V22Sections(unittest.TestCase):
    def setUp(self) -> None:
        self.html, self.tree = _page()
        self.ids = self.tree.ids

    def test_every_v22_section_is_there_and_linked(self) -> None:
        for name in ("sharpness", "pocket-rich", "rich-diff", "rich-proposal", "rich-spark", "get", "quickstart", "platforms"):
            self.assertIn(name, self.ids)
            self.assertGreater(len(_squash(self.ids[name].text())), 80, f"#{name} is empty")
        nav = {a.attrs.get("href") for n in self.tree.root.all("nav") for a in n.all("a")}
        self.assertLessEqual({"#sharpness", "#pocket", "#tests", "#get"}, nav)

    def test_sharpness_toggle_starts_on_the_tv_and_says_what_changed(self) -> None:
        buttons = {b.attrs["data-profile"]: b for b in self.tree.root.all("button", attr="data-profile")}
        self.assertEqual([_squash(b.text()) for b in buttons.values()], ['TV 32"', "Laptop", "4K HiDPI"])
        self.assertEqual(tuple(buttons), T.PROFILES)
        self.assertEqual([k for k, b in buttons.items() if b.attrs.get("aria-pressed") == "true"], ["tv32"])
        self.assertEqual(self.ids["profile-stage"].attrs.get("data-active"), "tv32")
        self.assertIn(self.ids["profile-announce"].attrs.get("aria-live"), ("polite", "assertive"))

    def test_the_diff_is_highlighted_and_counts_itself(self) -> None:
        diff = self.ids["rich-diff"]
        added, removed = diff.all(cls="rx-ins"), diff.all(cls="rx-del")
        self.assertTrue(added and removed, "a diff needs lines both added and taken out")
        for kind in ("rx-k", "rx-n", "rx-hunk", "rx-path"):
            self.assertTrue(diff.all(cls=kind), f"no {kind} in the sample diff")

    def test_the_proposal_card_offers_a_decision_and_the_curves_are_drawn(self) -> None:
        card = {b.attrs["data-decision"]: _squash(b.text()) for b in self.ids["pocket-rich"].all("button", attr="data-decision")}
        self.assertEqual(list(card), ["approve", "defer", "dismiss"])
        self.assertTrue(card["approve"].startswith("Approve") and card["defer"].startswith("Defer"), card)
        curves = [s for s in self.ids["rich-spark"].all("svg") if "rx-spark" in s.classes]
        self.assertGreaterEqual(len(curves), 5)
        for svg in curves:
            shape = [n for n in svg.walk() if n.tag in ("path", "polyline")]
            self.assertTrue(shape and all(re.search(r"\d", n.attrs.get("d", "") + n.attrs.get("points", "")) for n in shape))

    def test_every_command_block_can_be_copied(self) -> None:
        for box in self.ids["get"].all(cls="cmd-box"):
            self.assertEqual(len(box.all("button", cls="copy-btn")), 1, str(box))
            self.assertEqual(len(box.all("pre")), 1, str(box))
        self.assertIn("copy-quickstart", self.ids)


class PageMatchesTheCode(unittest.TestCase):
    def setUp(self) -> None:
        self.html, self.tree = _page()
        self.ids = self.tree.ids

    def test_profile_table_comes_from_the_theme_module(self) -> None:
        rows = {}
        for tr in self.ids["profile-spec"].all("tr"):
            head = tr.all("th", attr="scope")
            cells = {td.attrs["data-col"]: _squash(td.text()) for td in tr.all("td", attr="data-col")}
            if cells:
                rows[_squash(head[0].text())] = cells
        for name in T.PROFILES:
            fact = _profile_facts(name)
            with self.subTest(profile=name):
                self.assertEqual(rows["Font"][name], f"{fact['pt']:g} pt" + (" Medium" if fact["medium"] else ""))
                self.assertEqual(rows["Grid"][name], f"{fact['cols']} × {fact['rows']}")
                self.assertEqual(rows["Contrast"][name], fact["contrast"])
                self.assertEqual(rows["Border on glass"][name], fact["ratios"]["EDGE_HI"])
                self.assertEqual(rows["Labels on glass"][name], fact["ratios"]["MUTED"])
                self.assertEqual(rows["Faintest text"][name], fact["ratios"]["FAINT"])

    def test_the_contrast_promise_holds(self) -> None:
        lowest = _lowest_crisp_text()
        for name, text in (("docs/index.html", self.html), ("README.md", _read("README.md"))):
            promised = [float(n) for n in re.findall(r"(\d+\.\d+):1(?:\s+contrast)?\s+or\s+better", text)]
            self.assertTrue(promised, f"{name} no longer says how much contrast crisp text has")
            self.assertLessEqual(max(promised), round(lowest, 2), f"{name} promises more than {lowest:.2f}:1")
        self.assertGreaterEqual(lowest, T.AA_TEXT)

    def test_the_preview_draws_real_frames(self) -> None:
        frames = json.loads(self.ids["profile-frames"].text())
        self.assertEqual(tuple(frames), T.PROFILES)
        for name, f in frames.items():
            fact = _profile_facts(name)
            with self.subTest(profile=name):
                self.assertEqual((f["pt"], f["cols"], f["rows"]), (fact["pt"], fact["cols"], fact["rows"]))
                self.assertEqual((f["contrast"], f["weight"]), (fact["contrast"], 500 if fact["medium"] else 400))
                self.assertEqual((len(f["text"]), len(f["runs"])), (f["rows"], f["rows"]))
                self.assertTrue(all(re.fullmatch(r"[0-9a-f]{6}", c) for c in f["colors"]))
                self.assertTrue(all(max(s[:2]) < len(f["colors"]) for s in f["styles"]))
                poor = set()
                for line, runs in zip(f["text"], f["runs"]):
                    self.assertLessEqual(len(line), f["cols"])
                    self.assertEqual(sum(runs[::2]), f["cols"])
                    self.assertLess(max(runs[1::2]), len(f["styles"]))
                    x = 0
                    for count, style in zip(runs[::2], runs[1::2]):
                        fg, bg = (int(f["colors"][i], 16) for i in f["styles"][style][:2])
                        if any(c.isalnum() for c in line[x:x + count]) and T.contrast(fg, bg) < T.AA_TEXT:
                            poor.add(line[x:x + count].strip())
                        x += count
                self.assertEqual(bool(poor), fact["contrast"] != "crisp", sorted(poor)[:5])

    def test_the_enlarged_captures_have_the_cell_size_they_claim(self) -> None:
        frames = json.loads(self.ids["profile-frames"].text())
        figures = {n.attrs["data-loupe"]: n for n in self.tree.root.all("figure", attr="data-loupe")}
        self.assertEqual(sorted(figures), sorted(T.PROFILES))
        for name, figure in figures.items():
            kind, data = figure.all("img")[0].attrs["src"].split(",", 1)
            raw = base64.b64decode(data, validate=True)
            self.assertEqual((kind, raw[:8]), ("data:image/png;base64", b"\x89PNG\r\n\x1a\n"))
            cell_w, cell_h = frames[name]["cell"]
            self.assertEqual(struct.unpack(">II", raw[16:24]), (26 * cell_w, 6 * cell_h), f"{name}: 26 × 6 cells")

    def test_pocket_cards_use_the_real_markup_and_commands(self) -> None:
        styled = set(re.findall(r"\brx-[a-z0-9]+", _read("nyxus_board32", "pocket_rich.py")))
        used = {c for n in self.ids["pocket-rich"].walk() for c in n.classes if c.startswith("rx-")}
        self.assertGreater(len(used), 12)
        self.assertEqual(sorted(c for c in used if re.match(r"rx-[a-z0-9]+", c)[0] not in styled), [])
        real = [c["command"] for c in pocket_rich.decision_commands("PRP-0129", "OPEN")]
        shown = list(dict.fromkeys(n.attrs["data-copy-text"] for n in self.tree.root.all(attr="data-copy-text")))
        self.assertEqual(shown, real)
        self.assertIn(_squash(self.ids["decision-cmd"].text()), real)

    def test_the_phone_never_decides_and_the_page_says_so(self) -> None:
        self.assertIn("the board takes the decision only at the Owner's own terminal", _squash(self.ids["pocket"].text()))
        self.assertEqual(self.tree.root.all("form"), [], "nothing on this page is sent anywhere")

    def test_pocket_preview_has_the_five_tabs(self) -> None:
        tabs = [b.attrs["data-pocket-tab"] for b in self.tree.root.all("button", attr="data-pocket-tab")]
        self.assertEqual(tabs, ["now", "agents", "messages", "queue", "proposals"])
        views = {n.attrs["data-pview"] for n in self.tree.root.all(attr="data-pview")}
        self.assertLessEqual(set(tabs) | {"diff"}, views)

    def test_quick_start_steps_run_in_order_and_match_the_readme(self) -> None:
        blocks = [_squash(p.text()) for p in self.ids["quickstart"].all("pre")]
        self.assertEqual(blocks, [f"git clone {CLONE_URL} cd Nyxus-Control-Hub", "./install.sh",
                                  "cd /path/to/your/repo && nyx-hub-init nyxus-board-32 --here"])
        readme = _read("README.md").split("## 60-Second Quick Start", 1)[1]
        self.assertEqual(_squash(re.search(r"```bash\n(.*?)```", readme, re.S)[1]), " ".join(blocks))

    def test_platforms_match_the_workflow_and_the_owner_check(self) -> None:
        text, workflow = _squash(self.ids["platforms"].text()), _read(".github", "workflows", "ci.yml")
        self.assertIn("os: [ubuntu-latest, macos-latest]", workflow)
        pythons = re.findall(r'"(3\.\d+)"', re.search(r"python: \[(.*?)\]", workflow)[1])
        for word in ("Linux", "macOS", "Ubuntu", "GitHub Actions", *pythons):
            self.assertIn(word, text)
        protocol = _read("engine", "src", "nyxus_board", "protocol.py")
        for option in ("SO_PEERCRED", "LOCAL_PEERCRED", "LOCAL_PEERPID"):
            self.assertIn(option, text)
            self.assertIn(option, protocol)

    def test_commands_on_the_page_are_real(self) -> None:
        text = "\n".join([n.text() for n in self.tree.root.walk() if n.tag == "code"]
                         + [n.attrs["data-copy-text"] for n in self.tree.root.all(attr="data-copy-text")]
                         + ["nyxus-board-32 --dpi-profile " + p for p in T.PROFILES])
        found = _commands(text)
        self.assertGreater(len(found), 8)
        self.assertEqual([(line, why) for program, args, line in found if (why := _command_problem(program, args))], [])
        self.assertEqual(_squash(self.ids["profile-cmd"].text()), "nyxus-board-32 --dpi-profile tv32")
        alone = {t.split()[0] for n in self.tree.root.all("code") if (t := _squash(n.text())).startswith("--")}
        self.assertGreater(len(alone), 5)
        self.assertEqual(sorted(alone - _all_flags() - {"--no-verify"}), [], "flags nothing here takes (--no-verify is git's)")

    def test_suite_table_never_claims_more_than_the_code_has(self) -> None:
        listed: list[str] = []
        total = 0
        for tr in self.ids["tests"].all("tr", attr="data-suite"):
            files, claimed = tr.attrs["data-suite"].split(), int(tr.all("td")[-1].text())
            self.assertTrue(files, str(tr))
            self.assertLessEqual(claimed, sum(_test_count(f) for f in files), f"{files} hold fewer tests than the page says")
            listed += files
            total += claimed
        self.assertEqual(len(listed), len(set(listed)), "a suite is counted twice")
        self.assertEqual(int(self.ids["tests"].all("p", cls="total")[0].text()), total)
        self.assertEqual(int(self.ids["tests"].all("tr", cls="sum")[0].all("td")[-1].text()), total)


class ReadmeMatchesTheCode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.readme = _read("README.md")
        cls.blocks = re.findall(r"^```[a-z]*\n(.*?)^```", cls.readme, re.S | re.M)
        cls.prose = re.sub(r"^```[a-z]*\n.*?^```", "", cls.readme, flags=re.S | re.M)
        cls.spans = [_squash(s) for s in re.findall(r"`([^`]+)`", cls.prose)]

    def test_highlights_of_v22_are_all_there(self) -> None:
        text = _squash(self.readme)
        for needle in (SHOWCASE_URL, CLONE_URL, "zero `sudo`", "./install.sh", "nyx-hub-init", "--dpi-profile",
                       "auto|tv32|laptop|4k", "--sharp", "32-inch", "4K", "gapless 2-pixel borders", "4.7:1", "WCAG",
                       "SO_PEERCRED", "LOCAL_PEERCRED", "LOCAL_PEERPID", "macOS", "Ubuntu", "GitHub Actions",
                       "Nyxus Pocket", "highlighted commit diffs", "proposal cards", "inline SVG", "Zero telemetry",
                       "independent verifier", "merge guard", "--no-ff", "hard path locks"):
            self.assertIn(needle, text)

    def test_every_command_is_real(self) -> None:
        found = _commands("\n".join(self.blocks + self.spans))
        self.assertGreater(len(found), 25)
        self.assertLessEqual({"nyx-board", "nyxus-board-32", "nyx-hub-init", "install.sh", "nyxus-pocket"}, {p for p, _, _ in found})
        self.assertEqual([(line, why) for program, args, line in found if (why := _command_problem(program, args))], [])

    def test_every_flag_named_alone_is_real(self) -> None:
        flags = {w.split("=")[0] for s in self.spans if s.startswith("--") for w in s.split()[:1]}
        self.assertGreater(len(flags), 15)
        self.assertEqual(sorted(flags - _all_flags()), [])

    def test_every_setting_file_and_link_exists(self) -> None:
        code = _code_text()
        names = set(re.findall(r"\bNYXUS?_[A-Z0-9_]+\b", self.readme))
        self.assertGreater(len(names), 5)
        self.assertEqual(sorted(n for n in names if n not in code), [], "settings no program reads")
        for link in re.findall(r"\]\((?!https?://|#)([^)#\s]+)", self.readme):
            self.assertTrue(os.path.exists(os.path.join(ROOT, link)), f"README links to {link}")
        words = {w.strip("(),.;:") for t in self.blocks + self.spans for w in t.split()}
        checked = 0
        for word in sorted(words):
            if re.fullmatch(r"(?:docs|scripts|tests|bin|engine|nyxus_board32|scenes)/[\w./-]*[\w]", word):
                places = (os.path.join(ROOT, word), os.path.join(ROOT, "nyxus_board32", word))
                own_scene = word.startswith("scenes/") and not os.path.exists(places[1])
                self.assertTrue(own_scene and "my" in word or any(os.path.exists(p) for p in places), f"README names {word}")
                checked += 1
        self.assertGreater(checked, 12)

    def test_code_layout_lists_every_module(self) -> None:
        layout = next(b for b in self.blocks if "launcher.py" in b and "canvas.py" in b)
        for name in sorted(os.listdir(os.path.join(ROOT, "nyxus_board32"))):
            if name.endswith(".py") and not name.startswith("__"):
                self.assertRegex(layout, rf"(?<![\w.]){re.escape(name)}\b", "the README's layout list misses a module")

    def test_scene_table_is_the_number_key_order(self) -> None:
        folder = os.path.join(ROOT, "nyxus_board32", "scenes")
        order = sorted((int(m[1]), f"scenes/{n}") for n in os.listdir(folder) if n.endswith(".py") and n != "__init__.py"
                       if (m := re.search(r"^\s+order\s*=\s*(\d+)", _read("nyxus_board32", "scenes", n), re.M)))
        table = re.findall(r"^\| (\d) \| `(scenes/\w+\.py)` \|", self.readme, re.M)
        self.assertEqual(table, [(str(i), name) for i, (_, name) in enumerate(order, 1)])
        lowest, highest = order[0][0], order[-1][0]
        self.assertIn(f"built-ins are {lowest}-{highest}", self.readme)

    def test_profile_table_comes_from_the_theme_module(self) -> None:
        for name in T.PROFILES:
            fact = _profile_facts(name)
            row = re.search(rf"^\| `{name}` \|(.*)\|$", self.readme, re.M)
            self.assertIsNotNone(row, f"no {name} row")
            cells = [c.strip() for c in row[1].split("|")]
            self.assertEqual(cells[1], f"{fact['pt']:g} pt" + (" Medium" if fact["medium"] else ""))
            self.assertEqual((cells[2], cells[4]), (f"{fact['cols']} × {fact['rows']}", fact["contrast"]))

    def test_nothing_stale_or_private(self) -> None:
        low = self.readme.lower()
        for phrase in ("feat/cockpit-v2", "four ship with", "four built-in", "10-40", "160 × 39", "four tabs", "/home/",
                       "/users/", "funnel", "not switched on"):
            self.assertNotIn(phrase, low)
        for word in _external_refuse_words():
            self.assertNotIn(word, low, "the README matched an external refuse-list entry")

    def test_pocket_serves_the_rich_views_the_readme_describes(self) -> None:
        source = _read("nyxus_board32", "pocket.py")
        if not re.search(r"^from \. import .*\bpocket_rich\b", source, re.M):
            self.skipTest("pocket.py in this checkout does not serve pocket_rich yet, so the README's five tabs, "
                          "Diff buttons and curves were not checked against it")
        self.assertIn("Five tabs", self.readme)
        tabs = re.search(r"h\('nav', \{\}, \[(.*?)\]\.map", source, re.S)
        self.assertIsNotNone(tabs, "Pocket's tab list has moved")
        self.assertEqual(re.findall(r"\['\w+', '(\w+)'", tabs[1]), ["Now", "Agents", "Messages", "Queue", "Proposals"])
        for piece in ("/fragment/sparklines", "/fragment/proposals", "NyxRich.diff(", "diffBtn("):
            self.assertIn(piece, source)


# ── the page in a real browser ───────────────────────────────────────

def _browser_path() -> str | None:
    """A browser at its system path. PATH is not searched: a wrapper there may open your own profile."""
    for path in (os.environ.get("NYXUS_TEST_BROWSER"), "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
                 "/usr/bin/chromium", "/usr/bin/chromium-browser",
                 "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium"):
        if path and os.access(path, os.X_OK):
            return path
    return None


class _Browser:
    """A headless browser with a throwaway profile, driven over a pipe: no port is opened."""

    # The browser reads commands on fd 3 and answers on fd 4.
    EXEC = "import os, sys; os.dup2(int(sys.argv[1]), 3); os.dup2(int(sys.argv[2]), 4); os.execv(sys.argv[3], sys.argv[3:])"

    def __init__(self, path: str) -> None:
        self.profile = tempfile.mkdtemp(prefix="nyxus-showcase-")
        self.errors: list[str] = []
        self.requests: list[str] = []
        self.count, self.buffer, self.session = 0, b"", None
        pipes = [*os.pipe(), *os.pipe()]
        high = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 20) for fd in pipes]      # clear of 3 and 4 in the child
        for fd in pipes:
            os.close(fd)
        theirs_in, self.out, self.inp, theirs_out = high
        flags = ["--headless=new", "--remote-debugging-pipe", f"--user-data-dir={self.profile}", "--no-first-run",
                 "--no-default-browser-check", "--disable-background-networking", "--disable-component-update",
                 "--disable-sync", "--disable-extensions", "--disable-gpu", "--mute-audio", "--hide-scrollbars"]
        if os.geteuid() == 0:
            flags.append("--no-sandbox")
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-c", self.EXEC, str(theirs_in), str(theirs_out), path, *flags, "about:blank"],
                pass_fds=(theirs_in, theirs_out), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
        finally:
            os.close(theirs_in)
            os.close(theirs_out)

    def call(self, method: str, timeout: float = 20.0, **params) -> dict:
        self.count += 1
        message: dict = {"id": self.count, "method": method, "params": params}
        if self.session:
            message["sessionId"] = self.session
        os.write(self.out, json.dumps(message).encode() + b"\0")
        end = time.monotonic() + timeout
        while True:
            reply = self._next(end)
            if reply.get("id") == message["id"]:
                if "error" in reply:
                    raise AssertionError(f"{method}: {reply['error']}")
                return reply["result"]
            self._note(reply)

    def _next(self, end: float) -> dict:
        while b"\0" not in self.buffer:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.inp], [], [], left)[0]:
                raise TimeoutError("the browser did not answer")
            chunk = os.read(self.inp, 1 << 16)
            if not chunk:
                raise EOFError("the browser went away")
            self.buffer += chunk
        raw, self.buffer = self.buffer.split(b"\0", 1)
        return json.loads(raw)

    def _note(self, event: dict) -> None:
        method, params = event.get("method"), event.get("params", {})
        if method == "Runtime.exceptionThrown":
            self.errors.append(params["exceptionDetails"].get("text", "") + " "
                               + params["exceptionDetails"].get("exception", {}).get("description", ""))
        elif method == "Log.entryAdded" and params["entry"]["level"] == "error":
            self.errors.append(params["entry"]["text"])
        elif method == "Network.requestWillBeSent":
            self.requests.append(params["request"]["url"])

    def open(self, url: str, width: int, height: int, mobile: bool) -> None:
        self.session = None
        self.errors.clear()
        self.requests.clear()
        target = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        for domain in ("Runtime", "Log", "Network", "Page"):
            self.call(f"{domain}.enable")
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=mobile)
        self.call("Page.navigate", url=url)
        end = time.monotonic() + 20
        while not self.js("document.readyState === 'complete' && location.protocol === 'file:'"):
            if time.monotonic() > end:
                raise TimeoutError("the page did not finish loading")
            time.sleep(0.05)

    def js(self, source: str):
        done = self.call("Runtime.evaluate", expression=source, returnByValue=True, userGesture=True)
        if "exceptionDetails" in done:
            raise AssertionError(done["exceptionDetails"])
        return done["result"].get("value")

    def close(self) -> None:
        self.session = None
        try:
            self.call("Browser.close", timeout=5)
        except (OSError, EOFError, TimeoutError, AssertionError):
            pass
        for fd in (self.out, self.inp):
            os.close(fd)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        shutil.rmtree(self.profile, ignore_errors=True)


@unittest.skipUnless(_browser_path(), "no Chrome or Chromium at a system path, so the page was not opened in a browser")
class PageInABrowser(unittest.TestCase):
    URL = "file://" + quote(ROOT_SHOWCASE)

    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = _Browser(_browser_path())
        cls.addClassCleanup(cls.browser.close)
        try:
            cls.browser.call("Browser.getVersion", timeout=30)
        except (OSError, EOFError, TimeoutError) as exc:
            raise unittest.SkipTest(f"the browser on this machine does not start headless ({exc})")

    def clean(self) -> None:
        self.assertEqual(self.browser.errors, [], "errors in the console")
        self.assertEqual([u for u in self.browser.requests if not u.startswith("data:") and u != self.URL], [],
                         "the page asked for something")

    def test_the_sharpness_toggle_changes_picture_table_and_command(self) -> None:
        b = self.browser
        b.open(self.URL, 1440, 900, False)
        seen = set()
        for name in ("laptop", "4k", "tv32"):
            state = b.js(f"""(function () {{
                document.querySelector('[data-profile="{name}"]').click();
                var c = document.getElementById('profile-canvas');
                return {{ picture: c.toDataURL(), stage: document.getElementById('profile-stage').dataset.active,
                         command: document.getElementById('profile-cmd').textContent.trim(),
                         pressed: [].map.call(document.querySelectorAll('[data-profile][aria-pressed="true"]'), function (n) {{ return n.dataset.profile; }}),
                         column: [].every.call(document.querySelectorAll('#profile-spec td.on'), function (n) {{ return n.dataset.col === '{name}'; }}),
                         said: document.getElementById('profile-announce').textContent }}; }})()""")
            with self.subTest(profile=name):
                self.assertEqual((state["stage"], state["pressed"], state["column"]), (name, [name], True))
                self.assertEqual(state["command"], f"nyxus-board-32 --dpi-profile {name}")
                self.assertTrue(state["said"].strip())
                self.assertGreater(len(state["picture"]), 5000, "the preview is blank")
            seen.add(state["picture"])
        self.assertEqual(len(seen), 3, "two profiles draw the same picture")
        self.clean()

    def test_a_390_pixel_phone_gets_the_whole_page_and_can_use_it(self) -> None:
        b = self.browser
        b.open(self.URL, 390, 844, True)
        self.assertEqual(b.js("[innerWidth, document.documentElement.scrollWidth]"), [390, 390], "the page is wider than the phone")
        for choice in ("defer", "approve"):
            b.js(f"""document.querySelector('#pocket-rich [data-decision="{choice}"]').click()""")
            self.assertEqual(b.js("document.getElementById('decision-cmd').textContent.trim()"),
                             f"nyx-board decide-proposal PRP-0129 --decision {choice}")
        for tab in ("agents", "messages", "queue", "proposals", "now"):
            b.js(f"""document.querySelector('[data-pocket-tab="{tab}"]').click()""")
            shown = b.js("[].filter.call(document.querySelectorAll('[data-pview]'), function (n) { return n.offsetParent; })"
                         ".map(function (n) { return n.dataset.pview; })")
            self.assertEqual(shown, [tab])
        self.assertEqual(b.js("innerWidth"), 390, "opening a tab made the page wider")
        self.clean()


if __name__ == "__main__":
    unittest.main(verbosity=2)
