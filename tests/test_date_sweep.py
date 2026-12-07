from __future__ import annotations

import unittest
from datetime import date

from moneyhub_oss import engine, planner
from tests.test_planner import rule, ser

A = date(2030, 6, 15)


def bw():
    return ser("pay", "2030-06-28", "biweekly", 200000, kind="pay")


def wk():
    return ser("pay", "2030-06-21", "weekly", 50000, kind="pay")


def semi(days="15,31", nxt="2030-06-30"):
    return ser("pay", nxt, f"semimonthly:{days}", 150000, kind="pay")


def bill(nxt, cad="monthly", key="rent|out"):
    return ser(key, nxt, cad, 120000)


P = "pay"
R = "rent|out"
CASES = [
    ("pay biweekly: From now on, next payday 1 day earlier", bw(), [("day", "forward", "2030-06-28", "2030-06-27")], A, "2030-08-31",
     ["2030-06-27", "2030-07-11", "2030-07-25", "2030-08-08", "2030-08-22"]),
    ("pay biweekly: From now on, next payday 4 days earlier", bw(), [("day", "forward", "2030-06-28", "2030-06-24")], A, "2030-08-31",
     ["2030-06-24", "2030-07-08", "2030-07-22", "2030-08-05", "2030-08-19"]),
    ("pay biweekly: From now on, next payday later across the month end", bw(), [("day", "forward", "2030-06-28", "2030-07-01")], A, "2030-08-31",
     ["2030-07-01", "2030-07-15", "2030-07-29", "2030-08-12", "2030-08-26"]),
    ("pay biweekly: From now on, the same day", bw(), [("day", "forward", "2030-06-28", "2030-06-28")], A, "2030-08-31",
     ["2030-06-28", "2030-07-12", "2030-07-26", "2030-08-09", "2030-08-23"]),
    ("pay biweekly: From now on, a later payday earlier", bw(), [("day", "forward", "2030-07-26", "2030-07-24")], A, "2030-08-31",
     ["2030-06-28", "2030-07-12", "2030-07-24", "2030-08-07", "2030-08-21"]),
    ("pay biweekly: This one earlier", bw(), [("day", "one", "2030-06-28", "2030-06-27")], A, "2030-08-31",
     [("2030-06-28", "2030-06-27"), "2030-07-12", "2030-07-26", "2030-08-09", "2030-08-23"]),
    ("pay biweekly: This one later", bw(), [("day", "one", "2030-07-12", "2030-07-15")], A, "2030-08-31",
     ["2030-06-28", ("2030-07-12", "2030-07-15"), "2030-07-26", "2030-08-09", "2030-08-23"]),
    ("pay biweekly: This one, the same day", bw(), [("day", "one", "2030-07-12", "2030-07-12")], A, "2030-08-31",
     ["2030-06-28", "2030-07-12", "2030-07-26", "2030-08-09", "2030-08-23"]),
    ("pay biweekly: From now on on the last payday in the horizon, earlier", bw(), [("day", "forward", "2030-08-23", "2030-08-21")], A, "2030-08-31",
     ["2030-06-28", "2030-07-12", "2030-07-26", "2030-08-09", "2030-08-21"]),
    ("pay biweekly: From now on on the last payday in the horizon, later inside it", bw(), [("day", "forward", "2030-08-23", "2030-08-30")], A, "2030-08-31",
     ["2030-06-28", "2030-07-12", "2030-07-26", "2030-08-09", "2030-08-30"]),
    ("pay biweekly: This one on the last payday, moved past the horizon (kept: nominal day in range)", bw(),
     [("day", "one", "2030-08-23", "2030-09-02")], A, "2030-08-31",
     ["2030-06-28", "2030-07-12", "2030-07-26", "2030-08-09", ("2030-08-23", "2030-09-02")]),
    ("pay weekly: From now on, next payday 1 day earlier", wk(), [("day", "forward", "2030-06-21", "2030-06-20")], A, "2030-07-20",
     ["2030-06-20", "2030-06-27", "2030-07-04", "2030-07-11", "2030-07-18"]),
    ("pay weekly: From now on, later to a Monday", wk(), [("day", "forward", "2030-06-21", "2030-06-24")], A, "2030-07-20",
     ["2030-06-24", "2030-07-01", "2030-07-08", "2030-07-15"]),
    ("pay weekly: This one earlier", wk(), [("day", "one", "2030-06-28", "2030-06-26")], A, "2030-07-06",
     ["2030-06-21", ("2030-06-28", "2030-06-26"), "2030-07-05"]),
    ("pay 15th/last: From now on, the weekend-moved last-day payday to the 27th (weekend)", semi(),
     [("day", "forward", "2030-06-30", "2030-06-27")], A, "2030-08-31",
     ["2030-06-27", "2030-07-15", ("2030-07-27", "2030-07-26"), "2030-08-15", "2030-08-27"]),
    ("pay 15th/last: From now on, the 15th one day earlier", semi(), [("day", "forward", "2030-08-15", "2030-08-14")], A, "2030-08-31",
     [("2030-06-30", "2030-06-28"), "2030-07-15", "2030-07-31", "2030-08-14", ("2030-08-31", "2030-08-30")]),
    ("pay 15th/last: From now on, the 15th later", semi(), [("day", "forward", "2030-07-15", "2030-07-16")], A, "2030-08-31",
     [("2030-06-30", "2030-06-28"), "2030-07-16", "2030-07-31", "2030-08-16", ("2030-08-31", "2030-08-30")]),
    ("pay 15th/last: From now on, the same day", semi(), [("day", "forward", "2030-07-15", "2030-07-15")], A, "2030-08-31",
     [("2030-06-30", "2030-06-28"), "2030-07-15", "2030-07-31", "2030-08-15", ("2030-08-31", "2030-08-30")]),
    ("pay 15th/last: This one on the weekend-moved payday", semi(), [("day", "one", "2030-06-30", "2030-06-27")], A, "2030-07-31",
     [("2030-06-30", "2030-06-27"), "2030-07-15", "2030-07-31"]),
    ("pay 15th/last: a 31 in a 30-day month and February (no edit)", semi(nxt="2030-09-15"), [], date(2030, 9, 1), "2031-03-01",
     [("2030-09-15", "2030-09-13"), "2030-09-30", "2030-10-15", "2030-10-31", "2030-11-15", ("2030-11-30", "2030-11-29"),
      ("2030-12-15", "2030-12-13"), "2030-12-31", "2031-01-15", "2031-01-31", ("2031-02-15", "2031-02-14"), "2031-02-28"]),
    ("pay 15th/last: From now on, the last-day payday to the 30th, through February", semi(nxt="2030-10-31"),
     [("day", "forward", "2030-10-31", "2030-10-30")], date(2030, 10, 1), "2031-03-01",
     ["2030-10-30", ("2030-11-15", "2030-11-15"), ("2030-11-30", "2030-11-29"), ("2030-12-15", "2030-12-13"), "2030-12-30",
      "2031-01-15", "2031-01-30", ("2031-02-15", "2031-02-14"), "2031-02-28"]),
    ("pay 1st/15th: From now on, the 1st to the last day of the month before", semi("1,15", "2030-07-01"),
     [("day", "forward", "2030-07-01", "2030-06-30")], A, "2030-08-31",
     [("2030-06-30", "2030-06-28"), "2030-07-15", "2030-07-30", "2030-08-15", "2030-08-30"]),
    ("pay 1st/15th: From now on, the 15th later", semi("1,15", "2030-07-01"), [("day", "forward", "2030-07-15", "2030-07-17")], A, "2030-08-31",
     ["2030-07-01", "2030-07-17", "2030-08-01", ("2030-08-17", "2030-08-16")]),
    ("pay 1st/15th: This one later", semi("1,15", "2030-07-01"), [("day", "one", "2030-07-15", "2030-07-16")], A, "2030-08-01",
     ["2030-07-01", ("2030-07-15", "2030-07-16"), "2030-08-01"]),
    ("pay monthly: From now on, next payday earlier", ser(P, "2030-07-15", "monthly", 300000, kind="pay"),
     [("day", "forward", "2030-07-15", "2030-07-12")], A, "2030-09-30",
     ["2030-07-12", "2030-08-12", "2030-09-12"]),
    ("pay monthly: From now on later, onto a weekend (paid the Friday before)", ser(P, "2030-07-15", "monthly", 300000, kind="pay"),
     [("day", "forward", "2030-07-15", "2030-07-20")], A, "2030-09-30",
     [("2030-07-20", "2030-07-19"), "2030-08-20", "2030-09-20"]),
    ("bill monthly: From now on, next one 2 days earlier (bills)", bill("2030-07-03"), [("day", "forward", "2030-07-03", "2030-07-01")], A, "2030-09-30",
     ["2030-07-01", "2030-08-01", "2030-09-01"]),
    ("bill monthly: From now on, later", bill("2030-07-03"), [("day", "forward", "2030-07-03", "2030-07-09")], A, "2030-09-30",
     ["2030-07-09", "2030-08-09", "2030-09-09"]),
    ("bill monthly: From now on, the same day", bill("2030-07-03"), [("day", "forward", "2030-07-03", "2030-07-03")], A, "2030-09-30",
     ["2030-07-03", "2030-08-03", "2030-09-03"]),
    ("bill monthly: This one earlier", bill("2030-07-03"), [("day", "one", "2030-08-03", "2030-08-01")], A, "2030-09-30",
     ["2030-07-03", ("2030-08-03", "2030-08-01"), "2030-09-03"]),
    ("bill monthly 31st: no edit, 30-day months and February (non-leap)", bill("2030-12-31"), [], date(2030, 12, 1), "2031-04-30",
     ["2030-12-31", "2031-01-31", "2031-02-28", "2031-03-31", "2031-04-30"]),
    ("bill monthly 31st: no edit, February in a leap year", bill("2032-01-31"), [], date(2032, 1, 1), "2032-03-31",
     ["2032-01-31", "2032-02-29", "2032-03-31"]),
    ("bill monthly 29th: February non-leap and leap", bill("2031-01-29"), [], date(2031, 1, 1), "2032-03-31",
     ["2031-01-29", "2031-02-28", "2031-03-29", "2031-04-29", "2031-05-29", "2031-06-29", "2031-07-29", "2031-08-29", "2031-09-29",
      "2031-10-29", "2031-11-29", "2031-12-29", "2032-01-29", "2032-02-29", "2032-03-29"]),
    ("bill monthly 31st: From now on to the 30th (at a month end)", bill("2030-07-31"), [("day", "forward", "2030-07-31", "2030-07-30")], A, "2030-10-31",
     ["2030-07-30", "2030-08-30", "2030-09-30", "2030-10-30"]),
    ("bill monthly 30th: From now on to the 29th, through February", bill("2031-01-30"), [("day", "forward", "2031-01-30", "2031-01-29")],
     date(2031, 1, 10), "2031-03-31", ["2031-01-29", "2031-02-28", "2031-03-29"]),
    ("bill monthly 31st: From now on across the month end, later to the 1st", bill("2030-07-31"), [("day", "forward", "2030-07-31", "2030-08-01")], A, "2030-10-31",
     ["2030-08-01", "2030-09-01", "2030-10-01"]),
    ("bill monthly 1st: From now on across the month end, earlier to the 31st", bill("2030-08-01"), [("day", "forward", "2030-08-01", "2030-07-31")],
     date(2030, 7, 15), "2030-10-31", ["2030-07-31", "2030-08-31", "2030-09-30", "2030-10-31"]),
    ("bill monthly 31st in a leap February: From now on, the Feb 29 one earlier", bill("2032-02-29"), [("day", "forward", "2032-02-29", "2032-02-27")],
     date(2032, 2, 1), "2032-04-30", ["2032-02-27", "2032-03-27", "2032-04-27"]),
    ("bill monthly: From now on on the last one in the horizon", bill("2030-07-03"), [("day", "forward", "2030-09-03", "2030-09-02")], A, "2030-09-30",
     ["2030-07-03", "2030-08-03", "2030-09-02"]),
    ("bill weekly: From now on, next one earlier", bill("2030-06-20", "weekly"), [("day", "forward", "2030-06-20", "2030-06-18")], A, "2030-07-10",
     ["2030-06-18", "2030-06-25", "2030-07-02", "2030-07-09"]),
    ("bill biweekly: From now on, later across the month end", bill("2030-06-27", "biweekly"), [("day", "forward", "2030-06-27", "2030-07-02")], A, "2030-08-10",
     ["2030-07-02", "2030-07-16", "2030-07-30"]),
    ("bill biweekly: This one a day earlier", bill("2030-06-27", "biweekly"), [("day", "one", "2030-07-11", "2030-07-10")], A, "2030-07-31",
     ["2030-06-27", ("2030-07-11", "2030-07-10"), "2030-07-25"]),
    ("boundary: an old From now on Date from before today keeps its anchor and adds nothing", bill("2030-06-30"),
     [("day", "forward", "2030-06-01", "2030-05-30")], A, "2030-08-31", ["2030-06-30", "2030-07-30", "2030-08-30"]),
    ("boundary: a bill cadence rule starting between today and next starts there", bill("2030-07-01"),
     [("cadence", "forward", "2030-06-20", "weekly")], A, "2030-07-10", ["2030-06-20", "2030-06-27", "2030-07-04"]),
    ("boundary: a cadence rule starting after next leaves the earlier ones", bill("2030-07-01"),
     [("cadence", "forward", "2030-08-01", "weekly")], A, "2030-08-20", ["2030-07-01", "2030-08-01", "2030-08-08", "2030-08-15"]),
    ("boundary: a late occurrence moved earlier From now on stays, once", dict(bill("2030-06-12"), late=True),
     [("day", "forward", "2030-06-12", "2030-06-11")], A, "2030-08-31", ["2030-06-11", "2030-07-11", "2030-08-11"]),
    ("weekend: Weekly from the Friday a Sunday payday is paid on (the API stores the Friday)", semi(),
     [("cadence", "forward", "2030-06-28", "weekly")], A, "2030-07-20", ["2030-06-28", "2030-07-05", "2030-07-12", "2030-07-19"]),
    ("weekend: Every 2 weeks from the Friday a Saturday payday is paid on", semi(nxt="2030-07-15"),
     [("cadence", "forward", "2030-07-26", "biweekly")], A, "2030-08-31", ["2030-07-15", "2030-07-26", "2030-08-09", "2030-08-23"]),
    ("stacked: two From now on Dates on one payday, the newest wins", bw(),
     [("day", "forward", "2030-06-28", "2030-06-27"), ("day", "forward", "2030-06-28", "2030-06-26")], A, "2030-08-31",
     ["2030-06-26", "2030-07-10", "2030-07-24", "2030-08-07", "2030-08-21"]),
    ("stacked: Repeats Weekly and Date earlier in one Save (cadence then date)", bw(),
     [("cadence", "forward", "2030-06-28", "weekly"), ("day", "forward", "2030-06-28", "2030-06-27")], A, "2030-07-20",
     ["2030-06-27", "2030-07-04", "2030-07-11", "2030-07-18"]),
    ("stacked: a Date earlier, then Repeats Weekly from a later payday", bw(),
     [("day", "forward", "2030-06-28", "2030-06-27"), ("cadence", "forward", "2030-07-11", "weekly")], A, "2030-07-31",
     ["2030-06-27", "2030-07-11", "2030-07-18", "2030-07-25"]),
    ("stacked: Weekly, then a later payday moved earlier", bw(),
     [("cadence", "forward", "2030-06-28", "weekly"), ("day", "forward", "2030-07-12", "2030-07-11")], A, "2030-07-31",
     ["2030-06-28", "2030-07-05", "2030-07-11", "2030-07-18", "2030-07-25"]),
    ("stacked: a cadence change to monthly then a date move on a bill", bill("2030-06-20", "weekly"),
     [("cadence", "forward", "2030-06-27", "monthly"), ("day", "forward", "2030-07-27", "2030-07-25")], A, "2030-09-30",
     ["2030-06-20", "2030-06-27", "2030-07-25", "2030-08-25", "2030-09-25"]),
    ("stacked: From now on earlier, then This one on a later payday", bw(),
     [("day", "forward", "2030-06-28", "2030-06-27"), ("day", "one", "2030-07-11", "2030-07-12")], A, "2030-07-31",
     ["2030-06-27", ("2030-07-11", "2030-07-12"), "2030-07-25"]),
    ("stacked: 15th/last, the last day moved then the 15th moved (both kept)", semi(),
     [("day", "forward", "2030-06-30", "2030-06-27"), ("day", "forward", "2030-07-15", "2030-07-11")], A, "2030-08-31",
     ["2030-06-27", "2030-07-11", ("2030-07-27", "2030-07-26"), ("2030-08-11", "2030-08-09"), "2030-08-27"]),
    ("stacked: a skip on the moved payday drops just that one", bw(),
     [("day", "forward", "2030-06-28", "2030-06-27"), ("skip", "one", "2030-06-27", None)], A, "2030-07-31",
     ["2030-07-11", "2030-07-25"]),
]


def build(case):
    _, series, specs, as_of, horizon, want = case
    key = series["key"]
    rules = [rule(f, sc, frm, v, key=key, rid=1000 + i) for i, (f, sc, frm, v) in enumerate(specs)]
    return series, rules, as_of, date.fromisoformat(horizon), [w if isinstance(w, tuple) else (w, w) for w in want]


def shown(proj, key):
    return [(o["orig_date"], o["date"]) for o in proj["occurrences"] if o["key"] == key]


class DateSweep(unittest.TestCase):
    def check_once(self, proj, key, name):
        occ = shown(proj, key)
        self.assertEqual(len({o for o, _ in occ}), len(occ), f"{name}: a nominal date twice")
        self.assertEqual(len({d for _, d in occ}), len(occ), f"{name}: two on one shown day")

    def test_sweep(self):
        for case in CASES:
            name = case[0]
            with self.subTest(name):
                series, rules, as_of, horizon, want = build(case)
                key = series["key"]
                proj = engine.project([series], rules, as_of, horizon)
                self.assertEqual(shown(proj, key), want, name)
                self.check_once(proj, key, name)
                if want:
                    self.assertEqual(proj["series"][key]["next"]["date"], min(w[1] for w in want), name)
                for k in range(len(rules), 0, -1):
                    undone = [dict(r, undone_at="2030-06-15T00:00:00+00:00") if i >= k - 1 else r for i, r in enumerate(rules)]
                    self.assertEqual(engine.project([series], undone, as_of, horizon), engine.project([series], rules[:k - 1], as_of, horizon),
                                     f"{name}: undo of rule {k}")
                    redone = engine.project([series], [dict(r, undone_at=None) for r in undone], as_of, horizon)
                    self.assertEqual(redone, proj, f"{name}: redo of rule {k}")
        self.assertGreaterEqual(len(CASES), 50)

    def test_cadence_reported_on_a_moved_earlier_payday_is_the_regime_it_moved_into(self):
        rs = [rule("cadence", "forward", "2030-06-28", "weekly", key=P, rid=1), rule("day", "forward", "2030-06-28", "2030-06-27", key=P, rid=2)]
        proj = engine.project([bw()], rs, A, date(2030, 7, 20))
        first = proj["occurrences"][0]
        self.assertEqual((first["date"], first["cadence"], first["cadence_value"]), ("2030-06-27", "weekly", "weekly"))
        self.assertEqual(sorted(first["rules"]), [1, 2])
        self.assertEqual(engine.cadence_in_force("biweekly", rs, date(2030, 6, 27)), "weekly")
        rs = [rule("day", "forward", "2030-06-30", "2030-06-27", key=P, rid=3)]
        self.assertEqual(engine.cadence_in_force("semimonthly:15,31", rs, date(2030, 7, 15)), "semimonthly:15,27")
        self.assertEqual(engine.cadence_in_force("semimonthly:15,31", [], date(2030, 7, 15)), "semimonthly:15,31")

    def test_a_semimonthly_date_onto_its_other_day_changes_nothing(self):
        p = engine.project([semi()], [rule("day", "forward", "2030-07-31", "2030-07-15", key=P, rid=9)], A, date(2030, 8, 31))
        self.assertEqual([d for _, d in shown(p, P)], ["2030-06-28", "2030-07-15", "2030-07-31", "2030-08-15", "2030-08-30"])

    def test_keeps_the_paycheck_in_the_planner_and_safe_to_spend(self):
        pay = dict(bw(), approx=False)
        rent = ser("rent|out", "2030-06-26", "monthly", 90000)
        hz = A + __import__("datetime").timedelta(days=planner.HORIZON_DAYS)
        base = engine.project([pay, rent], [], A, hz)
        moved = engine.project([pay, rent], [rule("day", "forward", "2030-06-28", "2030-06-27", key=P, rid=5)], A, hz)
        for proj in (base, moved):
            self.assertEqual(len([o for o in proj["occurrences"] if o["key"] == P]), len([o for o in base["occurrences"] if o["key"] == P]))
            self.assertEqual(len([o for o in proj["occurrences"] if o["key"] == "rent|out"]), len([o for o in base["occurrences"] if o["key"] == "rent|out"]))
        days = planner.paydays(moved, [pay], A)
        self.assertEqual(days[0]["date"], "2030-06-27")
        planner.assign(moved, days, A, planner.column_count(days, A))
        self.assertEqual(next(o for o in moved["occurrences"] if o["key"] == "rent|out")["column"], "current")


if __name__ == "__main__":
    unittest.main()
