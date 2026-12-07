import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import catbars, periods

AS_OF = date(2030, 6, 15)


class PeriodsApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        from moneyhub_oss import api, fixture
        from moneyhub_oss.config import Config
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        c = fixture.build(root / "money.sqlite", AS_OF)
        cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0)
        cls.hub = api.Hub(cfg)
        fixture.seed_hub(cls.hub, c["payday_anchor"])
        cls.d = cls.hub.data()

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def get(self, path, **q):
        return self.hub.handle("GET", path, {k: str(v) for k, v in q.items()}, None)

    def test_every_period_total_is_its_breakdown(self):
        for k in periods.KINDS:
            st, p = self.get("/api/periods", kind=k)
            self.assertEqual(st, 200, k)
            self.assertEqual(sum(b["cents"] for b in p["buckets"]), p["spend_cents"], k)
            self.assertEqual(p["bills_cents"] + sum(b["cents"] for b in p["buckets"] if not b["bill"]), p["spend_cents"], k)
            self.assertEqual(p["net_cents"], p["income_cents"] - p["spend_cents"], k)
            self.assertTrue(p["as_of_data"])
            sel = [t for t in p["tiles"] if t["selected"]]
            self.assertEqual(len(sel), len(p["tiles"]) if k == "all" else 1, k)
            if k != "all":
                self.assertEqual(sel[0]["spend_cents"], p["spend_cents"], k)

    def test_tile_counts(self):
        n = {k: len(self.get("/api/periods", kind=k)[1]["tiles"]) for k in periods.KINDS}
        self.assertEqual((n["week"], n["month"]), (12, 12))
        self.assertLessEqual(n["quarter"], 9)
        self.assertEqual(n["year"], n["all"])

    def test_month_tiles_equal_spend(self):
        table = {r["month"]: r for r in self.get("/api/spend")[1]["table"]}
        for t in self.get("/api/periods", kind="month")[1]["tiles"]:
            row = table[t["start"][:7]]
            self.assertEqual((t["spend_cents"], t["income_cents"]), (row["spend_cents"], row["income_cents"]), t["start"])

    def test_a_past_month_equals_spend_for_that_month(self):
        st, p = self.get("/api/periods", kind="month", at="2030-04-09")
        self.assertEqual(st, 200)
        row = next(r for r in self.get("/api/spend", month="2030-04")[1]["table"] if r["month"] == "2030-04")
        self.assertEqual((p["start"], p["end"], p["spend_cents"], p["income_cents"]), ("2030-04-01", "2030-04-30", row["spend_cents"], row["income_cents"]))
        self.assertFalse(p["partial"] or p["current"])
        self.assertEqual([t["start"] for t in p["tiles"] if t["selected"]], ["2030-04-01"])
        self.assertEqual(p["prev"]["to"], p["prev"]["end"])
        self.assertEqual(p["prev"]["to_date_cents"], p["prev"]["spend_cents"])

    def test_an_old_period_ends_the_tiles(self):
        first = min(t["date"][:10] for t in self.d["txns"])
        st, p = self.get("/api/periods", kind="week", at=first)
        self.assertEqual(st, 200)
        self.assertTrue(p["tiles"][-1]["selected"])
        self.assertNotIn("prev", p)

    def test_refusals(self):
        self.assertEqual(self.get("/api/periods", kind="decade")[0], 400)
        self.assertEqual(self.get("/api/periods", kind="month", at="soon")[0], 400)
        self.assertEqual(self.get("/api/periods", kind="month", at="2031-01-01")[0], 404)
        self.assertEqual(self.get("/api/periods", kind="month", at="1999-01-01")[0], 404)

    def test_quarter_bounds_at_year_ends(self):
        self.assertEqual(catbars.bounds("quarter", date(2030, 12, 31)), (date(2030, 10, 1), date(2030, 12, 31)))
        self.assertEqual(catbars.bounds("quarter", date(2031, 1, 1)), (date(2031, 1, 1), date(2031, 3, 31)))
        self.assertEqual(catbars.bounds("quarter", date(2032, 3, 31)), (date(2032, 1, 1), date(2032, 3, 31)))
        self.assertEqual(periods.bounds("quarter", date(2030, 10, 1)), catbars.bounds("quarter", date(2030, 10, 1)))
        self.assertEqual([periods.label("quarter", s) for s, _ in periods.windows("quarter", date(2031, 2, 1), date(2030, 7, 1))],
                         ["Q3 '30", "Q4 '30", "Q1 '31"])
        cp = catbars.complete_periods("quarter", date(2031, 2, 1), date(2030, 1, 3))
        self.assertEqual(cp[-1], (date(2030, 10, 1), date(2030, 12, 31)))
        self.assertEqual(cp[0], (date(2030, 1, 1), date(2030, 3, 31)))

    def test_quarter_is_one_engine(self):
        q = self.get("/api/periods", kind="quarter")[1]
        st, cb = self.get("/api/category-bars", period="quarter")
        self.assertEqual(st, 200)
        self.assertEqual((cb["start"], cb["end"]), (q["start"], q["end"]))
        self.assertEqual(cb["total"]["spent_cents"], q["spend_cents"])
        for b in q["buckets"]:
            self.assertEqual(cb["nodes"][b["id"]]["spent_cents"], b["cents"], b["id"])
        self.assertIn("quarters", cb["basis"]["typical"])
        months = {t["start"][:7]: t["spend_cents"] for t in self.get("/api/periods", kind="month")[1]["tiles"]}
        self.assertEqual(q["spend_cents"], sum(months[m] for m in ("2030-04", "2030-05", "2030-06")))

    def test_all_time_average_over_complete_months(self):
        a = self.get("/api/periods", kind="all")[1]
        cb = self.get("/api/category-bars", period="all")[1]
        self.assertEqual(a["avg_month_cents"], cb["total"]["average_cents"])
        self.assertEqual(a["all"]["months"], cb["total"]["average_n"])
        self.assertEqual(a["spend_cents"], cb["total"]["spent_cents"])
        for b in a["buckets"]:
            self.assertEqual(b["avg_month_cents"], cb["nodes"][b["id"]]["average_cents"], b["id"])

    def test_like_for_like_previous(self):
        m = self.get("/api/periods", kind="month")[1]
        self.assertEqual((m["prev"]["start"], m["prev"]["to"]), ("2030-05-01", "2030-05-15"))
        q = self.get("/api/periods", kind="quarter")[1]
        self.assertEqual((q["prev"]["start"], q["prev"]["to"]), ("2030-01-01", "2030-03-17"))
        y = self.get("/api/periods", kind="year")[1]
        self.assertEqual(y["prev"]["to"], "2029-06-15")

    def test_dashboard_daily_line(self):
        st, h = self.get("/api/home")
        self.assertEqual(st, 200)
        dl = h["daily"]
        st, p = self.get("/api/periods", kind="month")
        self.assertEqual(len(dl["this"]), AS_OF.day)
        self.assertEqual(dl["days"], 30)
        self.assertEqual(dl["this"][-1], p["spend_cents"])
        self.assertEqual(dl["this"][-1], h["month"]["spent_cents"])
        self.assertEqual(dl["last"][-1], p["prev"]["spend_cents"])
        self.assertEqual(dl["last"][min(len(dl["this"]), len(dl["last"])) - 1], p["prev"]["to_date_cents"])
        for day in (date(2030, 5, 31), date(2030, 3, 30), date(2030, 6, 1)):
            with self.subTest(day=day):
                dd = periods.daily_cumulative(self.d["txns"], self.d["tax"], day)
                f = periods.figures("month", self.d["txns"], self.d["tax"], day)
                self.assertEqual(dd["this"][-1], f["spend_cents"])
                self.assertEqual(dd["last"][-1], f["prev"]["spend_cents"])
                self.assertEqual(dd["last"][min(len(dd["this"]), len(dd["last"])) - 1], f["prev"]["to_date_cents"])

    def test_read_only(self):
        before = self.hub.hub.total_changes
        for k in periods.KINDS:
            self.get("/api/periods", kind=k)
        self.assertEqual(self.hub.hub.total_changes, before)


if __name__ == "__main__":
    unittest.main()
