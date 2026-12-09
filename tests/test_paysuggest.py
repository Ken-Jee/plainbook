from __future__ import annotations

import sqlite3
import unittest
from urllib.parse import quote, urlencode
from datetime import date, timedelta

from moneyhub_oss import engine, fixture, paysuggest, planner
from tests.test_api import ServerCase

AS_OF = date(2030, 6, 15)
_n = iter(range(1, 10**6))


def dep(day: date, dollars: float, name: str, detailed: str = "TRANSFER_IN_OTHER_TRANSFER_IN", pending: int = 0) -> dict:
    return {"transaction_id": f"t{next(_n)}", "account_id": "chk", "date": day.isoformat(), "amount_cents": round(dollars * 100),
            "name": name, "merchant_name": None, "category_primary": detailed.split("_")[0] if not detailed.startswith("TRANSFER")
            else "TRANSFER_IN", "category_detailed": detailed, "pending": pending}


def every(days: int, n: int, last: date, dollars, name: str, detailed: str = "TRANSFER_IN_OTHER_TRANSFER_IN") -> list[dict]:
    amts = dollars if isinstance(dollars, list) else [dollars] * n
    return [dep(last - timedelta(days=days * (n - 1 - i)), amts[i], name, detailed) for i in range(n)]


def monthly(day_of_month: int, n: int, dollars: float, name: str) -> list[dict]:
    out, y, m = [], AS_OF.year, AS_OF.month
    for _ in range(n):
        out.append(dep(date(y, m, day_of_month), dollars, name))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out


def found(raw: list[dict], skip=None) -> list[dict]:
    return paysuggest.suggest(engine.apply_overlays(raw, {}, {}, []), AS_OF, skip)


PAY_FRIDAY = date(2030, 6, 14)


class Detector(unittest.TestCase):
    def test_the_payer_reads_like_a_merchant(self):
        cases = {"Deposit - BRAMBLE BRAMBLE DEPOSIT": "Bramble", "Direct Deposit from Acme Corp": "Acme Corp",
                 "JOHNSON & JOHNSON DIRECT DEP": "Johnson & Johnson", "ACME CORP PAYROLL": "Acme Corp Payroll", "DEPOSIT": "Deposit"}
        for name, want in cases.items():
            t = {"name": name, "merchant_name": None}
            self.assertEqual(planner.pay_label(engine.clean_merchant(name, None), t), want, name)
        self.assertEqual(planner.pay_label("Deposit Bramble Bramble Deposit", {"name": "BRAMBLE", "merchant_name": None}),
                         "Deposit Bramble Bramble Deposit", "a name that is not the bank's own text stays as it is")

    def test_biweekly_deposits_labelled_as_a_transfer_are_found_as_pay(self):
        amts = [1990.12, 2066.15, 1957.79, 1975.90, 1982.55, 1985.16, 1962.84, 1979.00, 2001.10]
        got = found(every(14, 9, PAY_FRIDAY, amts, "Deposit - NORTHWIND NORTHWIND DEPOSIT"))
        self.assertEqual(len(got), 1)
        p = got[0]
        self.assertEqual((p["label"], p["cadence"], p["next"], p["last"]), ("Northwind", "biweekly", "2030-06-28", "2030-06-14"))
        self.assertEqual(p["amount_cents"], 198077)
        self.assertEqual(p["count"], 9)
        self.assertEqual([d["date"] for d in p["deposits"]][:2], ["2030-06-14", "2030-05-31"])
        self.assertFalse(p["payroll_words"])

    def test_weekly_semimonthly_and_monthly_paydays(self):
        weekly = found(every(7, 6, PAY_FRIDAY, 1040.0, "KESTREL GROUP DEPOSIT"))
        self.assertEqual((weekly[0]["cadence"], weekly[0]["next"]), ("weekly", "2030-06-21"))
        semi = [dep(date(2030, m, d), 1500.0, "HARBOR CO DEPOSIT") for m in (3, 4, 5, 6) for d in (15, 28 if m == 2 else 30)
                if date(2030, m, d) <= AS_OF]
        s = found(semi)
        self.assertEqual((s[0]["cadence"], s[0]["next"]), ("semimonthly:15,31", "2030-06-28"), "June 30 is a Sunday: paid the Friday before")
        mon = found(monthly(1, 5, 3200.0, "BLUE OAK PAY DEPOSIT"))
        self.assertEqual((mon[0]["cadence"], mon[0]["next"]), ("monthly", "2030-07-01"))

    def test_transfers_people_cards_refunds_and_one_offs_are_not_pay(self):
        raw = (every(14, 8, PAY_FRIDAY, 500.0, "Transfer from Checking SAV TRF FR OTHER", "TRANSFER_IN_ACCOUNT_TRANSFER")
               + every(14, 8, PAY_FRIDAY, 600.0, "Transfer from JORDAN LEE TFR FR OTHER")
               + every(14, 8, PAY_FRIDAY, 250.0, "ZELLE CR JORDAN LEE", "TRANSFER_IN_TRANSFER_IN_FROM_APPS")
               + every(30, 6, PAY_FRIDAY, 400.0, "PAYMENT RECEIVED", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT")
               + every(14, 6, PAY_FRIDAY, 200.0, "EARNIN", "LOAN_DISBURSEMENTS_EWA")
               + [dep(AS_OF - timedelta(days=20), 14700.0, "IRS TREAS 310 TAX REF", "INCOME_TAX_REFUND")]
               + every(30, 6, PAY_FRIDAY, 0.04, "DIVIDEND", "INCOME_DIVIDENDS")
               + every(14, 6, PAY_FRIDAY, 300.0, "ATM DEPOSIT MAIN ST", "TRANSFER_IN_DEPOSIT"))
        self.assertEqual(found(raw), [])

    def test_a_payer_that_stopped_or_never_settled_is_not_suggested(self):
        stale = every(7, 12, PAY_FRIDAY - timedelta(days=120), 1050.0, "KESTREL GROUP DEPOSIT")
        two = every(14, 2, PAY_FRIDAY, 2000.0, "NEWJOB INC DEPOSIT")
        jumpy = every(14, 6, PAY_FRIDAY, [900.0, 2400.0, 1300.0, 3100.0, 700.0, 2000.0], "SIDE GIGS DEPOSIT")
        uneven = [dep(PAY_FRIDAY - timedelta(days=d), 1500.0, "RANDOM CO DEPOSIT") for d in (0, 9, 30, 33, 61, 80)]
        self.assertEqual(found(stale + two + jumpy + uneven), [])

    def test_payroll_words_tolerate_moving_amounts_and_rank_first(self):
        hourly = every(14, 6, PAY_FRIDAY, [900.0, 1400.0, 1300.0, 1450.0, 1000.0, 1350.0], "ACME CORP PAYROLL")
        steady = every(14, 6, PAY_FRIDAY - timedelta(days=3), 2500.0, "HARBOR CO DEPOSIT")
        got = found(hourly + steady)
        self.assertEqual([p["label"] for p in got], ["Acme Corp Payroll", "Harbor Co"])
        self.assertTrue(got[0]["payroll_words"])
        self.assertEqual(found(hourly + steady, skip={"acme corp payroll|in"})[0]["label"], "Harbor Co")

    def test_deposits_already_tracked_as_pay_are_left_to_the_planner(self):
        raw = every(14, 6, PAY_FRIDAY, 1800.0, "ACME LOGISTICS PAYROLL", "INCOME_WAGES")
        self.assertEqual(len(found(raw)), 1)
        self.assertEqual(found(raw, skip={"acme logistics payroll|in"}), [])


PAYER = "NORTHWIND STAFFING DEPOSIT"


def transfer_labelled_pay(path) -> None:
    """The fixture's paycheck as some banks report it: a plain transfer in, no payroll words. Plus a steady person-to-person
    transfer, a monthly side payer and a one-off tax refund, none of which is the paycheck."""
    with sqlite3.connect(path) as c:
        c.execute("UPDATE transactions SET name=?, category_primary='TRANSFER_IN', category_detailed='TRANSFER_IN_OTHER_TRANSFER_IN' "
                  "WHERE name='ACME LOGISTICS PAYROLL DIR DEP'", (PAYER,))
    for i in range(10):
        fixture.add_charge(path, f"syn_p2p_{i}", AS_OF - timedelta(days=3 + 14 * i), -600.00, "ZELLE CR JORDAN LEE", None,
                           "TRANSFER_IN", "TRANSFER_IN_TRANSFER_IN_FROM_APPS")
    for i in range(6):
        y, m = (AS_OF.year, AS_OF.month - i) if AS_OF.month > i else (AS_OF.year - 1, AS_OF.month - i + 12)
        fixture.add_charge(path, f"syn_side_{i}", date(y, m, 5), -420.00, "LUMEN TUTORING DEPOSIT", None, "TRANSFER_IN",
                           "TRANSFER_IN_OTHER_TRANSFER_IN")
    fixture.add_charge(path, "syn_refund", AS_OF - timedelta(days=40), -3400.00, "IRS TREAS 310 TAX REF", None, "INCOME", "INCOME_TAX_REFUND")


class PaySuggestApi(ServerCase):
    @classmethod
    def edit_bank(cls, path):
        transfer_labelled_pay(path)

    def plan(self):
        st, p, _ = self.req("GET", "/api/planner")
        self.assertEqual(st, 200, p)
        return p

    def typical_income(self):
        st, s, _ = self.req("GET", "/api/spend")
        self.assertEqual(st, 200, s)
        return s["totals"]["typical_income_cents"] or 0

    def test_a_found_paycheck_is_offered_and_once_confirmed_counts_as_pay(self):
        p = self.plan()
        self.assertTrue(p["needs_pay"])
        self.assertEqual(p["columns"], [])
        s = p["pay_suggestion"]
        self.assertEqual((s["label"], s["cadence"], s["next"]), ("Northwind Staffing", "biweekly", "2030-06-28"))
        self.assertTrue(180000 <= s["amount_cents"] <= 190000, s["amount_cents"])
        self.assertLess(self.typical_income(), 10000)

        st, out, _ = self.req("POST", "/api/pay-series", {"match_key": s["merchant_key"], "active": False})
        self.assertEqual(st, 201, out)
        self.assertTrue(out["needs_pay"])
        side = self.plan()["pay_suggestion"]
        self.assertEqual((side["label"], side["cadence"], side["amount_cents"]), ("Lumen Tutoring", "monthly", 42000))
        self.assertLess(self.typical_income(), 10000, "saying no changes nothing else")

        st, out, _ = self.req("POST", "/api/pay-series", {"match_key": s["merchant_key"]})
        self.assertEqual(st, 201, out)
        self.assertFalse(out["needs_pay"])
        q = self.plan()
        self.assertIsNone(q["pay_suggestion"])
        self.assertEqual(q["columns"][0]["payday"], s["next"])
        self.assertEqual(q["columns"][0]["pay_cents"], s["amount_cents"])
        pay = next(x for x in q["pay"] if x["active"])
        self.assertEqual((pay["key"], pay["source"], pay["cadence"], pay["label"]), (s["series_key"], "detected", "biweekly", "Northwind Staffing"))
        self.assertGreater(self.typical_income(), 2 * 180000)
        home = self.req("GET", "/api/home")[1]
        self.assertEqual((home["safe"]["until"], home["safe"]["payday_source"]), ("2030-06-28", "deposits"))
        recon = self.req("GET", "/api/reconcile")[1]
        self.assertTrue(recon["ok"], [c for c in recon["checks"] if not c["ok"]])

        self.assertEqual(self.req("POST", "/api/pay-series", {"match_key": s["merchant_key"]})[0], 404)
        self.assertEqual(self.req("POST", "/api/pay-series", {"match_key": "zelle cr jordan lee"})[0], 404)
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store changed")

        st, out, _ = self.req("PATCH", "/api/merchants/" + quote(s["series_key"]), {"label": "Deposit from my day job"})
        self.assertEqual(st, 200, out)
        pay = next(x for x in self.plan()["pay"] if x["active"])
        self.assertEqual(pay["label"], "Deposit from my day job", "a name the user typed stays as typed")



GIG = "ORCHARD GIG DEPOSIT"


class PickPaychecksApi(ServerCase):
    """The fixture's pay as a transfer, plus a payer with no rhythm: the user ticks the paychecks."""

    @classmethod
    def edit_bank(cls, path):
        transfer_labelled_pay(path)
        for i, ago in enumerate((2, 11, 30, 33, 61)):
            fixture.add_charge(path, f"syn_gig_{i}", AS_OF - timedelta(days=ago), -(700.00 + 10 * i), GIG, None, "TRANSFER_IN", "TRANSFER_IN_OTHER_TRANSFER_IN")

    def picks(self, ids=(), cadence=None):
        q = {"ids": ",".join(ids)} | ({"cadence": cadence} if cadence else {})
        st, p, _ = self.req("GET", "/api/pay-picks?" + urlencode(q))
        self.assertEqual(st, 200, p)
        return p

    def test_ticked_deposits_make_the_paycheck_and_it_counts_for_every_deposit_from_that_payer(self):
        p = self.picks()
        self.assertIsNone(p["pick"])
        dates = [r["date"] for r in p["deposits"]]
        self.assertEqual(dates, sorted(dates, reverse=True), "newest first")
        self.assertTrue(all(r["amount_cents"] > 0 for r in p["deposits"]), "money in only")
        pay = [r for r in p["deposits"] if r["label"] == "Northwind Staffing"]
        self.assertGreaterEqual(len(pay), 6)

        one = self.picks([pay[0]["id"]])["pick"]
        self.assertEqual((one["payers"], one["rhythm"], one["offer"], one["label"]), (1, False, None, "Northwind Staffing"))
        self.assertEqual(one["amount_cents"], pay[0]["amount_cents"])
        side = next(r for r in p["deposits"] if r["label"] == "Lumen Tutoring")
        self.assertEqual(self.picks([pay[0]["id"], side["id"]])["pick"]["payers"], 2)

        ids = [r["id"] for r in pay[:4]]
        got = self.picks(ids)["pick"]
        o = got["offer"]
        self.assertTrue(got["rhythm"])
        self.assertEqual((o["label"], o["cadence"], o["next"]), ("Northwind Staffing", "biweekly", "2030-06-28"))
        sorted_amts = sorted(r["amount_cents"] for r in pay[:4])
        self.assertEqual(o["amount_cents"], (sorted_amts[1] + sorted_amts[2]) // 2, "the amount is the middle of the picks")

        self.assertEqual(self.req("POST", "/api/pay-series", {"match_key": o["merchant_key"], "picks": [pay[0]["id"], side["id"]]})[0], 400)
        self.assertEqual(self.req("POST", "/api/pay-series", {"match_key": "lumen tutoring deposit", "picks": ids})[0], 400)
        st, out, _ = self.req("POST", "/api/pay-series", {"match_key": o["merchant_key"], "picks": ids})
        self.assertEqual(st, 201, out)
        self.assertFalse(out["needs_pay"])
        self.assertEqual(out["pay_series"]["source"], "detected")
        q = self.req("GET", "/api/planner")[1]
        self.assertEqual(q["columns"][0]["payday"], "2030-06-28")
        tx = self.req("GET", "/api/transactions?" + urlencode({"merchant": o["merchant_key"], "limit": "100"}))[1]["items"]
        self.assertTrue(tx and all(t["category"] == paysuggest.INCOME_CATEGORY for t in tx if t["amount_cents"] > 0), "every deposit from that payer is pay")
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store changed")

    def test_no_clear_rhythm_asks_how_often_and_keeps_the_amount_from_the_picks(self):
        side = [r for r in self.picks()["deposits"] if r["label"] == "Lumen Tutoring"]
        ids = [side[0]["id"]]
        self.assertIsNone(self.picks(ids)["pick"]["offer"])
        self.assertEqual(self.req("POST", "/api/pay-series", {"match_key": side[0]["merchant_key"], "picks": ids})[0], 400)
        o = self.picks(ids, "monthly")["pick"]["offer"]
        self.assertEqual((o["label"], o["cadence"], o["amount_cents"]), ("Lumen Tutoring", "monthly", 42000))
        st, out, _ = self.req("POST", "/api/pay-series", {"match_key": side[0]["merchant_key"], "picks": ids, "cadence": "monthly"})
        self.assertEqual(st, 201, out)
        self.assertFalse(out["needs_pay"])
        pay = next(x for x in self.req("GET", "/api/planner")[1]["pay"] if x["label"] == "Lumen Tutoring")
        self.assertEqual((pay["active"], pay["amount_cents"], pay["next"]), (True, 42000, o["next"]))

    def test_when_the_deposits_keep_no_rhythm_the_one_picked_is_kept(self):
        gig = [r for r in self.picks()["deposits"] if r["label"] == "Orchard Gig"]
        ids = [r["id"] for r in gig[:2]]
        got = self.picks(ids)["pick"]
        self.assertEqual((got["rhythm"], got["offer"], got["amount_cents"]), (False, None, 70500))
        st, out, _ = self.req("POST", "/api/pay-series", {"match_key": gig[0]["merchant_key"], "picks": ids, "cadence": "biweekly"})
        self.assertEqual(st, 201, out)
        self.assertFalse(out["needs_pay"])
        pay = [x for x in self.req("GET", "/api/planner")[1]["pay"] if x["label"] == "Orchard Gig"]
        self.assertEqual([(x["source"], x["active"], x["cadence"], x["amount_cents"], x["next"]) for x in pay],
                         [("hand", True, "biweekly", 70500, "2030-06-27")], "the planner sees no rhythm in these deposits, so the picked one is kept")


if __name__ == "__main__":
    unittest.main()
