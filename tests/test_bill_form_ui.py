from __future__ import annotations

import unittest
from datetime import date, timedelta

from tests.test_browser_ux import AS_OF, _Server, _available

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

d = lambda n: (date.fromisoformat(AS_OF) + timedelta(days=n)).isoformat()
ESSENTIALS = ["Name", "Amount", "How often", "Next due date"]


class _BillServer(_Server):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for body in ({"label": "Synthetic Gym", "amount_cents": 2500, "kind": "bill", "cadence": "monthly", "next_date": d(9)},
                     {"label": "Synthetic Water", "amount_cents": 4100, "paid_from": "card", "note": "Paid on the card", "due_day": 20},
                     {"label": "Synthetic Rent", "amount_cents": 90000, "due_day": 3}):
            st, out = cls.hub.handle("POST", "/api/bills", {}, body)
            assert st < 400, out
        cls.hub._bump()


class _BillForm:
    engine = "chromium"

    def open_add(self, page):
        page.goto(self.base + "/#/recurring?view=list", wait_until="networkidle")
        page.locator("[data-sheet=bill-edit][data-id='']").first.click()
        page.wait_for_selector("#bill-form")

    def open_edit(self, page, label):
        bill = next(b for b in self.api("GET", "/api/recurring")["bills"] if b["label"] == label)
        page.goto("about:blank")
        page.goto(self.base + "/#/recurring?view=list", wait_until="networkidle")
        page.locator(f"[data-sheet=bill-edit][data-id='{bill['id']}']").first.click()
        page.wait_for_selector("#bill-form")
        return bill

    def visible_labels(self, page):
        return page.eval_on_selector_all("#bill-form label", "els => els.filter((e) => e.offsetParent).map((e) => e.textContent.trim())")

    def test_add_a_bill_shows_four_fields_and_save_without_scrolling(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, "dark")
            self.open_add(page)
            self.assertEqual(self.visible_labels(page), ESSENTIALS)
            self.assertEqual(page.locator(".sheet-head .sub").inner_text(), "One the app hasn't found yet")
            more = page.get_by_role("button", name="More options", exact=True)
            expect(more).to_have_attribute("aria-expanded", "false")
            save = page.locator("#bill-form [type=submit]")
            # The sheet slides up. Check the whole button without scrolling it into view.
            expect(save).to_be_in_viewport(ratio=1)
            self.assertEqual(page.locator(".sheet").evaluate("sheet => sheet.scrollTop"), 0)
            self.assertEqual(page.locator("#bill-cad option").all_inner_texts(), ["Every month", "Every week", "Every 2 weeks", "Every 3 months", "Every year"])
            more.click()
            expect(page.get_by_role("button", name="Fewer options", exact=True)).to_have_attribute("aria-expanded", "true")
            self.assertEqual(self.visible_labels(page), ESSENTIALS + ["Due day of month", "Paid from", "Subscription", "Plan to cancel", "Free trial", "Free trial ends", "Note"])
            self.assertEqual(page.locator("#bill-paid option").all_inner_texts(), ["Not sure", "Checking", "Card", "Somewhere else"])
            page.get_by_role("button", name="Fewer options", exact=True).click()
            page.locator("[name=label]").fill("Synthetic Phone")
            page.locator("[name=amount]").fill("45.10")
            page.locator("[name=next_date]").fill(d(12))
            save.click()
            expect(page.locator("#bill-form")).to_have_count(0)
            saved = next(x for x in self.api("GET", "/api/recurring")["bills"] if x["label"] == "Synthetic Phone")
            self.assertEqual((saved["amount_cents"], saved["next_date"], saved["cadence"]), (4510, d(12), "monthly"))
            self.assertEqual(errors, [])
            b.close()

    def test_edit_opens_more_options_only_when_extras_are_set_and_keeps_them(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.open_edit(page, "Synthetic Gym")
            expect(page.get_by_role("button", name="More options", exact=True)).to_have_attribute("aria-expanded", "false")
            expect(page.locator("[name=next_date]")).to_have_value(d(9))
            self.assertEqual(self.visible_labels(page), ESSENTIALS)
            self.open_edit(page, "Synthetic Rent")
            expect(page.get_by_role("button", name="More options", exact=True)).to_have_attribute("aria-expanded", "false")
            self.assertEqual(self.visible_labels(page), ["Name", "Amount", "How often", "Due day of month"], "a bill kept by its day shows the day up front")
            expect(page.locator("[name=due_day]")).to_have_value("3")
            bill = self.open_edit(page, "Synthetic Water")
            expect(page.get_by_role("button", name="Fewer options", exact=True)).to_have_attribute("aria-expanded", "true")
            expect(page.locator("[name=note]")).to_be_visible()
            expect(page.locator("[name=note]")).to_have_value("Paid on the card")
            expect(page.locator("[name=paid_from]")).to_have_value("card")
            expect(page.locator("[name=due_day]")).to_have_value("20")
            page.locator("[name=amount]").fill("42.00")
            page.locator("#bill-form [type=submit]").click()
            expect(page.locator("#bill-form")).to_have_count(0)
            saved = next(x for x in self.api("GET", "/api/recurring")["bills"] if x["id"] == bill["id"])
            self.assertEqual((saved["amount_cents"], saved["note"], saved["paid_from"], saved["due_day"]), (4200, "Paid on the card", "card", 20))
            self.assertEqual(errors, [])
            b.close()

    def test_a_bad_due_day_opens_more_options_to_show_it(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.open_add(page)
            page.get_by_role("button", name="More options", exact=True).click()
            page.locator("[name=label]").fill("Synthetic Bad Day")
            page.locator("[name=due_day]").fill("40")
            page.get_by_role("button", name="Fewer options", exact=True).click()
            page.locator("#bill-form [type=submit]").click()
            expect(page.locator("[name=due_day]")).to_be_visible()
            expect(page.locator("[name=due_day]")).to_be_focused()
            expect(page.get_by_role("button", name="Fewer options", exact=True)).to_have_attribute("aria-expanded", "true")
            self.assertNotIn("Synthetic Bad Day", [x["label"] for x in self.api("GET", "/api/recurring")["bills"]])
            b.close()

    def test_free_trial_from_more_options_switches_to_the_trial_form(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.open_add(page)
            page.get_by_role("button", name="More options", exact=True).click()
            page.locator("label[for=bill-trial]").click()
            expect(page.locator(".sheet-head .title")).to_have_text("Track a free trial")
            expect(page.locator("#bill-more")).to_have_count(0)
            self.assertEqual(self.visible_labels(page), ["Name", "Price after trial ($)", "How often", "Free trial ends", "Note"])
            page.locator("[name=label]").fill("Synthetic Trialbox")
            page.locator("[name=trial_ends_on]").fill(d(6))
            page.locator("#bill-form [type=submit]").click()
            expect(page.locator("#bill-form")).to_have_count(0)
            row = next(t for t in self.api("GET", "/api/trials")["trials"] if t["label"] == "Synthetic Trialbox")
            self.assertEqual(row["trial_ends_on"], d(6))
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BillFormChromium(_BillForm, _BillServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BillFormWebKit(_BillForm, _BillServer):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
