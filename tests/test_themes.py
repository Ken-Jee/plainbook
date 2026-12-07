from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "moneyhub_oss" / "static"
_spec = importlib.util.spec_from_file_location("contrast", ROOT / "tools" / "contrast.py")
contrast = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(contrast)
CSS = contrast.css_text()


class Themes(unittest.TestCase):
    def test_tokens_pass_contrast_light_and_dark(self):
        rep = contrast.run(CSS)
        self.assertEqual(sorted(rep), ["b-dark", "b-light"])
        for k, v in rep.items():
            with self.subTest(mode=k):
                self.assertEqual(v["fails"], [])
                self.assertGreaterEqual(v["pairs"], 100)
        sets = contrast.token_sets(CSS)["b"]
        light, dark = sets["l"], sets["d"]
        self.assertEqual((light["band"], light["page"], light["surface"], light["ink"], light["alert"]),
                         ("#111111", "#F7F7F7", "#FFFFFF", "#111111", "#B3261E"))
        self.assertEqual((dark["page"], dark["surface"], dark["ink"]), ("#000000", "#141414", "#F2F2F2"))
        self.assertEqual(light["accent"], "var(--ink)")

    def test_one_token_set_light_and_dark(self):
        bl = contrast.blocks(CSS)
        self.assertEqual(sorted(bl), ["dark", "dark-media", "light"])
        own = set(bl["light"])
        self.assertTrue({"pos", "band-accent", "paper", "ink", "accent", "amber", "rose", "c-income", "c-blue", "alert"} <= own, own)
        self.assertEqual(bl["dark-media"], bl["dark"])
        self.assertNotIn("data-palette", CSS)
        app = (STATIC / "app.css").read_text()
        self.assertNotIn("@media (prefers-color-scheme: dark) {\n  :root", app)

    def test_shapes_come_from_the_tokens(self):
        allowed = {"var(--r-card)", "var(--r-ctl)", "var(--r-tag)", "var(--r-pill)", "var(--r-button)", "var(--r-sheet)", "var(--r-inner)",
                   "var(--r-tile)", "var(--r-chip)", "0", "1px", "50%", "16px"}
        for f in ("app.css", "charts.css"):
            text = (STATIC / f).read_text()
            self.assertNotIn("999px", text, f)
            for val in re.findall(r"border-radius:\s*([^;}]+)", text):
                with self.subTest(file=f, value=val):
                    self.assertTrue(set(val.split()) <= allowed, val)
        tok = (STATIC / "tokens.css").read_text()
        self.assertEqual(dict(re.findall(r"--(r-card|r-chip|r-button):\s*([\d.]+px);", tok)), {"r-card": "14px", "r-chip": "10px", "r-button": "12px"})
        for f in ("app.js", "charts.js", "connect.js"):
            self.assertNotIn("border-radius", (STATIC / f).read_text(), f)

    def test_no_theme_preview_ships(self):
        for f in ("app.js", "connect.js"):
            js = (STATIC / f).read_text()
            self.assertNotIn("palette", js, f)
            self.assertNotIn('get("theme")', js, f)
        for f in ("index.html", "connect.html"):
            html = (STATIC / f).read_text()
            self.assertIn('<meta name="theme-color" content="#111111" media="(prefers-color-scheme: light)">', html, f)
            self.assertIn('<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)">', html, f)
        self.assertIn('"theme_color": "#111111"', (STATIC / "manifest.webmanifest").read_text())

if __name__ == "__main__":
    unittest.main()
