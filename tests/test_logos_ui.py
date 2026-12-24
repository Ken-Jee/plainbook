from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

from tests.test_browser_ux import _Layout, _LinkTargets, _Server, _available

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

ROOT = Path(__file__).resolve().parent.parent


def _devserver():
    spec = importlib.util.spec_from_file_location("mh_devserver", ROOT / "tools" / "devserver.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _LogoServer(_Server):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seeded = _devserver().seed_logos(cls.hub, cls.srv.app.cfg.data_dir)


class _Screens:
    SCREENS = ROUTES = ["#/transactions", "#/recurring?view=all"]
    SHEETS = []
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 3, 0, 0


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class LogoLinkTargetsChromium(_Screens, _LinkTargets, _LogoServer):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class LogoLayoutChromium(_Screens, _Layout, _LogoServer):
    pass


class _Rows:
    engine = "chromium"

    def test_logos_fallbacks_and_sizes(self):
        logos = self.api("GET", "/api/logos")["logos"]
        self.assertEqual(len(logos), self.seeded["logos_demo"])
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            page.goto(self.base + "/#/transactions"); page.wait_for_selector(".row")
            page.wait_for_function("() => { const i = [...document.querySelectorAll('.row .mono.logo img')].filter((x) => x.getBoundingClientRect().top < innerHeight); return i.length && i.every((x) => x.complete) && i.some((x) => x.naturalWidth); }")
            page.wait_for_timeout(300)
            info = page.evaluate("""() => {
              const rows = [...document.querySelectorAll('.row[data-sheet=txn]')];
              const lead = (r) => r.querySelector('.mono, .tile');
              return {
                logos: document.querySelectorAll('.row .mono.logo img').length,
                loaded: [...document.querySelectorAll('.row .mono.logo img')].filter(i => i.complete && i.naturalWidth > 0).length,
                broken: [...document.querySelectorAll('.row .mono.logo img')].filter(i => i.complete && !i.naturalWidth).length,
                tiles: rows.filter(r => lead(r) && lead(r).classList.contains('tile')).length,
                sizes: [...new Set(rows.map(r => lead(r) && Math.round(lead(r).getBoundingClientRect().width)))],
                alts: [...document.querySelectorAll('.row .mono.logo')].every(e => e.getAttribute('aria-hidden') === 'true'),
              };
            }""")
            self.assertGreater(info["logos"], 0)
            self.assertGreater(info["loaded"], 0)
            self.assertEqual(info["broken"], 0, "the broken logo fell back; no broken image on screen")
            self.assertGreater(info["tiles"], 0, "charges without a logo keep their category icon")
            self.assertEqual(len(info["sizes"]), 1, f"a logo sits in the same circle as the icon: {info['sizes']}")
            self.assertTrue(info["alts"])
            broken = [k for k, v in logos.items() if self.api_raw(v) != 200]
            self.assertEqual(len(broken), 1)
            page.goto(self.base + "/#/recurring?view=all"); page.wait_for_selector(".row"); page.wait_for_timeout(800)
            n = page.evaluate("[document.querySelectorAll('.row .mono.logo img').length, document.querySelectorAll('.row .mono:not(.logo)').length]")
            self.assertGreater(n[1], 0)
            # Logos load lazily: bring each into view, wait until all have finished, then none may be broken.
            page.evaluate("document.querySelectorAll('.row .mono.logo img').forEach((i) => i.scrollIntoView({ block: 'center' }))")
            page.wait_for_function("() => [...document.querySelectorAll('.row .mono.logo img')].every((i) => i.complete)")
            self.assertEqual(page.evaluate("[...document.querySelectorAll('.row .mono.logo img')].filter(i => !i.naturalWidth).length"), 0)
            ctx.close(); b.close()
        self.assertEqual([e for e in errors if "404" not in e], [])

    def api_raw(self, path):
        import urllib.error
        import urllib.request
        try:
            return urllib.request.urlopen(self.base + path, timeout=5).status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class LogoRowsChromium(_Rows, _LogoServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class LogoRowsWebKit(_Rows, _LogoServer):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
