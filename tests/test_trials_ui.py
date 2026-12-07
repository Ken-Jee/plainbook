from __future__ import annotations

import unittest
from datetime import date, timedelta

from moneyhub_oss import hubdb, trials
from tests.test_browser_ux import AS_OF, _ControlTargets, _Layout, _LinkTargets, _Server, _available

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

DAY = date.fromisoformat(AS_OF)
d = lambda n: (DAY + timedelta(days=n)).isoformat()


class _TrialServer(_Server):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for label, ends in (("Streamly+", d(5)), ("Laterbox", d(40))):
            st, out = cls.hub.handle("POST", "/api/bills", {}, {"label": label, "amount_cents": 1499, "kind": "subscription", "cadence": "monthly",
                                                                "trial": True, "trial_ends_on": ends})
            assert st < 400, out
        st, out = cls.hub.handle("POST", "/api/bills", {}, {"label": "Gamebox", "amount_cents": 499, "kind": "subscription", "cadence": "monthly",
                                                            "next_date": d(21), "trial": True, "trial_ends_on": d(-9)})
        assert st < 400, out
        with cls.hub.lock:
            trials.store(cls.hub.hub, [trials._row("Tunebox", 999, "monthly", DAY + timedelta(days=12), DAY, "Apple's purchase list marks it", None, None)],
                         hubdb.now(), None)
        cls.hub._bump()


class _Screens:
    SCREENS = ROUTES = ["#/recurring"]
    SHEETS = [("#/recurring?view=subs", "[data-sheet='bill-edit'][data-kind='subscription']")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 3, 0, 6


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TrialLinkTargetsChromium(_Screens, _LinkTargets, _TrialServer):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TrialControlTargetsChromium(_Screens, _ControlTargets, _TrialServer):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TrialLayoutChromium(_Screens, _Layout, _TrialServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class TrialLayoutWebKit(_Screens, _Layout, _TrialServer):
    engine = "webkit"


class _Banner:
    engine = "chromium"

    def ids(self):
        return [b["label"] for b in self.api("GET", "/api/trials")["banner"]]

    def test_banner_buttons_undo_rows_and_the_card(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            page.goto(self.base + "/#/recurring"); page.wait_for_selector(".band .trial"); page.wait_for_timeout(300)
            cards = page.locator(".band .trial")
            self.assertEqual(cards.count(), 2)
            self.assertIn("FREE TRIAL ENDED", cards.nth(0).inner_text().upper())
            self.assertIn("Streamly+ will charge $14.99", cards.nth(1).inner_text())
            self.assertNotIn("Laterbox", page.locator(".band").inner_text())
            alert = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--alert').trim()")
            bg = page.evaluate("getComputedStyle(document.querySelector('.trial')).backgroundColor")
            probe = page.evaluate(f"(() => {{ const e = document.createElement('i'); e.style.color = '{alert}'; document.body.append(e); const c = getComputedStyle(e).color; e.remove(); return c; }})()")
            self.assertEqual(bg, probe)
            for h in page.evaluate("[...document.querySelectorAll('.trial .acts button')].map(b => b.getBoundingClientRect().height)"):
                self.assertGreaterEqual(h, 44)
            self.assertIn("Free trial ends", page.locator(".row", has_text="Streamly+").first.inner_text())
            cards.nth(1).locator("[data-action=cancelled]").click(); page.wait_for_selector(".trial-notice .toast-undo"); page.wait_for_timeout(400)
            self.assertEqual(self.ids(), ["Gamebox"])
            self.assertEqual(page.locator(".band .trial").count(), 1)
            page.click(".trial-notice .toast-undo"); page.wait_for_timeout(700)
            self.assertEqual(self.ids(), ["Gamebox", "Streamly+"])
            page.locator(".band .trial", has_text="Gamebox").locator("[data-action=keep]").click(); page.wait_for_timeout(700)
            self.assertEqual(self.ids(), ["Streamly+"])
            page.goto(self.base + "/#/recurring?view=subs"); page.wait_for_selector("[data-confirm-subs]"); page.wait_for_timeout(300)
            row = page.locator("[data-csub]", has_text="Tunebox")
            self.assertIn("Free trial", row.inner_text())
            self.assertEqual(row.locator("[data-tend]").input_value(), d(12))
            row.locator("[data-tend]").fill(d(4))
            row.locator("[data-yn='1']").click(); page.click("[data-act=subs-save]"); page.wait_for_timeout(800)
            t = next(x for x in self.api("GET", "/api/trials")["banner"] if x["label"] == "Tunebox")
            self.assertEqual((t["trial_ends_on"], t["phase"]), (d(4), "upcoming"))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_dark_banner_reads(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, scheme="dark")
            page.goto(self.base + "/#/recurring"); page.wait_for_selector(".band .trial")
            fg, bg = page.evaluate("(() => { const s = getComputedStyle(document.querySelector('.trial')); return [s.color, s.backgroundColor]; })()")
            self.assertNotEqual(fg, bg)
            lum = lambda c: sum(int(x) for x in c[c.index("(") + 1:c.index(")")].split(",")[:3])
            self.assertGreater(abs(lum(fg) - lum(bg)), 300)
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BannerChromium(_Banner, _TrialServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BannerWebKit(_Banner, _TrialServer):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
