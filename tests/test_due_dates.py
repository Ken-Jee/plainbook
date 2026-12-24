"""tests/data/due-dates.json: the dates both programs must give. rust/crates/rebuild/tests/due_dates.rs reads the same table."""
from __future__ import annotations

import json
import unittest
from datetime import date, timedelta
from pathlib import Path

from moneyhub_oss import engine, planner

TABLE = json.loads((Path(__file__).parent / "data" / "due-dates.json").read_text())


def charge(day: str, cents: int, pending: int = 0, category: str = "rent", role: str = "fixed") -> dict:
    return {"transaction_id": f"{day}{cents}{pending}", "account_id": "chk", "date": day, "amount_cents": -cents, "merchant": "Oak", "merchant_key": "oak",
            "name": "OAK", "merchant_name": None, "category": category, "category_source": "app", "role": role, "pending": pending}


class DueDates(unittest.TestCase):
    def test_next_due_date(self):
        for case in TABLE["bills"]:
            paid = [charge(d, 120000) for d in case["paid"]]
            for today, want in case["days"].items():
                with self.subTest(case["name"], today=today):
                    row, = engine.detect_recurring(paid, date.fromisoformat(today))
                    self.assertEqual([row["next_expected"], row["late"]], want)

    def test_next_payday(self):
        for case in TABLE["pay"]:
            deposits = [charge(d, -200000, category="income.pay", role="income") for d in case["paid"]]
            for today, want in case["next"].items():
                with self.subTest(case["name"], today=today):
                    now = date.fromisoformat(today)
                    pay = planner.pay_series(engine.detect_recurring(deposits, now), deposits, [], None, now)
                    days = planner.paydays(engine.project(pay["series"], [], now, now + timedelta(days=60)), pay["active"], now)
                    self.assertEqual(days[0]["date"], want)

    def test_dates_after_a_move_and_over_short_months(self):
        for case in TABLE["projected"]:
            for today, want in case["days"].items():
                with self.subTest(case["name"], today=today):
                    now = date.fromisoformat(today)
                    recurring = engine.detect_recurring([charge(d, 120000) for d in case.get("paid", [])], now)
                    listed = [{"id": 1, "label": "Rent", "amount_cents": 120000, **case["bill"]}] if "bill" in case else []
                    hand = [{"id": 1, "label": "Pay", "source": "hand", "active": 1, **case["pay"]}] if "pay" in case else []
                    series = planner.bill_series(recurring, listed, now) + planner.pay_series([], [], hand, None, now)["series"]
                    rules = [{"id": 1, "series_key": series[0]["key"], "field": "day", "scope": scope, "from_date": frm, "value": to}
                             for scope, frm, to in ([case["rule"]] if "rule" in case else [])]
                    found = engine.project(series, rules, now, now + timedelta(days=220))["occurrences"]
                    self.assertEqual([[o["date"], o["late"]] for o in found[:len(want)]], want)

    def test_pending_charge_of_the_bills_size_is_its_payment(self):
        for bill in TABLE["pending"]:
            paid = [charge(d, 120000) for d in bill["paid"]]
            for case in bill["cases"]:
                extra = charge(*case["pending"], pending=1) if "pending" in case else charge(*case["posted"])
                for today, want in case["days"].items():
                    with self.subTest(case["why"], today=today):
                        row, = engine.detect_recurring([*paid, extra], date.fromisoformat(today))
                        self.assertEqual([row["next_expected"], row["late"]], want)

    def test_a_pending_charge_pays_only_the_bill_nearest_its_size(self):
        for case in TABLE["two_bills"]:
            with self.subTest(case["name"]):
                now = date.fromisoformat(case["today"])
                rows = [charge(d, cents, pending, "subscriptions.media", "subscription")
                        for pending, charges in enumerate((case["paid"], case["pending"])) for d, cents in charges]
                recurring = engine.detect_recurring(rows, now)
                self.assertEqual({str(r["typical_cents"]): r["next_expected"] for r in recurring}, case["next"])
                projection = engine.project(planner.bill_series(recurring, [], now), [], now, now + timedelta(days=60))
                account = {"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": 10000, "available_cents": None}
                safe = engine.safe_to_spend([account], recurring, now, projection=projection, next_payday=date(2026, 12, 15))
                self.assertEqual(safe["safe_cents"], case["safe_of_100_dollars"])

    def test_a_pending_bill_leaves_safe_to_spend_once(self):
        now = date(2026, 12, 5)
        rows = [charge(d, 120000) for d in TABLE["pending"][0]["paid"]] + [charge("2026-12-05", 120000, pending=1)]
        recurring = engine.detect_recurring(rows, now)
        projection = engine.project(planner.bill_series(recurring, [], now), [], now, now + timedelta(days=60))
        for available, current in ((80000, 200000), (None, 200000)):  # None: the bank gives only the balance before the pending rent
            with self.subTest(available=available):
                account = {"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": current, "available_cents": available}
                safe = engine.safe_to_spend([account], recurring, now, projection=projection, next_payday=date(2026, 12, 15))
                self.assertEqual((safe["safe_cents"], safe["bills"]), (80000, []))


if __name__ == "__main__":
    unittest.main()
