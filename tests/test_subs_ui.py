from __future__ import annotations

import unittest
from datetime import date, timedelta

from moneyhub_oss import entries, hubdb, subsuggest
from tests.test_browser_ux import AS_OF, _ControlTargets, _Layout, _LinkTargets, _Server, _available

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

DAY = date.fromisoformat(AS_OF)
SUGGESTED = [
    {"label": "Notewise Writer", "amount_cents": 2000, "cadence": "monthly", "next_date": (DAY + timedelta(days=17)).isoformat(), "kind": "subscription",
     "tags": ["work"], "category": "subscriptions.tech.ai", "match_key": "notewise", "basis": "your word; 12 charges, detected as a plan"},
    {"label": "Paperwing", "amount_cents": 1200, "cadence": "monthly", "next_date": (DAY + timedelta(days=5)).isoformat(), "kind": "subscription",
     "tags": ["work"], "category": "subscriptions.tech.software", "match_key": None, "basis": "2 charges, a receipt names the plan"},
    {"label": "Gridmind Desk", "amount_cents": 3000, "cadence": "monthly", "next_date": (DAY + timedelta(days=9)).isoformat(), "kind": "subscription",
     "tags": ["work"], "category": "subscriptions.tech.ai", "match_key": None, "basis": "your word", "price_source": "https://example.invalid · fetched 2030-06-15"},
]


class _SubsServer(_Server):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with cls.hub.lock:
            subsuggest.store(cls.hub.hub, SUGGESTED, hubdb.now())
            entries.add(cls.hub.hub, "$14.50 lunch cash", DAY, hubdb.load_taxonomy(cls.hub.hub), {}, "cli", "imsg:t1", hubdb.now())
        cls.hub._bump()
        st, out = cls.hub.handle("POST", "/api/bills", {}, {"label": "Muselink", "amount_cents": 1500, "kind": "subscription", "cadence": "monthly",
                                                            "next_date": (DAY - timedelta(days=3)).isoformat(), "ends_on": (DAY + timedelta(days=150)).isoformat(),
                                                            "tags": ["work"], "category": "subscriptions.tech.ai"})
        assert st < 400, out


class _Screens:
    SCREENS = ROUTES = ["#/recurring?view=subs", "#/recurring", "#/dashboard"]
    SHEETS = [("#/recurring?view=subs", "[data-sheet='bill-edit'][data-kind='subscription']")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 5, 0, 10


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SubsLinkTargetsChromium(_Screens, _LinkTargets, _SubsServer):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SubsControlTargetsChromium(_Screens, _ControlTargets, _SubsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SubsControlTargetsWebKit(_Screens, _ControlTargets, _SubsServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SubsLayoutChromium(_Screens, _Layout, _SubsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SubsLayoutWebKit(_Screens, _Layout, _SubsServer):
    engine = "webkit"


class _Card:
    engine = "chromium"

    def test_one_reply_confirms_declines_and_undoes(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".card.action")
            self.assertIn("3 to confirm", page.locator(".card.action").inner_text())
            page.goto(self.base + "/#/recurring?view=subs"); page.wait_for_selector("[data-confirm-subs]"); page.wait_for_timeout(300)
            before = self.api("GET", "/api/recurring")["summary"]
            rows = {r.locator(".t").inner_text(): r for r in page.locator("[data-csub]").all()}
            self.assertEqual(set(rows), {"Notewise Writer", "Paperwing", "Gridmind Desk"})
            rows["Paperwing"].locator("[data-amt]").fill("13.00")
            rows["Paperwing"].locator("[data-yn='1']").click()
            rows["Gridmind Desk"].locator("[data-yn='0']").click()
            page.click("[data-act=subs-save]"); page.wait_for_timeout(700)
            r = self.api("GET", "/api/recurring")
            self.assertEqual([s["label"] for s in r["suggested"]], ["Notewise Writer"])
            pw = next(k for k in r["keyed"] if k["merchant"] == "Paperwing")
            self.assertEqual(pw["typical_cents"], 1300)
            self.assertEqual(r["summary"]["subs_monthly_cents"], before["subs_monthly_cents"] + 1300)
            self.assertIn("Paperwing", page.locator(".card.list").first.inner_text() + page.content())
            page.click("#toast [data-act=subs-undo]"); page.wait_for_timeout(700)
            self.assertEqual(sorted(s["label"] for s in self.api("GET", "/api/recurring")["suggested"]), ["Gridmind Desk", "Notewise Writer", "Paperwing"])
            rows = {r.locator(".t").inner_text(): r for r in page.locator("[data-csub]").all()}
            rows["Gridmind Desk"].locator("[data-yn='1']").click()
            page.dblclick("[data-act=subs-save]"); page.wait_for_timeout(900)
            self.assertNotIn("Gridmind Desk", [s["label"] for s in self.api("GET", "/api/recurring")["suggested"]])
            page.click("#toast [data-act=subs-undo]"); page.wait_for_timeout(700)
            self.assertIn("Gridmind Desk", [s["label"] for s in self.api("GET", "/api/recurring")["suggested"]])
            rows = {r.locator(".t").inner_text(): r for r in page.locator("[data-csub]").all()}
            rows["Paperwing"].locator("[data-amt]").fill("13.00")
            rows["Paperwing"].locator("[data-yn='1']").click()
            page.click("[data-act=subs-save]"); page.wait_for_timeout(900)
            rows = {r.locator(".t").inner_text(): r for r in page.locator("[data-csub]").all()}
            rows["Gridmind Desk"].locator("[data-yn='0']").click()
            page.click("[data-act=subs-save]"); page.wait_for_timeout(900)
            page.click("#toast [data-act=subs-undo]"); page.wait_for_timeout(700)
            r = self.api("GET", "/api/recurring")
            self.assertEqual(sorted(s["label"] for s in r["suggested"]), ["Gridmind Desk", "Notewise Writer"])
            self.assertIn("Paperwing", [k["merchant"] for k in r["keyed"]])
            page.click("[data-act=subs-all]"); page.click("[data-act=subs-save]"); page.wait_for_timeout(700)
            self.assertEqual(self.api("GET", "/api/recurring")["suggested"], [])
            self.assertEqual(page.locator("[data-confirm-subs]").count(), 0)
            self.assertIn("ends", page.locator(".row", has_text="Muselink").first.inner_text())
            page.goto(self.base + "/#/transactions"); page.wait_for_selector("[data-id^='entry:']")
            self.assertIn("Suggested", page.locator("[data-id^='entry:']").first.inner_text())
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class CardChromium(_Card, _SubsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class CardWebKit(_Card, _SubsServer):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
