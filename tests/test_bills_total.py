"""One bills total: bank bills plus bills you added, the same number on every screen and in list_bills."""
from __future__ import annotations

import unittest
from datetime import date, timedelta

from tests.test_browser_ux import AS_OF, _Server

DAY = date.fromisoformat(AS_OF)


class BillsTotal(_Server):
    def total(self):
        return self.api("GET", "/api/recurring")["summary"]

    def add(self, **body):
        out = self.api("POST", "/api/bills", body)
        self.hub._bump()
        return out

    def test_the_total_is_bank_bills_plus_bills_you_added(self):
        rec = self.api("GET", "/api/recurring")
        sm, bt = rec["summary"], rec["summary"]["bills_total"]
        bank = [r for r in rec["series"] if r["kind"] in ("bill", "debt_payment") and r["active"] and r["counted"]]
        added = [b for b in rec["bills"] if not b["matched"] and b.get("kind") != "subscription" and not b.get("ended")
                 and not (b.get("ends_on") and b["ends_on"][:10] < AS_OF)]
        self.assertTrue(added, "the fixture has a bill you added that the bank doesn't show")
        self.assertEqual(bt["yearly_cents"], sum(r["yearly_cents"] for r in bank) + 12 * sum(b["amount_cents"] for b in added))
        self.assertEqual(bt["monthly_cents"], bt["yearly_cents"] // 12)
        self.assertEqual(bt["monthly_cents"], sm["bills_monthly_cents"] + sum(b["amount_cents"] for b in added))
        self.assertEqual((bt["count"], bt["added_count"], bt["unknown_count"]), (len(bank) + len(added), len(added), 0))

    def test_a_yearly_bill_counts_a_twelfth_and_ended_or_subscriptions_do_not(self):
        before = self.total()["bills_total"]
        nxt = (DAY + timedelta(days=40)).isoformat()
        club = self.add(label="Quillmont HOA", amount_cents=12000, kind="bill", cadence="yearly", next_date=nxt)
        self.add(label="Zentrava lessons", amount_cents=5000, kind="bill", cadence="monthly", next_date=nxt, ends_on=(DAY - timedelta(days=1)).isoformat())
        self.add(label="Vexlo plus", amount_cents=999, kind="subscription", cadence="monthly", next_date=nxt)
        after = self.total()["bills_total"]
        self.assertEqual(after["monthly_cents"] - before["monthly_cents"], 1000, "a $120 yearly bill is $10 a month")
        self.assertEqual(after["count"] - before["count"], 1)
        hoa = next(b for b in self.api("GET", "/api/recurring")["bills"] if b["id"] == club["id"])
        self.assertFalse(hoa["matched"], "the bank doesn't show it")
        self.api("DELETE", f"/api/bills/{club['id']}")
        self.hub._bump()
        self.assertEqual(self.total()["bills_total"], before)

    def test_an_added_bill_with_no_amount_is_counted_as_unknown(self):
        before = self.total()
        b = self.add(label="Ortheby dues", due_day=12)
        after = self.total()
        self.assertEqual(after["bills_total"]["unknown_count"], before["bills_total"]["unknown_count"] + 1)
        self.assertEqual(after["unknown_bills_count"], after["bills_total"]["unknown_count"])
        self.assertEqual(after["bills_total"]["monthly_cents"], before["bills_total"]["monthly_cents"])
        self.api("DELETE", f"/api/bills/{b['id']}")
        self.hub._bump()


if __name__ == "__main__":
    unittest.main()
