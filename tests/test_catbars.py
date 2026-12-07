from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from moneyhub_oss import catbars, engine, fixture
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.taxonomy import OUTFLOW_ROLES, Taxonomy

TAX = Taxonomy.default()


def txn(tid, day, cents, cat, merchant="shop", pending=False):
    return {"transaction_id": tid, "date": day, "amount_cents": cents, "category": cat, "role": TAX.role(cat), "merchant_key": merchant,
            "merchant": merchant.title(), "pending": pending, "account_id": "chk"}


def series(key, nxt, cents, cat, kind="subscription", cadence="monthly", **kw):
    r = {"series_key": f"{key}|out", "merchant": key.title(), "merchant_key": key, "category": cat, "kind": kind, "cadence": cadence,
         "typical_cents": cents, "active": True, "next_expected": nxt, "late": False, "occurrences": 6, "status": None, "band": False}
    r.update(kw)
    return r


def ts_for(txns, as_of):
    return engine.true_spend(txns, TAX, as_of)


def figs(period, txns, as_of, rec=(), listed=()):
    return catbars.figures(period, txns, TAX, as_of, ts_for(txns, as_of), list(rec), list(listed))


def history(as_of, months=8, cat="groceries", cents=10000):
    out, m = [], as_of.replace(day=1)
    for i in range(months):
        m = (m - timedelta(days=1)).replace(day=1)
        out.append(txn(f"h{cat}{i}", m.replace(day=3).isoformat(), -cents, cat))
    return out


class Periods(unittest.TestCase):
    def test_bounds(self):
        self.assertEqual(catbars.bounds("week", date(2030, 6, 16)), (date(2030, 6, 10), date(2030, 6, 16)))
        self.assertEqual(catbars.bounds("week", date(2030, 6, 10)), (date(2030, 6, 10), date(2030, 6, 16)))
        self.assertEqual(catbars.bounds("week", date(2030, 1, 1)), (date(2029, 12, 31), date(2030, 1, 6)))
        self.assertEqual(catbars.bounds("month", date(2030, 2, 14)), (date(2030, 2, 1), date(2030, 2, 28)))
        self.assertEqual(catbars.bounds("month", date(2028, 2, 29)), (date(2028, 2, 1), date(2028, 2, 29)))
        self.assertEqual(catbars.bounds("year", date(2030, 6, 15)), (date(2030, 1, 1), date(2030, 12, 31)))

    def test_complete_weeks_and_years_never_include_the_current_or_uncovered_ones(self):
        w = catbars.complete_periods("week", date(2030, 6, 12), date(2029, 1, 1))
        self.assertEqual(len(w), 6)
        self.assertEqual(w[-1], (date(2030, 6, 3), date(2030, 6, 9)))
        self.assertEqual(w[0], (date(2030, 4, 29), date(2030, 5, 5)))
        self.assertEqual(catbars.complete_periods("week", date(2030, 6, 12), date(2030, 5, 22)), [(date(2030, 5, 27), date(2030, 6, 2)), (date(2030, 6, 3), date(2030, 6, 9))])
        self.assertEqual(catbars.complete_periods("year", date(2030, 6, 12), date(2028, 6, 1)), [(date(2029, 1, 1), date(2029, 12, 31))])
        self.assertEqual(catbars.complete_periods("year", date(2030, 6, 12), date(2028, 1, 3)), [(date(2028, 1, 1), date(2028, 12, 31)), (date(2029, 1, 1), date(2029, 12, 31))])
        self.assertEqual(catbars.complete_periods("year", date(2030, 6, 12), None), [])


class MonthBoundaries(unittest.TestCase):
    def test_spent_is_this_month_only_and_typical_never_the_partial_month(self):
        as_of = date(2030, 6, 1)
        rows = history(as_of) + [txn("may31", "2030-05-31", -5000, "groceries"), txn("jun1", "2030-06-01", -700, "groceries")]
        f = figs("month", rows, as_of)["nodes"]["groceries"]
        self.assertEqual(f["spent_cents"], 700)
        self.assertEqual(f["typical_n"], 6)
        self.assertEqual(f["typical_cents"], 10000)
        rows.append(txn("big", "2030-06-01", -900000, "groceries"))
        self.assertEqual(figs("month", rows, as_of)["nodes"]["groceries"]["typical_cents"], 10000)

    def test_last_day_and_rollup_match_spend(self):
        as_of = date(2030, 6, 30)
        rows = history(as_of) + history(as_of, cat="utilities.electric", cents=4000) + [
            txn("a", "2030-06-30", -1234, "groceries"), txn("b", "2030-06-02", -4321, "utilities.electric"), txn("c", "2030-07-01", -99, "groceries")]
        out = figs("month", rows, as_of)
        ts = ts_for(rows, as_of)
        for n, f in out["nodes"].items():
            self.assertEqual(f["spent_cents"], ts["by_month"]["2030-06"].get(n, 0), n)
            self.assertEqual(f["typical_cents"], ts["nodes"][n]["typical_cents"], n)
        self.assertEqual(out["nodes"]["bills"]["spent_cents"], 4321)
        self.assertEqual(out["nodes"]["groceries"]["spent_cents"], 1234)

    def test_week_spent_and_typical(self):
        as_of = date(2030, 6, 12)
        rows = [txn(f"w{i}", (date(2030, 6, 3) - timedelta(days=7 * i)).isoformat(), -1000 * (i + 1), "dining") for i in range(8)]
        rows += [txn("sun", "2030-06-09", -500, "dining"), txn("mon", "2030-06-10", -300, "dining"), txn("wed", "2030-06-12", -200, "dining")]
        f = figs("week", rows, as_of)["nodes"]["dining"]
        self.assertEqual(f["spent_cents"], 500)
        self.assertEqual(f["typical_n"], 6)
        self.assertEqual(f["typical_cents"], int((4000 + 3000) / 2))

    def test_year_and_all_time(self):
        as_of = date(2030, 3, 10)
        rows = [txn(f"m{i}", f"{2028 + (i // 12)}-{i % 12 + 1:02d}-05", -1000, "groceries") for i in range(26)]
        y = figs("year", rows, as_of)["nodes"]["groceries"]
        self.assertEqual(y["spent_cents"], 2000)
        self.assertEqual((y["typical_cents"], y["typical_n"]), (12000, 2))
        a = figs("all", rows, as_of)["nodes"]["groceries"]
        self.assertEqual(a["spent_cents"], 26000)
        self.assertEqual((a["average_cents"], a["average_n"]), (1000, 26))
        self.assertNotIn("projected_cents", a)

    def test_refunds_net(self):
        as_of = date(2030, 6, 15)
        rows = history(as_of, cat="shopping.online", cents=3000) + [txn("buy", "2030-06-02", -8000, "shopping.online"),
                                                                    txn("ret", "2030-06-09", 2500, "shopping.online"),
                                                                    txn("oldret", "2030-05-20", 3000, "shopping.online")]
        out = figs("month", rows, as_of)
        self.assertEqual(out["nodes"]["shopping.online"]["spent_cents"], 5500)
        self.assertEqual(out["nodes"]["shopping"]["spent_cents"], 5500)
        self.assertEqual(out["nodes"]["shopping.online"]["typical_cents"], 3000)
        self.assertEqual(figs("all", rows, as_of)["nodes"]["shopping.online"]["spent_cents"], 8 * 3000 + 5500 - 3000)

    def test_income_and_transfers_never_count(self):
        as_of = date(2030, 6, 15)
        rows = history(as_of) + [txn("pay", "2030-06-05", 300000, "income.pay"), txn("xfer", "2030-06-06", -50000, "transfer")]
        out = figs("month", rows, as_of)
        self.assertNotIn("income", out["nodes"])
        self.assertTrue(all(TAX.role(n) in OUTFLOW_ROLES for n in out["nodes"]))

    def test_no_history(self):
        as_of = date(2030, 6, 15)
        rows = history(as_of) + [txn("new", "2030-06-04", -4200, "fun.games")]
        for p in ("week", "month", "year"):
            f = figs(p, rows, as_of)["nodes"].get("fun.games")
            if p == "week":
                self.assertEqual((f["spent_cents"], f["history"], f["typical_cents"]), (0, True, 0))
                continue
            self.assertEqual(f["spent_cents"], 4200)
            self.assertFalse(f["history"])
            self.assertIsNone(f["typical_cents"])
            self.assertEqual(f["typical_n"], 0)
        a = figs("all", rows, as_of)["nodes"]["fun.games"]
        self.assertEqual((a["spent_cents"], a["average_cents"], a["average_n"]), (4200, None, 0))
        self.assertFalse(a["history"])
        self.assertNotIn("fun.events", figs("month", rows, as_of)["nodes"])


class Due(unittest.TestCase):
    as_of = date(2030, 6, 15)

    def due(self, rec, listed=(), txns=(), end=date(2030, 6, 30)):
        return catbars.due_items(rec, list(listed), list(txns), self.as_of, end, TAX)

    def test_a_bill_due_today_counts_and_one_pending_does_not(self):
        rec = [series("streamly", "2030-06-15", 1599, "subscriptions.media.streaming")]
        d = self.due(rec)
        self.assertEqual([(x["date"], x["cents"]) for x in d], [("2030-06-15", 1599)])
        pend = [txn("p1", "2030-06-15", -1599, "subscriptions.media.streaming", merchant="streamly", pending=True)]
        self.assertEqual(self.due(rec, txns=pend), [])
        rows = history(self.as_of, cat="subscriptions.media.streaming", cents=1599) + pend
        f = figs("month", rows, self.as_of, rec)["nodes"]["subscriptions.media.streaming"]
        self.assertEqual((f["spent_cents"], f["due_cents"], f["projected_cents"]), (1599, 0, 1599))

    def test_yesterday_and_after_the_end(self):
        rec = [series("a", "2030-06-14", 100, "subscriptions.other", late=True), series("b", "2030-07-01", 200, "subscriptions.other"),
               series("c", "2030-06-30", 300, "subscriptions.other")]
        self.assertEqual([x["cents"] for x in self.due(rec)], [100, 300])

    def test_cancelled_paused_and_not_a_bill(self):
        cat = "subscriptions.media.music"
        rec = [series("tunes", "2030-06-20", 999, cat, status="cancelled", charged_after_cancel=False),
               series("noise", "2030-06-21", 499, cat, status="notbill"),
               series("gone", "2030-06-22", 799, cat, active=False),
               series("again", "2030-06-23", 1099, cat, status="cancelled", charged_after_cancel=True),
               series("cand", "2030-06-24", 599, cat, status="cancel")]
        self.assertEqual([x["label"] for x in self.due(rec)], ["Again", "Cand"])

    def test_weekly_repeats_and_card_payments_are_not_spend(self):
        rec = [series("gym", "2030-06-17", 1000, "fun.events", kind="bill", cadence="weekly"),
               series("card", "2030-06-20", 50000, "transfer.card_payment", kind="debt_payment")]
        self.assertEqual([x["date"] for x in self.due(rec)], ["2030-06-17", "2030-06-24"])

    def test_bills_from_the_list(self):
        listed = [{"id": 1, "label": "Lawn care", "due_day": 20, "amount_cents": 4500, "category": "household", "active": 1, "matched": False},
                  {"id": 2, "label": "Paid elsewhere", "due_day": 20, "amount_cents": 1000, "category": "household", "active": 1, "matched": False, "paid_from": "elsewhere"},
                  {"id": 3, "label": "No category", "due_day": 20, "amount_cents": 1000, "category": None, "active": 1, "matched": False},
                  {"id": 4, "label": "Was due", "due_day": 2, "amount_cents": 1000, "category": "household", "active": 1, "matched": False},
                  {"id": 5, "label": "Matched", "due_day": 25, "amount_cents": 1000, "category": "household", "active": 1, "matched": True, "series_key": "x|out"}]
        d = self.due([], listed)
        self.assertEqual([(x["label"], x["date"], x["cents"], x["estimate"]) for x in d], [("Lawn care", "2030-06-20", 4500, True)])
        self.assertEqual(len(self.due([], listed, end=date(2030, 12, 31))), 7 + 6)

    def test_projected_rolls_up_and_names_the_items(self):
        rows = history(self.as_of, cat="subscriptions.media.streaming", cents=1599)
        rec = [series("streamly", "2030-06-20", 1599, "subscriptions.media.streaming"), series("tunes", "2030-06-28", 999, "subscriptions.media.music")]
        out = figs("month", rows, self.as_of, rec)
        media = out["nodes"]["subscriptions.media"]
        self.assertEqual((media["spent_cents"], media["due_cents"], media["projected_cents"]), (0, 2598, 2598))
        self.assertEqual([x["label"] for x in media["due"]], ["Streamly", "Tunes"])
        self.assertEqual(out["nodes"]["subscriptions"]["projected_cents"], 2598)
        self.assertFalse(out["nodes"]["subscriptions.media.music"]["history"])
        self.assertEqual(out["due_total_cents"], 2598)
        self.assertEqual(figs("week", rows, self.as_of, rec)["nodes"]["subscriptions.media"]["due_cents"], 0)


class Api(unittest.TestCase):
    AS_OF = date(2030, 6, 15)

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.money = root / "money.sqlite"
        fixture.build(cls.money, cls.AS_OF)
        cls.before = cls.money.read_bytes()
        os.environ["MONEYHUB_TODAY"] = cls.AS_OF.isoformat()
        cls.hub = Hub(Config(bank_db=cls.money, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0))
        fixture.seed_hub(cls.hub, (cls.AS_OF - timedelta(days=1)).isoformat())

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def get(self, period=None):
        st, res = self.hub.handle("GET", "/api/category-bars", {"period": period} if period else {}, None)
        self.assertEqual(st, 200, res)
        return res

    def test_each_period(self):
        spend = self.hub.handle("GET", "/api/spend", {}, None)[1]
        month = self.get()
        self.assertEqual(month["period"], "month")
        for b in spend["buckets"]:
            if b["id"] in month["nodes"]:
                self.assertEqual(month["nodes"][b["id"]]["spent_cents"], b["month_cents"], b["id"])
        due_sum = sum(x["cents"] for b in self.hub.data()["tax"].buckets() for x in month["nodes"].get(b, {}).get("due", []))
        self.assertEqual(due_sum, month["due_total_cents"])
        self.assertGreater(due_sum, 0)
        for p in ("week", "month", "year"):
            r = self.get(p)
            for n, f in r["nodes"].items():
                self.assertEqual(f["projected_cents"], f["spent_cents"] + f["due_cents"], (p, n))
                self.assertEqual(f["due_cents"], sum(x["cents"] for x in f["due"]), (p, n))
                self.assertTrue(all(r["start"] <= x["date"] <= r["end"] or x["late"] for x in f["due"]), (p, n))
        self.assertEqual(self.get("week")["start"], "2030-06-10")
        self.assertEqual(self.get("year")["typical_periods"], ["2029"])
        a = self.get("all")
        tsn = self.hub.data()["ts"]["nodes"]
        for n, f in a["nodes"].items():
            self.assertEqual(f["spent_cents"], tsn[n]["all_time_cents"], n)
        st, res = self.hub.handle("GET", "/api/category-bars", {"period": "decade"}, None)
        self.assertEqual(st, 400)

    def test_folders_sum_their_categories(self):
        house = ["rent", "utilities", "household", "shopping.home"]
        for p in ("week", "month", "year", "all"):
            r = self.get(p)
            f = next(x for x in r["folders"] if x["slug"] == "house")
            nodes = r["nodes"]
            self.assertEqual(f["spent_cents"], sum(nodes.get(c, {}).get("spent_cents", 0) for c in house), p)
            if p != "all":
                self.assertEqual(f["due_cents"], sum(nodes.get(c, {}).get("due_cents", 0) for c in house), p)
                self.assertEqual(f["projected_cents"], f["spent_cents"] + f["due_cents"], p)
        month = self.get("month")
        fpage = self.hub.handle("GET", "/api/folders/house", {}, None)[1]
        house_f = next(x for x in month["folders"] if x["slug"] == "house")
        self.assertEqual(house_f["spent_cents"], fpage["spend_cents"])
        self.assertEqual(house_f["typical_cents"], fpage["typical_cents"])

    def test_read_only(self):
        for p in catbars.PERIODS:
            self.get(p)
        self.assertEqual(self.money.read_bytes(), self.before)


if __name__ == "__main__":
    unittest.main()
