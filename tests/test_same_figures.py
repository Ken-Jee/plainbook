"""The same figure on every screen, on data the demo does not have. Runs on both programs (MONEYHUB_TEST_NATIVE_BIN)."""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

from tests.test_browser_ux import AS_OF, _available, _Server

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


def bank_row(db, ident, day, cents, name, primary="GENERAL_MERCHANDISE", detailed="GENERAL_MERCHANDISE_OTHER_GENERAL_MERCHANDISE",
             like="credit", pending=0, bought=None, replaces=None):
    """One bank row on an account of that type; cents > 0 is money out."""
    account, item = db.execute("SELECT account_id, item_id FROM accounts WHERE type=? ORDER BY account_id LIMIT 1", (like,)).fetchone()
    row = dict(transaction_id=ident, account_id=account, item_id=item, date=day, authorized_date=bought or day, amount_cents=cents, currency="USD",
               name=name, merchant_name=name, pending=pending, pending_transaction_id=replaces, category_primary=primary, category_detailed=detailed,
               payment_channel="other", updated_at="2030-06-15T09:00:00+00:00")
    db.execute(f"INSERT INTO transactions({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


class _Bank:
    engine = "chromium"

    @classmethod
    def edit_bank(cls, path):
        db = sqlite3.connect(path)
        cls.rows(db)
        db.commit()
        db.close()

    @classmethod
    def rows(cls, db):
        pass

    def show(self, page, path, wait):
        page.goto("about:blank")
        page.goto(f"{self.base}/#/{path}")
        page.wait_for_selector(wait)
        page.wait_for_timeout(300)

    def text(self, page, sel):
        return " ".join(page.locator(sel).first.inner_text().split())

    def short(self, *args):
        """`plainbook short ... --json` on this test's data."""
        self.api("GET", "/api/accounts")  # the program under test has opened, and so upgraded, the store
        root = Path(self.tmp.name)
        binary = os.environ.get("MONEYHUB_TEST_NATIVE_BIN")
        env = {**os.environ, "MONEYHUB_BANK_DB": str(root / "money.sqlite"), "MONEYHUB_DATA_DIR": str(root / "hub"), "MONEYHUB_TODAY": AS_OF}
        out = subprocess.run([*([binary] if binary else [sys.executable, "-m", "moneyhub_oss"]), "short", *args, "--json"], env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return json.loads(out.stdout)


class _BusyWeek(_Bank):
    @classmethod
    def rows(cls, db):
        for i in range(70):
            bank_row(db, f"kiosk{i}", "2030-06-14", 125 + i, f"Kiosk {i}")
        bank_row(db, "roof", "2030-06-10", 90000, "Roof Repair")

    def test_a_week_of_over_60_charges_adds_up_and_shows_its_largest(self):
        week = self.api("GET", "/api/periods", query={"kind": "week"})
        self.assertGreater(week["row_count"], 60)
        with sync_playwright() as p:
            b, _, page, _ = self.page(p, self.engine)
            self.show(page, "spending?period=week", ".sp-foot")
            self.assertEqual(self.text(page, ".sp-foot b"), f"${week['spend_cents'] / 100:,.2f}")
            self.assertEqual(self.text(page, ".sp-foot span"), f"{week['row_count']} charges · 12 shown")
            self.assertIn("Roof Repair", self.text(page, ".sp-break .list .row"))
            b.close()


class _Subscriptions(_Bank):
    def test_home_counts_the_subscriptions_bills_counts(self):
        self.api("POST", "/api/bills", {"label": "Vexlo plus", "due_day": 21, "amount_cents": 2999, "kind": "subscription", "cadence": "monthly"})
        self.api("POST", "/api/bills", {"label": "Trial Club", "due_day": 22, "amount_cents": 1999, "kind": "subscription", "cadence": "monthly"})
        self.hub.hub.execute("UPDATE bills SET trial_state='confirmed', trial_ends_on='2030-06-20' WHERE label='Trial Club'")
        self.hub._bump()
        found = next(i for i in self.api("GET", "/api/insights") if i["kind"] == "subs")
        with sync_playwright() as p:
            b, _, page, _ = self.page(p, self.engine)
            self.show(page, "recurring?view=all", '[data-k="subs-count"]')
            count, month = self.text(page, '[data-k="subs-count"]'), self.text(page, '[data-k="subs-month"]')
            self.show(page, "dashboard", '[data-sheet="insights"]')
            page.locator('[data-sheet="insights"]').first.click()
            row = self.text(page, '.ins[data-kind="subs"] summary')
            b.close()
        self.assertEqual(f"{found['figures']['count']} + 1 trial", count)
        self.assertEqual(f"${found['figures']['monthly_cents'] / 100:,.2f} a month", month)
        self.assertIn(f"{found['figures']['count']} subscriptions", row)


class _Tomorrow(_Bank):
    """The bank dates a charge and a deposit after today."""
    @classmethod
    def rows(cls, db):
        bank_row(db, "later", "2030-06-16", 7700, "Futureshop")
        bank_row(db, "laterpay", "2030-06-17", -50000, "Future Pay", "INCOME", "INCOME_WAGES", like="depository")
        bank_row(db, "latermove", "2030-06-17", 30000, "Future Move", "TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER", like="depository")

    def test_money_dated_after_today_is_listed_but_counted_nowhere(self):
        month = self.api("GET", "/api/periods", query={"kind": "month"})
        table = next(r for r in self.api("GET", "/api/spend")["table"] if r["month"] == "2030-06")
        listed = self.api("GET", "/api/transactions", query={"month": "2030-06", "limit": "500"})
        self.assertEqual((table["spend_cents"], table["income_cents"]), (month["spend_cents"], month["income_cents"]))
        self.assertEqual((listed["shown"]["spent_cents"], listed["shown"]["income_cents"]), (month["spend_cents"], month["income_cents"]))
        self.assertEqual(listed["months"]["2030-06"]["spend_cents"], month["spend_cents"])
        row = next(t for t in listed["items"] if t["id"] == "later")
        self.assertEqual((row["role"], row["spend"]), ("upcoming", False))
        shop = self.api("GET", f"/api/merchant/{row['merchant_key']}")
        self.assertEqual((shop["stats"]["all_time_cents"], sum(m["cents"] for m in shop["monthly"]), shop["transactions_total"]), (0, 0, 1))
        cat = self.api("GET", f"/api/category/{row['category']}", query={"month": "2030-06"})
        self.assertEqual(cat["foot"]["spent_cents"], next(m["cents"] for m in cat["monthly"] if m["month"] == "2030-06"))
        self.assertNotIn("Futureshop", [m["merchant"] for m in cat["top_merchants"]])
        checks = self.api("GET", "/api/reconcile")
        self.assertTrue(next(c for c in checks["checks"] if c["id"] == "partition")["ok"])

    def sort_the_later_ones(self):
        for ident, category in (("laterpay", "income.pay"), ("latermove", "transfer.own")):
            self.api("PATCH", f"/api/transactions/{ident}", {"category": category})
        self.hub._bump()

    def test_the_row_says_it_is_not_counted_yet(self):
        self.sort_the_later_ones()
        with sync_playwright() as p:
            b, _, page, _ = self.page(p, self.engine)
            self.show(page, "transactions", '[data-id="later"]')
            self.assertIn("Upcoming · not counted yet", self.text(page, '[data-id="later"]'))
            move = self.text(page, '[data-id="latermove"]')
            page.locator('[data-id="later"]').first.click()
            sheet = self.text(page, ".txn-detail")
            self.show(page, "merchant?key=futureshop", '[data-k="count"]')
            count = self.text(page, '[data-k="count"]')
            b.close()
        self.assertTrue("Upcoming" in move and "not counted yet" not in move, move)
        self.assertIn("Upcoming · not counted yet", sheet)
        self.assertIn("No earlier charges", sheet)
        self.assertEqual(count, "Charges 0 1 upcoming")

    def test_pay_dated_ahead_is_still_found_as_income(self):
        self.sort_the_later_ones()
        listed = self.api("GET", "/api/transactions", query={"role": "income", "month": "2030-06", "limit": "500"})
        self.assertIn("laterpay", [t["id"] for t in listed["items"]])
        self.assertEqual(listed["shown"]["income_cents"], self.api("GET", "/api/periods", query={"kind": "month"})["income_cents"])
        if os.environ.get("MONEYHUB_TEST_NATIVE_BIN"):  # only the shipped program has the export
            with urllib.request.urlopen(f"{self.base}/api/transactions.csv?month=2030-06") as answer:
                rows = {r["id"]: r for r in csv.DictReader(io.StringIO(answer.read().decode("utf-8-sig")))}
            self.assertEqual([(rows[i]["role"], rows[i]["category_role"]) for i in ("laterpay", "latermove")],
                             [("upcoming", "income"), ("upcoming", "transfer")])


class _AlreadySpent(_Bank):
    """The person paid by today, June 15; the bank gives a later day. And rent the bank lists two days before it is due."""
    @classmethod
    def rows(cls, db):
        bank_row(db, "friday", "2030-06-17", 12000, "Gardencentre", bought="2030-06-14")
        bank_row(db, "typed", "2030-06-16", 5000, "Corner Diner")
        if os.environ.get("MONEYHUB_TEST_NATIVE_BIN"):  # the Python program drops a replaced row when it syncs
            bank_row(db, "hold", AS_OF, 8000, "Dinnerhouse", pending=1)
        bank_row(db, "posted", "2030-06-16", 8000, "Dinnerhouse", replaces="hold")
        bank_row(db, "auckland", "2030-06-16", 4100, "Kiwicafe", pending=1)
        for m in range(1, 7):
            bank_row(db, f"rent{m}", f"2030-0{m}-17", 90000, "Oak Lane Rentals", "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_RENT", like="depository")

    def counted_today(self, ident, cents):
        month = self.api("GET", "/api/periods", query={"kind": "month"})
        table = next(r for r in self.api("GET", "/api/spend")["table"] if r["month"] == "2030-06")
        listed = self.api("GET", "/api/transactions", query={"month": "2030-06", "limit": "500"})
        home = self.api("GET", "/api/home")["month"]["spent_cents"]
        self.assertEqual({table["spend_cents"], listed["shown"]["spent_cents"], home}, {month["spend_cents"]})
        row = next(t for t in listed["items"] if t["id"] == ident)
        self.assertEqual((row["date"], row["spend"], row["amount_cents"]), (AS_OF, True, -cents))
        shop = self.api("GET", f"/api/merchant/{urllib.parse.quote(row['merchant_key']) if os.environ.get('MONEYHUB_TEST_NATIVE_BIN') else row['merchant_key']}")
        self.assertEqual(sum(m["cents"] for m in shop["monthly"]), cents)

    def test_bought_on_friday_and_dated_monday(self):
        self.counted_today("friday", 12000)

    def test_a_typed_charge_the_bank_dates_tomorrow(self):
        self.api("POST", "/api/entries", {"text": "$50 corner diner"})
        self.counted_today("typed", 5000)

    def test_a_pending_charge_that_posts_with_tomorrows_day(self):
        self.counted_today("posted", 8000)

    def test_a_server_a_day_behind_the_person_counts_this_mornings_charge(self):
        self.counted_today("auckland", 4100)

    def test_rent_the_bank_dates_ahead_stays_due_until_its_day(self):
        row = next(t for t in self.api("GET", "/api/transactions", query={"month": "2030-06", "limit": "500"})["items"] if t["id"] == "rent6")
        self.assertEqual((row["date"], row["role"]), ("2030-06-17", "upcoming"))
        self.assertIn(("Oak Lane Rentals", "2030-06-17"), [(r["merchant"], r["date"]) for r in self.api("GET", "/api/recurring")["upcoming"]])
        self.assertIn(("Oak Lane Rentals", "2030-06-17", 90000),
                      [(b["merchant"], b["date"], b["bill_cents"]) for b in self.api("GET", "/api/home")["safe"]["bills"]])


class _Small(_Bank):
    @classmethod
    def rows(cls, db):
        bank_row(db, "payfix", "2030-06-12", 50000, "Payroll Correction", "INCOME", "INCOME_WAGES", like="depository")
        for m in range(1, 7):
            bank_row(db, f"power{m}", f"2030-0{m}-15", 10888, "City Power", "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY",
                     like="depository")
        for kind, cents in (("investment", 4210055), ("loan", 1123450)):
            db.execute("INSERT INTO accounts(account_id, item_id, name, type, updated_at) SELECT ?, item_id, ?, ?, updated_at FROM accounts LIMIT 1", (kind, f"My {kind}", kind))
            db.execute("INSERT INTO balances(account_id, fetched_at, current_cents, currency) SELECT ?, max(fetched_at), ?, 'USD' FROM balances", (kind, cents))
        db.execute("UPDATE balances SET current_cents=1000, available_cents=1000 WHERE account_id IN "
                   "(SELECT account_id FROM accounts WHERE subtype='checking')")

    def test_a_pay_correction_lowers_income_everywhere(self):
        self.api("PATCH", "/api/transactions/payfix", {"category": "income.pay"})
        self.hub._bump()
        month = self.api("GET", "/api/periods", query={"kind": "month"})
        listed = self.api("GET", "/api/transactions", query={"role": "income", "from": month["start"], "to": AS_OF})
        self.assertIn("payfix", [t["id"] for t in listed["items"]])
        self.assertEqual(listed["shown"]["income_cents"], month["income_cents"])

    def test_a_shortfall_reads_minus_then_dollars(self):
        cash = next(i["text"] for i in self.api("GET", "/api/insights") if i["kind"] == "cash")
        self.assertRegex(cash, r"cash after them is −\$[\d,.]+\.$")

    def test_a_bill_paid_today_is_not_due_today(self):
        due = [b for b in self.short("due", "40")["bills"] if (b["untrusted"].get("label") or "") == "City Power"]
        self.assertEqual([b["due_on"] for b in due], ["2030-07-15"])

    def test_the_assistants_net_worth_is_the_screens(self):
        screen = self.api("GET", "/api/accounts")["net_worth"]
        self.assertTrue(screen["investments_cents"] or screen["loans_cents"], screen)
        self.assertEqual(self.short("bal")["net_worth_cents"], screen["total_cents"])

    def test_an_entry_keeps_accents_and_refuses_other_money(self):
        for text in ("spent 3000 yen on ramen", "paid €20 for lunch", "$20 CAD for lunch"):
            from tests.native_browser_fixture import ensure_native, request
            call = (lambda *a: request(type(self), *a)) if ensure_native(type(self)) else (lambda m, p, b: self.hub.handle(m, p, {}, b))
            status, out = call("POST", "/api/entries", {"text": text})
            self.assertEqual((status, out.get("error")), (400, "not an entry: only US dollars can be added, like $12.50"), text)
        for text in ("$2 grand rent", "$50 cents gum"):
            status, out = call("POST", "/api/entries", {"text": text})
            self.assertEqual((status, out.get("error")), (400, "not an entry: write the amount in digits, like $0.50 or $1200"), text)
        self.assertEqual(self.api("POST", "/api/entries", {"text": "50 cents gum"})["amount_cents"], -50)
        self.assertEqual(self.api("POST", "/api/entries", {"text": "$4.50 Café Crème"})["note"], "Café Crème")
        self.assertEqual(self.api("POST", "/api/entries", {"text": "$40 CAD drawing course"})["note"], "CAD drawing course")

    def test_thirty_cents_short_is_not_minus_zero(self):
        home = self.api("GET", "/api/home")
        home["net_worth"]["total_cents"] = -30
        with sync_playwright() as p:
            b, _, page, _ = self.page(p, self.engine, service_workers="block")  # WebKit's service worker fetches bypass page.route
            page.route("**/api/home*", lambda route: route.fulfill(json=home))
            self.show(page, "dashboard", '[data-card="net-worth"]')
            self.assertRegex(self.text(page, '[data-card="net-worth"]'), r"(?<!−)\$0(?![\d.])")
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BusyWeekChromium(_BusyWeek, _Server):
    engine = "chromium"


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BusyWeekWebKit(_BusyWeek, _Server):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SubscriptionsChromium(_Subscriptions, _Server):
    engine = "chromium"


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SubscriptionsWebKit(_Subscriptions, _Server):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TomorrowChromium(_Tomorrow, _Server):
    engine = "chromium"


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class TomorrowWebKit(_Tomorrow, _Server):
    engine = "webkit"


class AlreadySpentChromium(_AlreadySpent, _Server):
    """No screens here, so one browser is enough."""


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SmallChromium(_Small, _Server):
    engine = "chromium"


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SmallWebKit(_Small, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
