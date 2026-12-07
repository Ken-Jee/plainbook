from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEST_FILE = ROOT / "tests" / "js" / "charts.test.mjs"


def _node() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v(\d+)", out)
    return node if m and int(m.group(1)) >= 18 else None


NODE = _node()


@unittest.skipUnless(NODE, "node >= 18 not on PATH; chart maths tests (tests/js/charts.test.mjs) skipped")
class ChartMaths(unittest.TestCase):
    def test_node_chart_tests_pass(self):
        proc = subprocess.run([NODE, "--test", str(TEST_FILE)], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])
        m = re.search(r"^\S* ?pass (\d+)", proc.stdout, re.M)
        self.assertTrue(m and int(m.group(1)) > 0, "no node tests ran:\n" + proc.stdout[-2000:])


class ChartFiles(unittest.TestCase):
    def test_static_files_present_and_safe(self):
        js = (ROOT / "moneyhub_oss" / "static" / "charts.js").read_text()
        css = (ROOT / "moneyhub_oss" / "static" / "charts.css").read_text()
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("preserveAspectRatio", js)
        for text in (js, css):
            self.assertNotRegex(text, r"https?://(?!www\.w3\.org/2000/svg)")
        self.assertIn(".mhc", css)


if __name__ == "__main__":
    unittest.main()
