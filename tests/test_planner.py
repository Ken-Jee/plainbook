from __future__ import annotations

import copy
import unittest
from datetime import date, timedelta

from moneyhub_oss import engine, planner

AS_OF = date(2030, 6, 15)


def ser(key="rent|out", nxt="2030-07-01", cad="monthly", amt=120000, kind="bill", **kw):
    return {"key": key, "label": key.split("|")[0].title(), "kind": kind, "cadence": cad, "next": nxt, "amount_cents": amt,
            "late": False, "estimate": False, "uncertain": [], "checking": True, "source": "detected", **kw}


_ids = iter(range(1, 10**6))


def rule(field, scope, frm, value=None, key="rent|out", until=None, undone=None, rid=None):
    return {"id": rid or next(_ids), "series_key": key, "field": field, "scope": scope, "from_date": frm, "value": value,
            "until_date": until, "created_at": "2030-06-15T00:00:00+00:00", "undone_at": undone}


def dates(proj, key="rent|out"):
    return [o["date"] for o in proj["occurrences"] if o["key"] == key]


def amounts(proj, key="rent|out"):
    return [o["amount_cents"] for o in proj["occurrences"] if o["key"] == key]


H = date(2030, 10, 31)


class Project(unittest.TestCase):
    def test_no_rules_is_the_detector_sequence_and_a_31st_stays_the_31st(self):
        p = engine.project([ser(nxt="2030-07-31")], [], AS_OF, date(2030, 12, 31))
        self.assertEqual(dates(p), ["2030-07-31", "2030-08-31", "2030-09-30", "2030-10-31", "2030-11-30", "2030-12-31"])
        self.assertEqual(p["series"]["rent|out"]["next"]["date"], "2030-07-31")
        self.assertEqual(p["unresolved"], [])

    def test_one_changes_only_that_date_and_forward_from_it_on(self):
        p = engine.project([ser()], [rule("amount", "one", "2030-08-01", "99000")], AS_OF, H)
        self.assertEqual(amounts(p), [120000, 99000, 120000, 120000])
        p = engine.project([ser()], [rule("amount", "forward", "2030-08-01", "130000")], AS_OF, H)
        self.assertEqual(amounts(p), [120000, 130000, 130000, 130000])
        self.assertEqual(p["series"]["rent|out"]["forward_cents"], 120000)
        p = engine.project([ser()], [rule("amount", "forward", "2030-07-01", "130000")], AS_OF, H)
        self.assertEqual(p["series"]["rent|out"]["forward_cents"], 130000)

    def test_newest_active_rule_wins_and_undo_redo_flip_it(self):
        old = rule("amount", "forward", "2030-07-01", "130000", rid=1)
        new = rule("amount", "one", "2030-08-01", "50000", rid=2)
        p = engine.project([ser()], [new, old], AS_OF, H)
        self.assertEqual(amounts(p), [130000, 50000, 130000, 130000])
        newer = rule("amount", "forward", "2030-06-01", "140000", rid=3)
        self.assertEqual(amounts(engine.project([ser()], [old, new, newer], AS_OF, H)), [140000] * 4)
        undone = dict(newer, undone_at="2030-06-16T00:00:00+00:00")
        self.assertEqual(amounts(engine.project([ser()], [old, new, undone], AS_OF, H)), [130000, 50000, 130000, 130000])
        redone = dict(undone, undone_at=None)
        self.assertEqual(amounts(engine.project([ser()], [old, new, redone], AS_OF, H)), [140000] * 4)

    def test_a_one_rule_follows_its_occurrence_when_the_bank_moves_the_series(self):
        r = rule("amount", "one", "2030-08-03", "5")
        p = engine.project([ser(nxt="2030-07-02")], [r], AS_OF, H)
        self.assertEqual(amounts(p), [120000, 5, 120000, 120000])
        p = engine.project([ser(nxt="2030-07-12")], [r], AS_OF, H)
        self.assertEqual(amounts(p), [120000] * 4)
        p = engine.project([ser(nxt="2030-07-02")], [r, rule("amount", "one", "2030-08-02", "7")], AS_OF, H)
        self.assertEqual(amounts(p)[1], 7)

    def test_until_date_ends_a_forward_rule(self):
        p = engine.project([ser()], [rule("amount", "forward", "2030-08-01", "1", until="2030-09-01")], AS_OF, H)
        self.assertEqual(amounts(p), [120000, 1, 1, 120000])

    def test_skip_one_and_skip_forward(self):
        p = engine.project([ser()], [rule("skip", "one", "2030-08-01", "1")], AS_OF, H)
        self.assertEqual(dates(p), ["2030-07-01", "2030-09-01", "2030-10-01"])
        p = engine.project([ser()], [rule("skip", "forward", "2030-08-01", "1")], AS_OF, H)
        self.assertEqual(dates(p), ["2030-07-01"])
        self.assertEqual(p["series"]["rent|out"]["next"]["date"], "2030-07-01")
        p = engine.project([ser()], [rule("skip", "one", "2030-07-01", "1")], AS_OF, H)
        self.assertEqual(p["series"]["rent|out"]["next"]["date"], "2030-08-01")

    def test_day_one_moves_one_occurrence_and_keeps_its_key(self):
        p = engine.project([ser()], [rule("day", "one", "2030-08-01", "2030-07-29")], AS_OF, H)
        occ = [o for o in p["occurrences"] if o["key"] == "rent|out"]
        self.assertEqual([(o["orig_date"], o["date"]) for o in occ][:2], [("2030-07-01", "2030-07-01"), ("2030-08-01", "2030-07-29")])
        p = engine.project([ser()], [rule("day", "one", "2030-08-01", "2030-07-29"), rule("amount", "one", "2030-08-01", "5")], AS_OF, H)
        self.assertEqual([o["amount_cents"] for o in p["occurrences"] if o["date"] == "2030-07-29"], [5])

    def test_day_forward_reanchors_even_earlier_than_the_old_date(self):
        p = engine.project([ser(nxt="2030-07-03")], [rule("day", "forward", "2030-08-03", "2030-08-01")], AS_OF, H)
        self.assertEqual(dates(p), ["2030-07-03", "2030-08-01", "2030-09-01", "2030-10-01"])
        p = engine.project([ser(nxt="2030-07-03")], [rule("day", "forward", "2030-08-03", "2030-08-20")], AS_OF, H)
        self.assertEqual(dates(p), ["2030-07-03", "2030-08-20", "2030-09-20", "2030-10-20"])

    def test_cadence_forward_changes_the_step_from_its_date_and_until_ends_it(self):
        p = engine.project([ser(nxt="2030-07-01")], [rule("cadence", "forward", "2030-08-01", "quarterly")], AS_OF, date(2031, 3, 1))
        self.assertEqual(dates(p), ["2030-07-01", "2030-08-01", "2030-11-01", "2031-02-01"])
        p = engine.project([ser(nxt="2030-06-20", cad="weekly", amt=1000)],
                           [rule("cadence", "forward", "2030-07-04", "biweekly", until="2030-07-31")], AS_OF, date(2030, 8, 15))
        self.assertEqual(dates(p), ["2030-06-20", "2030-06-27", "2030-07-04", "2030-07-18", "2030-08-01", "2030-08-08", "2030-08-15"])

    def test_a_bad_stored_value_is_ignored_not_fatal(self):
        p = engine.project([ser()], [rule("cadence", "forward", "2030-08-01", "fortnightly"), rule("amount", "one", "2030-08-01", "abc")], AS_OF, H)
        self.assertEqual(amounts(p), [120000] * 4)

    def test_late_occurrence_is_kept_once_and_paycheck_and_category_rules_ride_along(self):
        p = engine.project([ser(nxt="2030-06-12", late=True)], [rule("paycheck", "one", "2030-07-12", "paid"),
                                                                  rule("category", "forward", "2030-07-12", "housing")], AS_OF, H)
        occ = [o for o in p["occurrences"] if o["key"] == "rent|out"]
        self.assertEqual(occ[0]["date"], "2030-06-12")
        self.assertTrue(occ[0]["late"])
        self.assertFalse(occ[1]["late"])
        self.assertTrue(occ[1]["paid_early"])
        self.assertEqual([o["category"] for o in occ], [None, "housing", "housing", "housing", "housing"])

    def test_unresolved_rules_and_ends_on(self):
        p = engine.project([ser(ends_on="2030-08-15")], [rule("amount", "one", "2030-07-01", "1", key="gone|out", rid=777)], AS_OF, H)
        self.assertEqual(p["unresolved"], [777])
        self.assertEqual(dates(p), ["2030-07-01", "2030-08-01"])

    def test_semimonthly_and_dates_sequences(self):
        p = engine.project([ser("pay", "2030-06-30", "semimonthly:15,31", 200000, kind="pay")], [], AS_OF, date(2030, 8, 31))
        self.assertEqual(dates(p, "pay"), ["2030-06-28", "2030-07-15", "2030-07-31", "2030-08-15", "2030-08-30"])
        self.assertEqual([o["orig_date"] for o in p["occurrences"]], ["2030-06-30", "2030-07-15", "2030-07-31", "2030-08-15", "2030-08-31"])
        p = engine.project([ser("pay", "2030-06-20", "dates:2030-06-20,2030-07-09,2030-05-01", 1, kind="pay")], [], AS_OF, H)
        self.assertEqual(dates(p, "pay"), ["2030-06-20", "2030-07-09"])


    def test_weekend_paydays_move_to_the_prior_business_day_only_for_day_of_month_pay(self):
        p = engine.project([ser("pay", "2030-07-15", "monthly", 300000, kind="pay")], [], AS_OF, date(2030, 9, 30))
        self.assertEqual(dates(p, "pay"), ["2030-07-15", "2030-08-15", "2030-09-13"])
        p = engine.project([ser("pay", "2030-06-21", "biweekly", 1, kind="pay"), ser("rent|out", "2030-06-30", "monthly")], [], AS_OF, date(2030, 7, 31))
        self.assertEqual(dates(p, "pay"), ["2030-06-21", "2030-07-05", "2030-07-19"])
        self.assertEqual(dates(p), ["2030-06-30", "2030-07-30"])
        p = engine.project([ser("pay", "2030-06-30", "semimonthly:15,31", 200000, kind="pay")],
                           [rule("amount", "one", "2030-06-30", "1", key="pay"), rule("day", "one", "2030-08-31", "2030-09-02", key="pay")],
                           AS_OF, date(2030, 8, 31))
        self.assertEqual(amounts(p, "pay")[0], 1)
        self.assertEqual(dates(p, "pay")[-1], "2030-09-02")
        p = engine.project([ser("pay", "2030-06-30", "monthly", 1, kind="pay")], [rule("cadence", "forward", "2030-08-03", "biweekly", key="pay")],
                           AS_OF, date(2030, 8, 31))
        self.assertEqual(dates(p, "pay"), ["2030-06-28", "2030-07-30", "2030-08-03", "2030-08-17", "2030-08-31"])
        self.assertEqual(planner._prev_payday(date(2030, 1, 15), "monthly", [], date(2030, 9, 14)), date(2030, 9, 13))
        self.assertEqual(planner._prev_payday(date(2030, 1, 15), "monthly", [], date(2030, 9, 12)), date(2030, 8, 15))
        self.assertEqual(planner._prev_payday(date(2030, 1, 15), "semimonthly", [15, 31], date(2030, 9, 1)), date(2030, 8, 30))

    def test_a_cadence_switch_from_a_weekend_day_pays_once_on_the_friday(self):
        pay = lambda: ser("pay", "2030-06-28", "biweekly", 183498, kind="pay")
        shown = lambda p: [(o["date"], o["orig_date"]) for o in p["occurrences"] if o["key"] == "pay"]
        for frm, cad, want in [("2030-06-30", "semimonthly:15,31", [("2030-06-28", "2030-06-30"), ("2030-07-15", "2030-07-15"), ("2030-07-31", "2030-07-31"), ("2030-08-15", "2030-08-15")]),
                               ("2030-07-13", "monthly", [("2030-06-28", "2030-06-28"), ("2030-07-12", "2030-07-13"), ("2030-08-13", "2030-08-13")])]:
            p = engine.project([pay()], [rule("cadence", "forward", frm, cad, key="pay")], AS_OF, date(2030, 8, 20))
            got = shown(p)
            self.assertEqual(got, want, cad)
            self.assertEqual(len({d for d, _ in got}), len(got), cad)
        a = engine.project([pay()], [rule("cadence", "forward", "2030-06-30", "semimonthly:15,31", key="pay")], AS_OF, date(2030, 9, 30))
        b = engine.project([pay()], [rule("cadence", "forward", "2030-06-28", "semimonthly:15,31", key="pay")], AS_OF, date(2030, 9, 30))
        self.assertEqual([(o["date"], o["amount_cents"]) for o in a["occurrences"]], [(o["date"], o["amount_cents"]) for o in b["occurrences"]])
        p = engine.project([pay()], [rule("cadence", "forward", "2030-08-31", "semimonthly:15,31", key="pay")], AS_OF, date(2030, 9, 20))
        self.assertEqual([d for d, _ in shown(p)], ["2030-06-28", "2030-07-12", "2030-07-26", "2030-08-09", "2030-08-23", "2030-08-30", "2030-09-13"])
        p = engine.project([ser("rent|out", "2030-06-28", "biweekly")], [rule("cadence", "forward", "2030-06-30", "monthly")], AS_OF, date(2030, 7, 31))
        self.assertEqual(dates(p), ["2030-06-28", "2030-06-30", "2030-07-30"])

    def test_a_bill_due_on_a_weekend_payday_belongs_to_the_friday_paycheck(self):
        semi = dict(ser("pay", "2030-06-30", "semimonthly:15,31", 200000, kind="pay"), approx=False)
        proj = engine.project([semi, ser("rent|out", "2030-06-29", "monthly", 90000)], [], AS_OF, AS_OF + timedelta(days=planner.HORIZON_DAYS))
        days = planner.paydays(proj, [semi], AS_OF)
        self.assertEqual(days[0]["date"], "2030-06-28")
        planner.assign(proj, days, AS_OF, planner.column_count(days, AS_OF))
        self.assertEqual(next(o for o in proj["occurrences"] if o["key"] == "rent|out")["column"], "2030-06-28")


class PayCadence(unittest.TestCase):
    def test_biweekly_weekly_semimonthly_monthly(self):
        d0 = date(2030, 1, 4)
        self.assertEqual(planner.pay_cadence([d0 + timedelta(days=14 * k) for k in range(6)]), ("biweekly", []))
        self.assertEqual(planner.pay_cadence([d0 + timedelta(days=7 * k) for k in range(6)]), ("weekly", []))
        semi = [date(2030, 1, 1), date(2030, 1, 15), date(2030, 1, 31), date(2030, 2, 15), date(2030, 3, 1), date(2030, 3, 15),
                date(2030, 4, 1), date(2030, 4, 12)]
        self.assertEqual(planner.pay_cadence(semi), ("semimonthly", [1, 15]))
        eom = [date(2030, 1, 15), date(2030, 1, 31), date(2030, 2, 15), date(2030, 2, 28), date(2030, 3, 15), date(2030, 3, 29)]
        self.assertEqual(planner.pay_cadence(eom), ("semimonthly", [15, 31]))
        self.assertEqual(planner.pay_cadence([date(2030, m, 5) for m in range(1, 6)]), ("monthly", []))
        self.assertEqual(planner.pay_cadence([date(2030, 1, 1), date(2030, 1, 2)], "biweekly"), ("biweekly", []))

    def test_pay_series_detected_main_hand_and_needs_pay(self):
        txns = [{"merchant_key": "acme", "amount_cents": 200000 + (k % 2) * 500, "date": (date(2030, 1, 1) if k % 2 == 0 else date(2030, 1, 15)).replace(
            month=1 + k // 2).isoformat(), "pending": 0} for k in range(10)]
        rec = [{"series_key": "acme|in", "merchant_key": "acme", "merchant": "Acme", "kind": "income", "active": True, "cadence": "biweekly",
                "typical_cents": 200000, "next_expected": "2030-06-15", "last_seen": "2030-05-15"},
               {"series_key": "bank|in", "merchant_key": "bank", "merchant": "Interest", "kind": "income", "active": True, "cadence": "monthly",
                "typical_cents": 12, "next_expected": "2030-06-30", "last_seen": "2030-05-31"}]
        pay = planner.pay_series(rec, txns, [], None, AS_OF)
        acme = next(p for p in pay["series"] if p["key"] == "acme|in")
        self.assertEqual((acme["cadence"], acme["next"], acme["active"], acme["approx"]), ("semimonthly:1,15", "2030-07-01", True, True))
        self.assertFalse(next(p for p in pay["series"] if p["key"] == "bank|in")["active"])
        self.assertFalse(pay["needs_pay"])
        off = planner.pay_series(rec, txns, [{"id": 1, "source": "detected", "series_key": "acme|in", "active": 0}], None, AS_OF)
        self.assertTrue(off["needs_pay"])
        hand = planner.pay_series([], [], [{"id": 3, "source": "hand", "label": "New job", "cadence": "biweekly", "anchor_date": "2030-06-21",
                                            "amount_cents": 150000, "active": 1, "days": None}], None, AS_OF)
        self.assertFalse(hand["needs_pay"])
        self.assertEqual((hand["active"][0]["key"], hand["active"][0]["next"]), ("pay:3", "2030-06-21"))
        cal = planner.pay_series([], [], [], {"anchor": "2030-06-07", "cadence": "biweekly"}, AS_OF)
        self.assertTrue(cal["needs_pay"])
        self.assertEqual(cal["active"][0]["next"], "2030-06-21")


def pay(nxt="2030-06-21", amt=200000):
    return ser("pay", nxt, "biweekly", amt, kind="pay", approx=False)


def build(series, rules=(), carry=False, available=150000):
    proj = engine.project(series + [pay()], list(rules), AS_OF, AS_OF + timedelta(days=planner.HORIZON_DAYS))
    pays = [dict(pay(), approx=False)]
    days = planner.paydays(proj, pays, AS_OF)
    n = planner.column_count(days, AS_OF)
    planner.assign(proj, days, AS_OF, n)
    acct = [{"account_id": "chk", "type": "depository", "subtype": "checking", "available_cents": available, "current_cents": available}]
    safe = engine.safe_to_spend(acct, [], AS_OF, [], projection=proj, next_payday=date.fromisoformat(days[0]["date"]))
    plan = planner.build(proj, {"series": pays, "active": pays, "needs_pay": False}, days, safe, [], list(rules), AS_OF, carry, n)
    return proj, safe, plan


class Forecast(unittest.TestCase):
    def test_columns_assignment_and_the_payday_boundary(self):
        proj, safe, plan = build([ser("phone|out", "2030-06-21", amt=6000), ser("gym|out", "2030-06-20", amt=3000),
                                  ser("rent|out", "2030-07-04", amt=120000)])
        self.assertEqual(len(plan["columns"]), 6)
        self.assertEqual([c["payday"] for c in plan["columns"][:3]], ["2030-06-21", "2030-07-05", "2030-07-19"])
        self.assertEqual([r["key"] for r in plan["current"]["bills"]], ["gym|out"])
        self.assertEqual([r["key"] for r in plan["columns"][0]["bills"]], ["phone|out", "rent|out"])
        self.assertEqual(safe["bills_cents"], 3000)
        self.assertEqual(plan["current"]["safe_cents"], 147000)
        c = plan["columns"][0]
        self.assertEqual((c["start_cents"], c["bills_cents"], c["left_cents"], c["state"]), (200000, 126000, 74000, "covered"))
        self.assertTrue(all(ch["ok"] for ch in planner.checks(proj, plan, safe, [])))

    def test_a_bill_of_unknown_amount_is_not_counted_as_zero(self):
        series = [ser("gym|out", "2030-06-20", amt=3000), ser("water|out", "2030-06-19", amt=None), ser("gas|out", "2030-07-08", amt=None), ser("free|out", "2030-06-22", amt=0)]
        proj, safe, plan = build(series, carry=True)
        self.assertEqual((safe["complete"], safe["safe_cents"], safe["bills_cents"], safe["unknown_bills_count"]), (False, None, 3000, 1))
        self.assertEqual((plan["current"]["state"], plan["current"]["safe_cents"], plan["current"]["unknown_bills_count"]), ("incomplete", None, 1))
        self.assertEqual([r["key"] for r in plan["columns"][0]["bills"]], ["free|out"])  # $0 is known
        self.assertTrue(all(ch["ok"] for ch in planner.checks(proj, plan, safe, [])))
        _, _, plan = build(series[2:])
        self.assertEqual([(c["complete"], c["left_cents"], c["unknown_bills_count"]) for c in plan["columns"][:2]], [(True, 200000, 0), (False, None, 1)])
        listed = [{"id": 1, "label": "Water", "due_day": 20, "amount_cents": None}, {"id": 2, "label": "Pass", "keyed": True, "next_expected": "2030-06-20", "amount_cents": None}]
        self.assertEqual([(s["key"], s["amount_cents"]) for s in planner.bill_series([], listed, AS_OF)], [("bill:1", None), ("bill:2", None)])

    def test_short_tight_carry_and_moves(self):
        series = [ser("rent|out", "2030-06-25", amt=210000), ser("car|out", "2030-07-08", amt=185000)]
        _, _, plan = build(series)
        self.assertEqual((plan["columns"][0]["state"], plan["columns"][0]["short_cents"]), ("short", 10000))
        self.assertEqual(plan["columns"][1]["state"], "tight")
        self.assertEqual(plan["short"], {"payday": "2030-06-21", "short_cents": 10000})
        _, _, on = build(series, carry=True)
        self.assertEqual(on["columns"][0]["carry_in_cents"], 150000)
        self.assertEqual(on["columns"][0]["left_cents"], 140000)
        self.assertEqual(on["columns"][1]["carry_in_cents"], 140000)
        proj, safe, moved = build(series, [rule("paycheck", "one", "2030-06-25", "2030-07-05", key="rent|out")])
        self.assertEqual([r["key"] for r in moved["columns"][1]["bills"]], ["rent|out", "car|out"])
        proj, safe, paid = build(series, [rule("paycheck", "one", "2030-06-25", "paid", key="rent|out")])
        self.assertEqual([r["key"] for r in paid["current"]["bills"]], ["rent|out"])
        self.assertEqual(safe["bills_cents"], 210000)
        self.assertTrue(paid["current"]["bills"][0]["paid_early"])
        self.assertTrue(all(ch["ok"] for ch in planner.checks(proj, paid, safe, [])))
        _, _, early = build(series, [rule("paycheck", "forward", "2030-07-08", "-1", key="car|out")])
        self.assertEqual([r["key"] for r in early["columns"][0]["bills"]], ["rent|out", "car|out"])

    def test_one_quiet_suggestion_only_ever_earlier(self):
        series = [ser("rent|out", "2030-07-06", amt=120000), ser("phone|out", "2030-06-22", amt=5000), ser("net|out", "2030-07-07", amt=8000)]
        _, _, plan = build(series)
        s = plan["suggestion"]
        self.assertEqual((s["key"], s["from_payday"], s["to_payday"]), ("rent|out", "2030-07-05", "2030-06-21"))
        self.assertEqual(s["rule_one"], {"series_key": "rent|out", "field": "paycheck", "scope": "one", "from_date": "2030-07-06", "value": "2030-06-21"})
        self.assertEqual(s["rule_forward"]["value"], "-1")
        _, _, heavy_first = build([ser("rent|out", "2030-06-22", amt=120000), ser("net|out", "2030-07-07", amt=8000)])
        self.assertIsNone(next((x for x in [heavy_first["suggestion"]] if x and x["key"] == "rent|out" and x["to_payday"] > "2030-06-21"), None))

    def test_column_count_is_4_to_6(self):
        days = [{"date": (AS_OF + timedelta(days=30 * k)).isoformat()} for k in range(1, 8)]
        self.assertEqual(planner.column_count(days, AS_OF), 4)
        days = [{"date": (AS_OF + timedelta(days=7 * k)).isoformat()} for k in range(1, 30)]
        self.assertEqual(planner.column_count(days, AS_OF), 6)
        self.assertEqual(planner.column_count(days[:3], AS_OF), 2)
        self.assertEqual(planner.column_count([], AS_OF), 0)


class Drift(unittest.TestCase):
    def setUp(self):
        self.rec = [{"series_key": "brainy|out", "merchant_key": "brainy", "merchant": "Brainy", "kind": "subscription", "active": True,
                     "cadence": "monthly", "typical_cents": 2000, "variable": False}]

    def run_at(self, charged, rules=()):
        proj = engine.project([ser("brainy|out", "2030-07-10", amt=2000, kind="subscription")], list(rules), AS_OF, H)
        ch = {"brainy": [{"transaction_id": "t1", "date": "2030-06-10", "amount_cents": -charged}]}
        return planner.drift(self.rec, proj, ch, AS_OF)

    def test_thresholds_both_ten_percent_and_three_dollars(self):
        self.assertEqual(self.run_at(2299), [])
        self.assertEqual(len(self.run_at(2300)), 1)
        self.rec[0]["typical_cents"] = 40000
        proj = engine.project([ser("brainy|out", "2030-07-10", amt=40000, kind="subscription")], [], AS_OF, H)
        ch = {"brainy": [{"transaction_id": "t1", "date": "2030-06-10", "amount_cents": -43900}]}
        self.assertEqual(planner.drift(self.rec, proj, ch, AS_OF), [])

    def test_chip_writes_a_forward_rule_and_accepting_it_clears_it(self):
        d = self.run_at(20000)
        self.assertEqual(d[0]["rule"], {"series_key": "brainy|out", "field": "amount", "scope": "forward", "from_date": "2030-07-10", "value": "20000"})
        r = dict(d[0]["rule"], id=50, until_date=None, created_at="x", undone_at=None)
        self.assertEqual(self.run_at(20000, [r]), [])
        self.rec[0]["variable"] = True
        self.assertEqual(self.run_at(20000), [])


class Checks(unittest.TestCase):

    def setUp(self):
        self.proj, self.safe, self.plan = build([ser("rent|out", "2030-06-25", amt=90000), ser("gym|out", "2030-06-18", amt=3000)],
                                                [rule("amount", "one", "2030-07-25", "95000", key="rent|out")], carry=True)
        self.rec = [{"series_key": "rent|out", "next_expected": "2030-06-25", "next_cents": 90000}]

    def red(self, proj=None, plan=None, safe=None, rec=None):
        out = planner.checks(proj or self.proj, plan or self.plan, safe or self.safe, self.rec if rec is None else rec)
        return [c["id"] for c in out if not c["ok"]]

    def test_baseline_green(self):
        self.assertEqual(self.red(), [])

    def test_each_mutant_turns_only_its_own_check_red(self):
        p = copy.deepcopy(self.proj)
        p["unresolved"] = [9]
        self.assertEqual(self.red(proj=p), ["rules"])
        plan = copy.deepcopy(self.plan)
        plan["columns"][1]["left_cents"] += 100
        plan["columns"][2]["carry_in_cents"] += 100
        plan["columns"][2]["start_cents"] += 100
        plan["columns"][2]["left_cents"] += 100
        for c in plan["columns"][3:]:
            c["carry_in_cents"] += 100
            c["start_cents"] += 100
            c["left_cents"] += 100
        self.assertEqual(self.red(plan=plan), ["planner"])
        rec = [{"series_key": "rent|out", "next_expected": "2030-06-26", "next_cents": 90000}]
        self.assertEqual(self.red(rec=rec), ["projection"])
        plan = copy.deepcopy(self.plan)
        row = plan["columns"][1]["bills"][0]
        row["date"] = "2030-07-24"
        self.assertEqual(self.red(plan=plan), ["projection"])


if __name__ == "__main__":
    unittest.main()
