#!/usr/bin/env python3
"""Checks for the self-contained Control Hub v2 showcase page.

    python3 -m unittest tests/test_showcase.py [-v]

Verifies balanced HTML structure, strict zero-external-resource hygiene,
no stale pre-cutover wording, zero privacy leaks, and live status badges
for every deployed component.
"""

from __future__ import annotations

from html.parser import HTMLParser
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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

                # Verify #tests table arithmetic matches displayed total (326) and includes Public hygiene & privlocks.
                data_rows = [(name, count) for name, count, is_sum in parser.suite_rows if not is_sum]
                sum_rows = [count for _, count, is_sum in parser.suite_rows if is_sum]
                self.assertEqual(len(sum_rows), 1, "Expected exactly one summary total row in #tests table")
                computed_total = sum(count for _, count in data_rows)
                self.assertEqual(computed_total, 326, f"Expected suite rows to sum to 326, got {computed_total}")
                self.assertEqual(sum_rows[0], computed_total)
                self.assertEqual(parser.total_text, str(computed_total))
                self.assertTrue(
                    any("public hygiene" in name.lower() and count == 7 for name, count in data_rows),
                    f"Expected 'Public hygiene & privlocks' row with 7 tests in {data_rows}",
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
                    "git clone https://github.com/Joeythekidd/Nyxus-Control-Hub cd Nyxus-Control-Hub ./install.sh",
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
