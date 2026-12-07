from __future__ import annotations

import unittest
from datetime import date, timedelta

from moneyhub_oss import engine, periods
from tests.test_browser_ux import AS_OF, _Server

DAY = date.fromisoformat(AS_OF)


class RecurringApi(_Server):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for body in ({"label": "Keyedbox", "amount_cents": 1299, "kind": "subscription", "cadence": "monthly", "next_date": (DAY + timedelta(days=3)).isoformat()},
                     {"label": "Gonebox", "amount_cents": 599, "kind": "subscription", "cadence": "monthly", "next_date": (DAY + timedelta(days=4)).isoformat(),
                      "ends_on": (DAY - timedelta(days=1)).isoformat()}):
            st, out = cls.hub.handle("POST", "/api/bills", {}, body)
            assert st < 400, out
        cls.hub._bump()

    def test_upcoming_is_every_charge_expected(self):
        rec = self.api("GET", "/api/recurring")
        ups = rec["upcoming"]
        self.assertEqual([u["date"] for u in ups], sorted(u["date"] for u in ups))
        series = [u for u in ups if u.get("series_key")]
        self.assertEqual({u["series_key"] for u in series},
                         {r["series_key"] for r in rec["series"] if r["active"] and r["next_expected"] and r["kind"] != "income" and r.get("counted", True)})
        keyed = {u["merchant"]: u for u in ups if u.get("keyed")}
        self.assertIn("Keyedbox", keyed)
        self.assertEqual((keyed["Keyedbox"]["date"], keyed["Keyedbox"]["amount_cents"]), ((DAY + timedelta(days=3)).isoformat(), 1299))
        self.assertNotIn("Gonebox", keyed, "an ended keyed plan is not expected")
        for k in rec["keyed"]:
            if not k["ended"] and k["next_expected"]:
                self.assertEqual(sum(1 for u in ups if u.get("bill_id") == k["bill_id"]), 1, k["merchant"])
        manual = [b for b in rec["bills"] if not b["matched"] and not b.get("keyed") and b.get("due_day") and b.get("amount_cents")]
        self.assertTrue(manual, "the fixture has a list bill the bank doesn't show")
        for b in manual:
            u = next(u for u in ups if u.get("bill_id") == b["id"])
            self.assertEqual(u["date"], engine.next_due(int(b["due_day"]), DAY).isoformat())
            self.assertTrue(u["estimate"])
            self.assertEqual(u["amount_cents"], b["amount_cents"])

    def test_recent_charges_and_bills_a_year(self):
        rec = self.api("GET", "/api/recurring")
        d = self.hub.data()
        self.assertEqual(rec["recent_charges"], periods.recent_charges(d["recurring"], d["txns"], d["as_of"]))
        self.assertTrue(rec["recent_charges"])
        sm = rec["summary"]
        self.assertEqual(sm["bills_monthly_cents"], sm["bills_yearly_cents"] // 12)
        self.assertEqual(sm["bills_yearly_cents"], sum(r["yearly_cents"] for r in rec["series"] if r["kind"] in ("bill", "debt_payment") and r["active"] and r["counted"]))


if __name__ == "__main__":
    unittest.main()
