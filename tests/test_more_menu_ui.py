"""The More tab is a real menu, a gear opens Settings, and the "as of" pill shows only freshness."""
from __future__ import annotations

import unittest

from tests.test_browser_ux import _Server, _available, sync_playwright

MENU = ["Net worth", "Accounts", "Connections", "AI assistants", "Categories", "Receipts", "Settings"]  # receipts are on by default
SETTINGS_ROWS = ["Accounts & connections", "AI assistants", "Categories", "Receipts", "Notifications & alerts", "Views", "What you've taught it"]
OVERFLOW = "document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"


class _MoreMenu:
    engine = "chromium"

    def open(self, p, scheme="light", width=390, height=844):
        b, ctx, page, errors = self.page(p, self.engine, scheme)
        page.set_viewport_size({"width": width, "height": height})
        return b, page, errors

    def menu(self, page):
        page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
        page.click(".tabs a[data-tab=more]"); page.wait_for_selector(".more-menu")

    def test_more_tab_opens_a_menu_with_a_hint_for_every_row(self):
        with sync_playwright() as p:
            for scheme, (w, h) in (("light", (390, 844)), ("dark", (390, 844)), ("dark", (440, 956))):
                with self.subTest(scheme=scheme, width=w):
                    b, page, errors = self.open(p, scheme, w, h)
                    self.menu(page)
                    self.assertEqual(page.evaluate("location.hash"), "#/more")
                    self.assertEqual(page.inner_text(".band-title"), "More")
                    self.assertEqual(page.get_attribute(".tabs a.active", "data-tab"), "more")
                    rows = page.evaluate("""() => [...document.querySelectorAll('.more-menu .sp-row')].map((r) => {
                      const b = r.getBoundingClientRect();
                      return { t: r.querySelector('.t').textContent, s: r.querySelector('.s').textContent, icon: !!r.querySelector('.tile svg'),
                               h: b.height, w: b.width, tag: r.tagName, href: r.getAttribute('href') }; })""")
                    self.assertEqual([r["t"] for r in rows], MENU)
                    for r in rows:
                        self.assertTrue(r["icon"], r)
                        self.assertTrue(r["s"].strip(), r)
                        self.assertLessEqual(len(r["s"].split()), 7, f"one short hint: {r}")
                        self.assertGreaterEqual(r["h"], 44, r); self.assertGreaterEqual(r["w"], 44, r)
                    by = {r["t"]: r for r in rows}
                    self.assertEqual(by["Net worth"]["href"], "#/networth")
                    self.assertEqual(by["AI assistants"]["href"], "/agents")  # a plain link to the assistants page
                    self.assertEqual(by["Settings"]["tag"], "BUTTON")
                    self.assertFalse(page.evaluate(OVERFLOW))
                    self.assertEqual(errors, [])
                    b.close()

    def test_menu_rows_lead_where_they_say(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            self.menu(page)
            page.click(".more-menu [data-k=net-worth]"); page.wait_for_selector(".nw-hero")
            self.assertEqual(page.evaluate("location.hash"), "#/networth")
            self.assertEqual(page.inner_text(".band-title"), "Net worth")
            self.assertEqual(page.get_attribute(".tabs a.active", "data-tab"), "more")
            page.click(".band .nav-back"); page.wait_for_selector(".more-menu")
            page.click(".more-menu [data-k=accounts]"); page.wait_for_selector(".nw-hero")
            page.wait_for_function("() => window.scrollY > 0")
            top, at_end = page.evaluate("""() => [document.querySelector('.nw-sec').getBoundingClientRect().top - document.querySelector('.top').offsetHeight,
                                                  scrollY >= document.documentElement.scrollHeight - innerHeight - 1]""")
            self.assertTrue(0 <= top <= 24 or (at_end and top > 0), f"Accounts lands on the account list: {top}")
            self.menu(page)
            page.click(".more-menu [data-k=connections]"); page.wait_for_selector(".band-title:text-is('Connections')")
            self.assertEqual(page.inner_text(".band .back"), "‹ More")
            self.menu(page)
            page.click(".more-menu [data-k=categories]"); page.wait_for_selector(".band-title:text-is('Categories')")
            self.assertEqual(page.inner_text(".band .back"), "‹ More")
            self.assertEqual(page.get_attribute(".tabs a.active", "data-tab"), "more")
            page.click(".band .back"); page.wait_for_selector(".more-menu")
            page.click(".more-menu [data-k=settings]"); page.wait_for_selector(".sheet .title:text-is('Settings')")
            self.assertEqual(errors, [])
            b.close()

    def test_receipts_row_shows_only_when_receipts_are_on(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            self.menu(page)  # on by default
            self.assertEqual(page.get_attribute(".more-menu [data-k=receipts]", "href"), "#/receipts?from=more")
            page.evaluate("() => document.querySelector('#asof').click()"); page.wait_for_selector(".sheet [data-k=settings-list]")
            self.assertEqual(page.get_attribute(".sheet [data-k=settings-list] a.sp-row:has-text('Receipts')", "href"), "#/receipts")
            def receipts_off(route):  # the server's receipts switch (MONEYHUB_RECEIPTS=0), as /api/meta reports it
                r = route.fetch(); body = r.json(); body["receipts"] = False
                route.fulfill(response=r, json=body)
            page.route("**/api/meta", receipts_off)
            page.goto("about:blank"); page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
            page.evaluate("() => document.querySelector('#asof').click()"); page.wait_for_selector(".sheet [data-k=settings-list]")
            self.assertEqual(page.locator(".sheet [data-k=settings-list] a.sp-row:has-text('Receipts')").count(), 0)
            page.keyboard.press("Escape")
            page.click(".tabs a[data-tab=more]"); page.wait_for_selector(".more-menu")
            self.assertEqual(page.locator(".more-menu .sp-row .t").all_inner_texts(), [m for m in MENU if m != "Receipts"])
            self.assertEqual(errors, [])
            b.close()

    def test_old_links_still_land_on_net_worth(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            for old, new, period in (("#/more?period=3m", "#/networth?period=3m", "3m"), ("#/accounts", "#/networth", "1m"), ("#/networth", "#/networth", "1m")):
                with self.subTest(old=old):
                    page.goto("about:blank"); page.goto(self.base + "/" + old); page.wait_for_selector(".nw-hero")
                    self.assertEqual(page.evaluate("location.hash"), new)
                    self.assertEqual(page.get_attribute(".nw-periods .chip.on", "href"), "#/networth?period=" + period)
            page.goto(self.base + "/#/account?id=acc_chk_synthetic"); page.wait_for_selector(".band .back")
            self.assertEqual(page.inner_text(".band .back"), "‹ Net worth")
            self.assertEqual(page.get_attribute(".band .back", "href"), "#/networth?at=accounts")
            self.assertEqual(errors, [])
            b.close()

    def test_top_bar_is_freshness_and_a_gear(self):
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                with self.subTest(scheme=scheme):
                    b, page, errors = self.open(p, scheme)
                    page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
                    page.wait_for_function("() => !document.querySelector('#asof .asof-text').textContent.includes('…')")
                    self.assertEqual(page.locator(".top [data-act=resync], #resync-btn").count(), 0, "no sync button in the top bar")
                    self.assertFalse(page.is_visible("#checks-badge"), "the ✓ hides when every check passes")
                    self.assertTrue(page.get_attribute("#asof", "aria-label").endswith("Shows sync status"))
                    gear = page.locator("#settings-btn")
                    self.assertEqual(gear.get_attribute("aria-label"), "Settings")
                    box = gear.bounding_box()
                    cx, cy, x2, y2 = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, box["x"] + box["width"], box["y"] + box["height"]
                    edge = (44 - box["width"]) / 2 - 0.5  # just inside a 44 px square around the 36 px circle
                    hit = page.evaluate("(pts) => pts.every(([a, c]) => document.elementFromPoint(a, c)?.closest('#settings-btn'))",
                                        [[cx, box["y"] - edge], [cx, y2 + edge], [box["x"] - edge, cy], [x2 + edge, cy]])
                    self.assertTrue(hit, "the gear answers taps across a 44 px square")
                    gear.click(); page.wait_for_selector(".sheet .title:text-is('Settings')")
                    self.assertEqual(page.locator(".sheet [data-k=sync-status][open]").count(), 0, "sync details start folded")
                    self.assertEqual(errors, [])
                    b.close()

    def test_settings_puts_changes_first_and_sync_last(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
            page.click("#settings-btn"); page.wait_for_selector(".sheet [data-k=settings-list]")
            order = page.evaluate("""() => [...document.querySelectorAll('.sheet .field, .sheet [data-k=settings-list], .sheet [data-k=sync-status], .sheet [data-act=logout]')]
                                      .map((e) => e.matches('.field') ? 'appearance' : e.dataset.k || e.dataset.act)""")
            self.assertEqual(order, ["appearance", "settings-list", "sync-status", "logout"])
            self.assertEqual(page.locator(".sheet [data-k=settings-list] .sp-row .t").all_inner_texts(), SETTINGS_ROWS)
            self.assertEqual(page.get_attribute(".sheet [data-k=settings-list] a.sp-row:has-text('AI assistants')", "href"), "/agents")
            heights = page.evaluate("[...document.querySelectorAll('.sheet .sp-row, .sheet .sync-status > summary')].map((r) => r.getBoundingClientRect().height)")
            self.assertTrue(all(h >= 44 for h in heights), heights)
            self.assertEqual(page.locator(".sheet [data-act=resync]").count(), 1, "one Resync now")
            self.assertEqual(page.locator(".sheet [data-sheet=reconcile]").count(), 1, "one Numbers check")
            self.assertFalse(page.is_visible(".sheet [data-act=resync]"), "Resync waits inside the folded section")
            self.assertEqual(page.locator(".sheet [data-act=logout-all]").count(), 1)
            page.click(".sheet [data-k=sync-status] > summary")
            self.assertTrue(page.is_visible(".sheet [data-act=resync]"))
            page.click(".sheet [data-sheet=reconcile]"); page.wait_for_selector(".sheet .title:text-is('Numbers check out')")
            page.keyboard.press("Escape")
            page.click("#settings-btn"); page.click(".sheet a.sp-row:has-text('Categories')")
            page.wait_for_selector(".band-title:text-is('Categories')")
            self.assertEqual(page.locator(".sheet").count(), 0)
            self.assertEqual(errors, [])
            b.close()

    def test_as_of_pill_opens_sync_status(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, "dark")
            page.goto(self.base + "/#/spending"); page.wait_for_selector(".tabs a.active")
            page.click("#asof"); page.wait_for_selector(".sheet [data-k=sync-status][open]")
            self.assertTrue(page.is_visible(".sheet [data-act=resync]"))
            self.assertIn("Bank data from", page.inner_text(".sheet [data-k=sync-status]"))
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class MoreMenuChromium(_MoreMenu, _Server):
    pass


if __name__ == "__main__":
    unittest.main()
