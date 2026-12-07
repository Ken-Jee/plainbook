from __future__ import annotations

from collections import Counter

from tests.test_api import ServerCase
from tests import test_planner_api as _tpa

PAY = "acme logistics payroll|in"
VISA = "visa signature payment|out"
RENT = "riverbend apartments|out"
POWER = "sunshine power|out"


class DateSweepApi(ServerCase):
    tearDown = _tpa.PlannerApi.tearDown
    plan = _tpa.PlannerApi.plan
    rule = _tpa.PlannerApi.rule
    screens = _tpa.PlannerApi.screens
    assert_agree = _tpa.PlannerApi.assert_agree

    def proj(self):
        hub = self.srv.app.hub
        with hub.lock:
            return hub.data()["projection"]

    def counts(self):
        return Counter(o["key"] for o in self.proj()["occurrences"])

    def occ(self, key):
        return [(o["orig_date"], o["date"]) for o in self.proj()["occurrences"] if o["key"] == key]

    def view(self):
        home, rec, plan = self.screens()
        return {"current": plan["current"], "columns": plan["columns"], "pay": plan["pay"], "safe": home["safe"],
                "home_up": home["upcoming"], "rec_up": rec["upcoming"], "occ": self.proj()["occurrences"]}

    def once(self, name):
        occ = self.proj()["occurrences"]
        for key in {o["key"] for o in occ}:
            mine = [o for o in occ if o["key"] == key]
            self.assertEqual(len({o["orig_date"] for o in mine}), len(mine), f"{name}: {key} nominal date twice")
            if key == PAY:
                self.assertEqual(len({o["date"] for o in mine}), len(mine), f"{name}: two paychecks on one day")
        rows = [(r["key"], r["orig_date"]) for c in [self.plan()["current"]] + self.plan()["columns"] for r in c["bills"]]
        self.assertEqual(len(rows), len(set(rows)), f"{name}: a bill in two columns")

    def run_case(self, name, steps, check):
        views, ids = [self.view()], []
        before = self.counts()
        for body in steps:
            st, out, _ = self.rule(**body)
            self.assertEqual(st, 201, f"{name}: {out}")
            ids.append(out["rule"]["id"])
            views.append(self.view())
        check(before)
        self.once(name)
        self.assert_agree()
        for rid, prior in zip(reversed(ids), reversed(views[:-1])):
            self.assertEqual(self.req("POST", f"/api/series-rules/{rid}/undo", {})[0], 200)
            self.assertEqual(self.view(), prior, f"{name}: undo of rule {rid}")
        for rid, after in zip(ids, views[1:]):
            self.assertEqual(self.req("POST", f"/api/series-rules/{rid}/redo", {})[0], 200)
            self.assertEqual(self.view(), after, f"{name}: redo of rule {rid}")
        for rid in reversed(ids):
            self.req("POST", f"/api/series-rules/{rid}/undo", {})
        self.assertEqual(self.view(), views[0], f"{name}: all undone")

    def test_sweep(self):
        p0 = self.plan()
        self.assertEqual([c["payday"] for c in p0["columns"][:2]], ["2030-06-28", "2030-07-12"])
        pay0 = p0["columns"][0]["pay_cents"]

        def pay_first(day, n_equal=True):
            def check(before):
                p = self.plan()
                self.assertEqual(p["columns"][0]["payday"], day)
                self.assertEqual(p["columns"][0]["pay_cents"], pay0)
                self.assertEqual(p["current"]["until"], day)
                after = self.counts()
                self.assertEqual({k: v for k, v in after.items() if k != PAY}, {k: v for k, v in before.items() if k != PAY})
                if n_equal:
                    self.assertEqual(after[PAY], before[PAY])
                else:
                    self.assertGreaterEqual(after[PAY], before[PAY])
            return check

        def bill_at(key, orig, shown):
            def check(before):
                occ = self.occ(key)
                self.assertEqual(sum(1 for _, d in occ if d == shown), 1)
                self.assertIn(shown, [d for _, d in occ])
                after = self.counts()
                self.assertEqual({k: v for k, v in after.items() if k != key}, {k: v for k, v in before.items() if k != key})
                self.assertEqual(after[key], before[key])
            return check

        cases = [
            ("pay: From now on, next payday 1 day earlier", [dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-06-27")],
             pay_first("2030-06-27")),
            ("pay: From now on, next payday 3 days earlier", [dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-06-25")],
             pay_first("2030-06-25", n_equal=False)),
            ("pay: From now on, next payday later across the month end", [dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-07-01")],
             pay_first("2030-07-01", n_equal=False)),
            ("pay: From now on, the same day", [dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-06-28")],
             pay_first("2030-06-28")),
            ("pay: This one earlier", [dict(series_key=PAY, field="day", scope="one", from_date="2030-06-28", value="2030-06-27")],
             pay_first("2030-06-27")),
            ("pay: This one later", [dict(series_key=PAY, field="day", scope="one", from_date="2030-06-28", value="2030-07-02")],
             pay_first("2030-07-02")),
            ("pay: From now on on a later payday, earlier", [dict(series_key=PAY, field="day", scope="forward", from_date="2030-07-26", value="2030-07-24")],
             lambda b: self.assertEqual([c["payday"] for c in self.plan()["columns"][:4]], ["2030-06-28", "2030-07-12", "2030-07-24", "2030-08-07"])),
            ("pay: From now on on the last payday in the horizon, earlier",
             [dict(series_key=PAY, field="day", scope="forward", from_date="2031-01-10", value="2031-01-08")],
             lambda b: (self.assertEqual(self.occ(PAY)[-1], ("2031-01-08", "2031-01-08")), self.assertEqual(self.counts()[PAY], b[PAY]))),
            ("pay: Repeats Weekly and Date 1 day earlier in one Save",
             [dict(series_key=PAY, field="cadence", scope="forward", from_date="2030-06-28", value="weekly"),
              dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-06-27")],
             lambda b: (self.assertEqual([c["payday"] for c in self.plan()["columns"][:3]], ["2030-06-27", "2030-07-04", "2030-07-11"]),
                        self.assertEqual(next(x for x in self.plan()["pay"] if x["key"] == PAY)["cadence_by_payday"]["2030-06-27"], "weekly"),
                        self.assertEqual(next(x for x in self.plan()["pay"] if x["key"] == PAY)["cadence_in_force"], "weekly"))),
            ("pay: 15th and last, then the last-day payday (Sun 30 Jun, paid Fri 28) moved to the 27th From now on",
             [dict(series_key=PAY, field="cadence", scope="forward", from_date="2030-06-28", value="semimonthly:15,31"),
              dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-30", value="2030-06-27")],
             lambda b: (self.assertEqual([c["payday"] for c in self.plan()["columns"][:4]], ["2030-06-27", "2030-07-15", "2030-07-26", "2030-08-15"]),
                        self.assertEqual(next(x for x in self.plan()["pay"] if x["key"] == PAY)["cadence_in_force"], "semimonthly:15,27"))),
            ("pay: 15th and last, then Weekly from the Sunday payday (stored on Fri 28 Jun)",
             [dict(series_key=PAY, field="cadence", scope="forward", from_date="2030-06-28", value="semimonthly:15,31"),
              dict(series_key=PAY, field="cadence", scope="forward", from_date="2030-06-30", value="weekly")],
             lambda b: (self.assertEqual([c["payday"] for c in self.plan()["columns"][:3]], ["2030-06-28", "2030-07-05", "2030-07-12"]),
                        self.assertEqual([r["from_date"] for r in self.plan()["rules"] if r["value"] == "weekly" and not r["undone_at"]], ["2030-06-28"]),
                        self.assertTrue(all(__import__("datetime").date.fromisoformat(d).weekday() == 4 for _, d in self.occ(PAY))))),
            ("bill: From now on, next one 2 days earlier (bills)", [dict(series_key=RENT, field="day", scope="forward", from_date="2030-07-01", value="2030-06-29")],
             bill_at(RENT, "2030-06-29", "2030-06-29")),
            ("bill: From now on, later", [dict(series_key=POWER, field="day", scope="forward", from_date="2030-07-12", value="2030-07-14")],
             bill_at(POWER, "2030-07-14", "2030-07-14")),
            ("bill: From now on, the same day", [dict(series_key=POWER, field="day", scope="forward", from_date="2030-07-12", value="2030-07-12")],
             bill_at(POWER, "2030-07-12", "2030-07-12")),
            ("bill: This one earlier, across the payday", [dict(series_key=POWER, field="day", scope="one", from_date="2030-07-12", value="2030-07-11")],
             bill_at(POWER, "2030-07-12", "2030-07-11")),
            ("bill: From now on across the payday boundary, the 27th to the 28th (payday)",
             [dict(series_key=VISA, field="day", scope="forward", from_date="2030-06-27", value="2030-06-28")],
             lambda b: (bill_at(VISA, "2030-06-28", "2030-06-28")(b),
                        self.assertNotIn(VISA, [r["key"] for r in self.plan()["current"]["bills"]]),
                        self.assertIn(VISA, [r["key"] for r in self.plan()["columns"][0]["bills"]]))),
            ("bill: From now on on the 1st, back across the month end to the 30th", [dict(series_key=RENT, field="day", scope="forward", from_date="2030-08-01", value="2030-07-30")],
             bill_at(RENT, "2030-07-30", "2030-07-30")),
            ("bill: two From now on Dates, the newest wins", [dict(series_key=POWER, field="day", scope="forward", from_date="2030-07-12", value="2030-07-10"),
                                                              dict(series_key=POWER, field="day", scope="forward", from_date="2030-07-10", value="2030-07-09")],
             bill_at(POWER, "2030-07-09", "2030-07-09")),
            ("bill: Repeats Weekly then a date move", [dict(series_key=POWER, field="cadence", scope="forward", from_date="2030-07-12", value="weekly"),
                                                      dict(series_key=POWER, field="day", scope="forward", from_date="2030-07-19", value="2030-07-18")],
             lambda b: self.assertEqual([d for _, d in self.occ(POWER)][:4], ["2030-07-12", "2030-07-18", "2030-07-25", "2030-08-01"])),
        ]
        for name, steps, check in cases:
            with self.subTest(name):
                self.run_case(name, steps, check)
        self.assertGreaterEqual(len(cases), 19)

    def test_a_forward_date_stays_between_its_neighbours_and_not_before_today(self):
        before = self.view()
        refused = [
            ("past the next payday", dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-07-12"), "2030-07-12"),
            ("before the payday before", dict(series_key=PAY, field="day", scope="forward", from_date="2030-07-12", value="2030-06-28"), "2030-06-28"),
            ("before today", dict(series_key=PAY, field="day", scope="forward", from_date="2030-06-28", value="2030-06-14"), "2030-06-15"),
            ("a bill past its next one", dict(series_key=RENT, field="day", scope="forward", from_date="2030-07-01", value="2030-08-02"), "2030-08-01"),
            ("not a projected date", dict(series_key=RENT, field="day", scope="forward", from_date="2030-07-02", value="2030-07-03"), "projected"),
        ]
        for name, body, word in refused:
            with self.subTest(name):
                st, out, _ = self.rule(**body)
                self.assertEqual(st, 400, (name, out))
                self.assertIn(word, out["error"])
        st, r, _ = self.rule(series_key=RENT, field="day", scope="one", from_date="2030-07-01", value="2030-08-02")
        self.assertEqual(st, 201, r)
        self.req("POST", f"/api/series-rules/{r['rule']['id']}/undo", {})
        st, semi, _ = self.rule(series_key=PAY, field="cadence", scope="forward", from_date="2030-06-28", value="semimonthly:15,31")
        self.assertEqual(st, 201, semi)
        st, out, _ = self.rule(series_key=PAY, field="day", scope="forward", from_date="2030-07-31", value="2030-07-15")
        self.assertEqual(st, 400, out)
        self.req("POST", f"/api/series-rules/{semi['rule']['id']}/undo", {})
        self.assertEqual(self.view(), before)
