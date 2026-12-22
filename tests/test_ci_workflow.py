#!/usr/bin/env python3
"""The GitHub Actions workflow parses and still covers what it promises.

    python3 tests/test_ci_workflow.py [-v]

.github/workflows/ci.yml must be valid YAML (checked with PyYAML when it is
installed; the hub itself never needs it), run on push and pull_request,
cover ubuntu-latest and macos-latest on Python 3.11 and 3.12, and run every
suite the README says CI runs. A step dropped from the workflow fails here.
"""

from __future__ import annotations

import os
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ci.yml")

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # the hub is stdlib-only; this one check is optional
    yaml = None


class CiWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        with open(WORKFLOW, encoding="utf-8") as f:
            self.text = f.read()

    def test_plain_text_promises(self) -> None:
        for needle in ("ubuntu-latest", "macos-latest", '"3.11"', '"3.12"', "bash -n install.sh",
                       "tests/check_inline_js.py", "unittest discover -s engine/tests", "tests/test_public_clean.py",
                       "tests/test_showcase.py", "tests/test_dropin_install.py", "tests/test_autoproject.py"):
            self.assertIn(needle, self.text)
        self.assertNotIn("secrets.", self.text, "CI needs no secret")
        self.assertNotIn("\t", self.text, "YAML does not allow tabs")

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_yaml_structure(self) -> None:
        doc = yaml.safe_load(self.text)
        triggers = doc.get("on", doc.get(True))           # YAML 1.1 reads a bare `on` key as True
        self.assertTrue({"push", "pull_request"} <= set(triggers))
        self.assertEqual(doc["permissions"], {"contents": "read"})
        job = doc["jobs"]["test"]
        self.assertEqual(job["runs-on"], "${{ matrix.os }}")
        self.assertEqual(job["strategy"]["matrix"], {"os": ["ubuntu-latest", "macos-latest"],
                                                     "python": ["3.11", "3.12"]})
        self.assertFalse(job["strategy"]["fail-fast"])
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        uses = [s["uses"].split("@")[0] for s in job["steps"] if "uses" in s]
        self.assertEqual(uses, ["actions/checkout", "actions/setup-python", "actions/setup-node"])
        for suite in ("engine/tests", "tests/test_public_clean.py", "tests/test_showcase.py",
                      "tests/test_dropin_install.py", "tests/test_autoproject.py", "tests/check_inline_js.py"):
            self.assertIn(suite, runs)

    def test_every_script_it_names_exists(self) -> None:
        for rel in ("install.sh", "tests/check_inline_js.py", "tests/test_public_clean.py", "tests/test_showcase.py",
                    "tests/test_dropin_install.py", "tests/test_autoproject.py"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, rel)), rel)
        p = subprocess.run(["bash", "-n", os.path.join(ROOT, "install.sh")], capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
