#!/usr/bin/env python3
"""Syntax-check the inline JavaScript of the showcase pages with `node --check`.

    python3 tests/check_inline_js.py                 docs/index.html and docs/showcase/index.html
    python3 tests/check_inline_js.py page.html ...   any pages

Every inline <script> block (no src=, a JavaScript type) is written to its own
temporary .js file and checked; a page without one fails, so a refactor that
moves the script out cannot pass by checking nothing. With the default pages
it also proves docs/index.html and docs/showcase/index.html are byte-identical
(the site root and its /showcase/ copy must never drift). Exits non-zero on
the first problem, with node's own error message. Needs node on PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PAGES = (os.path.join(ROOT, "docs", "index.html"), os.path.join(ROOT, "docs", "showcase", "index.html"))
JS_TYPES = {"", "text/javascript", "application/javascript", "module"}


class _Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.blocks: list[tuple[int, str, bool]] = []    # (line, source, is_module)
        self._cur: list[str] | None = None
        self._line = 0
        self._module = False

    def handle_starttag(self, tag, attrs):
        if tag != "script":
            return
        a = {k: (v or "") for k, v in attrs}
        kind = a.get("type", "").strip().lower()
        if "src" in a or kind not in JS_TYPES:
            return
        self._cur, self._line, self._module = [], self.getpos()[0], kind == "module"

    def handle_data(self, data):
        if self._cur is not None:
            self._cur.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._cur is not None:
            self.blocks.append((self._line, "".join(self._cur), self._module))
            self._cur = None


def check_page(path: str, node: str, tmp: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        parser = _Scripts()
        parser.feed(f.read())
        parser.close()
    if not parser.blocks:
        return [f"{path}: no inline <script> found"]
    errors = []
    for n, (line, src, module) in enumerate(parser.blocks, 1):
        js = os.path.join(tmp, f"{os.path.basename(os.path.dirname(path))}-{n}.{'mjs' if module else 'js'}")
        with open(js, "w", encoding="utf-8") as f:
            f.write(src)
        p = subprocess.run([node, "--check", js], capture_output=True, text=True, timeout=60)
        status = "ok" if p.returncode == 0 else "FAIL"
        print(f"{status:4}  {os.path.relpath(path, ROOT)}  <script> #{n} (line {line}, {len(src):,} chars)")
        if p.returncode != 0:
            errors.append(f"{path}: <script> #{n} at line {line}:\n{p.stderr.strip()}")
    return errors


def main(argv: list[str]) -> int:
    pages = argv or list(DEFAULT_PAGES)
    node = shutil.which("node")
    if not node:
        print("check_inline_js: node is not on PATH", file=sys.stderr)
        return 2
    errors: list[str] = []
    if not argv:
        with open(DEFAULT_PAGES[0], "rb") as a, open(DEFAULT_PAGES[1], "rb") as b:
            same = a.read() == b.read()
        print(f"{'ok' if same else 'FAIL':4}  docs/index.html and docs/showcase/index.html are byte-identical")
        if not same:
            errors.append("docs/index.html and docs/showcase/index.html differ")
    with tempfile.TemporaryDirectory(prefix="inline-js-") as tmp:
        for page in pages:
            errors += check_page(page, node, tmp)
    for e in errors:
        print(e, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
