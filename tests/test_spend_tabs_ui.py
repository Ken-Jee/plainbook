"""Spending tabs and the one bills total, as a user sees them on the synthetic fixture."""
from __future__ import annotations

import re
import unittest
from datetime import date, timedelta

from tests.test_browser_ux import AS_OF, _available, _Server, sync_playwright

DAY = date.fromisoformat(AS_OF)
TABS = {"overview": "Overview", "plan": "Plan", "folders": "Folders"}


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SpendTabsChromium(_Server):
    def setUp(self):
        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)

    def open(self, scheme="dark"):
        b, _, page, errors = self.page(self.pw, "chromium", scheme)
        self.addCleanup(b.close)
        return page, errors

    def header(self, page):
        """The Spending header as a user sees it: its tabs, which one is on, and where it sits."""
        return page.evaluate("""() => { const b = document.querySelector('#view .band'), r = b.getBoundingClientRect();
            return { title: b.querySelector('.band-title').textContent, tabs: [...b.querySelectorAll('[role=tab]')].map((t) => t.textContent),
                     on: b.querySelector('[role=tab][aria-selected=true]').textContent, top: r.top, height: r.height,
                     extra: b.querySelectorAll('.chip, .seg, .lens, .monthnav, .sp-tiles').length }; }""")

    def test_spending_keeps_one_header_on_every_tab_and_old_links_land_on_theirs(self):
        page, errors = self.open()
        routes = [("#/spending", "overview", ".sp-summary"), ("#/spending?view=plan", "plan", ".monthnav"),
                  ("#/spending?view=folders", "folders", "[data-k=folder]"), ("#/folder?id=house", "folders", ".fhero"),
                  ("#/plan", "plan", ".monthnav"), ("#/spending?view=truly", "overview", ".sp-summary"), ("#/folder", "folders", "[data-k=folder]")]
        seen = []
        for route, tab, ready in routes:
            with self.subTest(route=route):
                page.goto(self.base + "/" + route)
                page.wait_for_selector(ready)
                h = self.header(page)
                self.assertEqual((h["title"], h["tabs"], h["on"], h["extra"]), ("Spending", list(TABS.values()), TABS[tab], 0), route)
                seen.append((h["top"], h["height"]))
        self.assertEqual(len(set(seen)), 1, f"the header neither moves nor changes size: {seen}")
        self.assertEqual(errors, [])

    def test_tapping_a_tab_opens_it_at_the_top(self):
        page, _ = self.open()
        page.goto(self.base + "/#/spending")
        page.wait_for_selector(".sp-summary")
        for tab, ready in (("Plan", ".monthnav"), ("Folders", "[data-k=folder]"), ("Overview", ".sp-summary")):
            with self.subTest(tab=tab):
                page.evaluate("window.scrollTo(0, 600)")
                page.click(f"#view .band [role=tab]:has-text('{tab}')")
                page.wait_for_selector(ready)
                page.wait_for_function(f"() => document.querySelector('#view .band [aria-selected=true]').textContent === '{tab}'")
                self.assertEqual(page.evaluate("window.scrollY"), 0)
        page.click("#view .band [role=tab]:has-text('Folders')")
        page.click("[data-k=folder][data-slug=house]")
        page.wait_for_selector(".fhero")
        self.assertEqual(page.inner_text(".f-chips .chip.on"), "House")
        page.click(".f-chips .chip:has-text('All')")
        page.wait_for_selector("[data-k=folder]")
        self.assertEqual(self.header(page)["on"], "Folders")

    def test_the_plan_says_over_when_you_spent_more_than_planned(self):
        for category, amount in (("dining", 100), ("groceries", 9900000)):
            self.api("PUT", "/api/plan", {"category": category, "amount_cents": amount, "month_from": AS_OF[:7]})
            self.addCleanup(self.api, "DELETE", "/api/plan/" + category)
        page, _ = self.open()
        page.goto(self.base + "/#/spending?view=plan")
        page.wait_for_selector(".plan-row")
        self.assertEqual({c: page.inner_text(f".plan-row[data-cat={c}] .n small") for c in ("dining", "groceries")},
                         {"dining": "over", "groceries": "left"})

    def bills_figures(self, page):
        """Each place the app shows the monthly bills total, as text."""
        out = {}
        page.goto(self.base + "/#/recurring")
        page.wait_for_selector("[data-k=bills-month] .stat-mo")
        out["upcoming"] = page.inner_text("[data-k=bills-month] .stat-mo").replace("≈", "")
        out["upcoming count"] = page.inner_text("[data-k=bills-month] .t-caption").split("·")[-1].strip()
        page.goto(self.base + "/#/recurring?view=all")
        page.wait_for_selector("[data-k=bill-month]")
        out["all"] = page.inner_text("[data-k=bill-month]").replace(" a month", "")
        out["all count"] = page.inner_text("[data-k=bill-count]")
        out["all rows"] = str(page.locator("[data-k=bill] > .row").count())
        if "calendar" in self.api("GET", "/api/recurring"):  # the calendar is served by the native server
            page.goto(self.base + "/#/recurring?view=calendar")
            page.wait_for_selector("[data-month-kind=bill] b")
            self.assertEqual(page.inner_text("#view .band [role=tab][aria-selected=true]"), "Calendar", "the Bills tabs stay on Calendar")
            self.assertEqual(page.locator("#view .band [role=tab]").all_inner_texts(), ["Upcoming", "Calendar", "Paychecks", "All"])
            out["calendar"] = page.inner_text("[data-month-kind=bill] b")
            out["calendar count"] = page.get_attribute("[data-month-kind=bill]", "data-count")
        return out

    def test_every_bills_tab_shows_one_bills_total_with_your_bills_in_the_list(self):
        rec = self.api("GET", "/api/recurring")
        bt = rec["summary"]["bills_total"]
        added = [b for b in rec["bills"] if not b["matched"] and b.get("kind") != "subscription" and b.get("active", 1)]
        self.assertTrue(added, "the fixture has a bill you added that the bank doesn't show")
        page, errors = self.open()
        figs = self.bills_figures(page)
        for k, v in figs.items():
            self.assertEqual(v, str(bt["count"]) if "count" in k or "rows" in k else money(bt["monthly_cents"]), (k, figs))
        page.goto(self.base + "/#/recurring?view=all")
        page.wait_for_selector("[data-k=bill]")
        for b in added:
            row = page.locator(f"[data-k=bill] [data-id='{b['id']}']")
            self.assertEqual(row.count(), 1, b["label"])
            self.assertEqual(row.locator(".mine").get_attribute("aria-label"), "Added by you")
        self.assertEqual(page.locator("[data-k=bill] .mine").count(), len(added), "only bills you added carry the mark")
        self.assertEqual(page.locator("[data-k=debt_payment]").count(), 0, "debt payments are in the one bills list")
        self.assertEqual(errors, [])

    def test_adding_a_bill_moves_every_total_together(self):
        page, _ = self.open()
        before = self.bills_figures(page)
        page.goto(self.base + "/#/dashboard")
        page.wait_for_selector("[data-n=bills_count]")
        home_before = int(page.inner_text("[data-n=bills_count]"))
        due = (DAY + timedelta(days=1)).day
        bill = self.api("POST", "/api/bills", {"label": "Quillmont HOA", "amount_cents": 4200, "due_day": due})
        self.addCleanup(lambda: (self.api("DELETE", f"/api/bills/{bill['id']}"), self.hub._bump()))
        self.hub._bump()
        bt = self.api("GET", "/api/recurring")["summary"]["bills_total"]
        after = self.bills_figures(page)
        for k in before:
            want = str(int(before[k]) + 1) if "count" in k or "rows" in k else money(int(re.sub(r"[^0-9]", "", before[k])) + 4200)
            self.assertEqual(after[k], want, k)
        self.assertEqual(after["upcoming"], money(bt["monthly_cents"]))
        page.goto(self.base + "/#/dashboard")
        page.wait_for_selector("[data-n=bills_count]")
        self.assertEqual(int(page.inner_text("[data-n=bills_count]")), home_before + 1, "Home's bills before payday count it too")


if __name__ == "__main__":
    unittest.main()
