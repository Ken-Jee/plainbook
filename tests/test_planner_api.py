from __future__ import annotations

from tests.test_api import ServerCase


class PlannerApi(ServerCase):
    def tearDown(self):
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store changed")
        for r in self.req("GET", "/api/planner")[1]["rules"]:
            if not r["undone_at"]:
                self.req("POST", f"/api/series-rules/{r['id']}/undo", {})

    def plan(self):
        st, p, _ = self.req("GET", "/api/planner")
        self.assertEqual(st, 200, p)
        return p

    def rule(self, **body):
        return self.req("POST", "/api/series-rules", body)

    def screens(self):
        home = self.req("GET", "/api/home")[1]
        rec = self.req("GET", "/api/recurring")[1]
        plan = self.plan()
        return home, rec, plan

    def assert_agree(self):
        home, rec, plan = self.screens()
        cur = sorted((r["key"], r["orig_date"], r["date"], r["amount_cents"]) for r in plan["current"]["bills"])
        safe = sorted((b.get("series_key") or f"bill:{b['bill_id']}", b["orig_date"], b["date"], b["bill_cents"]) for b in home["safe"]["bills"])
        self.assertEqual(cur, safe, "this paycheck = safe to spend")
        self.assertEqual(plan["current"]["safe_cents"], home["safe"]["safe_cents"])
        shown = {(r["key"], r["orig_date"]): (r["date"], r["amount_cents"]) for c in [plan["current"]] + plan["columns"] for r in c["bills"]}
        ups = home["upcoming"] + [u for u in rec["upcoming"] if u.get("key")]
        self.assertTrue(ups)
        for u in ups:
            if (u["key"], u["orig_date"]) in shown:
                self.assertEqual(shown[(u["key"], u["orig_date"])], (u["date"], u["amount_cents"]), u["key"])
        for u in home["upcoming"]:
            twin = next(x for x in rec["upcoming"] if x.get("key") == u["key"])
            self.assertEqual((twin["date"], twin["amount_cents"]), (u["date"], u["amount_cents"]))
        recon = self.req("GET", "/api/reconcile")[1]
        self.assertTrue(recon["ok"], [c for c in recon["checks"] if not c["ok"]])
        self.assertEqual({c["id"] for c in recon["checks"]} >= {"rules", "planner", "projection"}, True)
        return plan

    def test_tomorrow_tile_reads_the_projection_for_keyed_bills_later_dates(self):
        from datetime import date, timedelta
        as_of = date.fromisoformat(self.plan()["as_of"])
        tom = (as_of + timedelta(days=1)).isoformat()
        st, bill, _ = self.req("POST", "/api/bills", {"label": "Keyedweekly", "amount_cents": 1500, "kind": "bill", "cadence": "weekly",
                                                      "next_date": (as_of + timedelta(days=3)).isoformat()})
        self.assertLess(st, 300, bill)
        self.addCleanup(self.req, "DELETE", f"/api/bills/{bill['id']}", {})
        p = self.plan()
        rows = [r for c in [p["current"]] + p["columns"] for r in c["bills"] if r["key"] == f"bill:{bill['id']}"]
        self.assertGreater(len(rows), 2)
        r = rows[2]
        st, a, _ = self.rule(series_key=r["key"], field="day", scope="one", from_date=r["orig_date"], value=tom)
        self.assertEqual(st, 201, a)
        st, b, _ = self.rule(series_key=r["key"], field="amount", scope="one", from_date=r["orig_date"], value=4242)
        self.assertEqual(st, 201, b)
        home = self.req("GET", "/api/home")[1]
        self.assertEqual(home["tomorrow"]["date"], tom)
        mine = [x for x in home["tomorrow"]["bills"] if x.get("bill_id") is not None and f"bill:{x['bill_id']}" == r["key"]]
        self.assertEqual([x["amount_cents"] for x in mine], [4242])
        on_tom = sorted((x["key"], x["amount_cents"]) for c in [self.plan()["current"]] + self.plan()["columns"] for x in c["bills"] if x["date"] == tom)
        tile = sorted(((x.get("series_key") or f"bill:{x['bill_id']}"), x["amount_cents"]) for x in home["tomorrow"]["bills"] if not x["statement"])
        self.assertEqual(tile, on_tom)
        self.req("POST", f"/api/series-rules/{a['rule']['id']}/undo", {})
        home = self.req("GET", "/api/home")[1]
        self.assertFalse([x for x in home["tomorrow"]["bills"] if x.get("bill_id") is not None and f"bill:{x['bill_id']}" == r["key"]])
        st, b2, _ = self.req("POST", "/api/bills", {"label": "Keyedtomorrow", "amount_cents": 1700, "kind": "bill", "cadence": "weekly", "next_date": tom})
        self.addCleanup(self.req, "DELETE", f"/api/bills/{b2['id']}", {})
        mine = lambda h: [x["amount_cents"] for x in h["tomorrow"]["bills"] if x.get("bill_id") == b2["id"]]
        self.assertEqual(mine(self.req("GET", "/api/home")[1]), [1700])
        st, sk, _ = self.rule(series_key=f"bill:{b2['id']}", field="skip", scope="one", from_date=tom)
        self.assertEqual(st, 201, sk)
        self.assertEqual(mine(self.req("GET", "/api/home")[1]), [])
        self.req("POST", f"/api/series-rules/{sk['rule']['id']}/undo", {})
        self.assertEqual(mine(self.req("GET", "/api/home")[1]), [1700])
        st, b3, _ = self.req("POST", "/api/bills", {"label": "Keyedtoday", "amount_cents": 1900, "kind": "bill", "cadence": "weekly",
                                                    "next_date": as_of.isoformat()})
        self.addCleanup(self.req, "DELETE", f"/api/bills/{b3['id']}", {})
        st, mv, _ = self.rule(series_key=f"bill:{b3['id']}", field="day", scope="one", from_date=(as_of + timedelta(days=7)).isoformat(), value=tom)
        self.assertEqual(st, 201, mv)
        self.assertEqual([x["amount_cents"] for x in self.req("GET", "/api/home")[1]["tomorrow"]["bills"] if x.get("bill_id") == b3["id"]], [1900])

    def test_shape(self):
        p = self.plan()
        for k in ("as_of", "carry", "needs_pay", "pay", "current", "columns", "short", "suggestion", "drift", "rules", "basis"):
            self.assertIn(k, p)
        self.assertTrue(p["carry"])
        self.assertEqual(p["columns"][0]["carry_in_cents"], p["current"]["safe_cents"])
        for prev, col in zip(p["columns"], p["columns"][1:]):
            self.assertEqual(col["carry_in_cents"], prev["left_cents"])
        self.assertFalse(p["needs_pay"])
        self.assertTrue(4 <= len(p["columns"]) <= 6)
        c = p["columns"][0]
        for k in ("payday", "next_payday", "pay_cents", "start_cents", "bills_cents", "left_cents", "state", "short_cents", "bills", "estimate"):
            self.assertIn(k, c)
        self.assertIn(c["state"], ("covered", "tight", "short"))
        self.assertEqual(p["current"]["until"], c["payday"])
        row = (p["current"]["bills"] + c["bills"])[0]
        for k in ("key", "label", "date", "orig_date", "amount_cents", "uncertain", "rules", "paycheck", "paid_early"):
            self.assertIn(k, row)
        self.assert_agree()

    def test_every_screen_agrees_after_edits_and_undo(self):
        p = self.plan()
        a = p["current"]["bills"][0]
        b = next(r for r in p["columns"][0]["bills"] if r["key"] != a["key"])
        c = next(r for r in p["columns"][1]["bills"] if r["key"] not in (a["key"], b["key"]))
        r1 = self.rule(series_key=a["key"], field="amount", scope="one", from_date=a["orig_date"], value=a["amount_cents"] + 4321)
        self.assertEqual(r1[0], 201, r1[1])
        self.assertEqual(r1[1]["next"]["amount_cents"], a["amount_cents"] + 4321)
        r2 = self.rule(series_key=b["key"], field="paycheck", scope="one", from_date=b["orig_date"], value="paid")
        self.assertEqual(r2[0], 201, r2[1])
        r3 = self.rule(series_key=c["key"], field="skip", scope="one", from_date=c["orig_date"])
        self.assertEqual(r3[0], 201, r3[1])
        q = self.assert_agree()
        self.assertEqual(q["current"]["safe_cents"], p["current"]["safe_cents"] - 4321 - b["amount_cents"])
        self.assertIn((b["key"], b["orig_date"]), [(r["key"], r["orig_date"]) for r in q["current"]["bills"]])
        self.assertNotIn((c["key"], c["orig_date"]), [(r["key"], r["orig_date"]) for x in q["columns"] for r in x["bills"]])
        for rid in (r1[1]["rule"]["id"], r2[1]["rule"]["id"], r3[1]["rule"]["id"]):
            st, u, _ = self.req("POST", f"/api/series-rules/{rid}/undo", {})
            self.assertEqual(st, 200)
            self.assertTrue(u["rule"]["undone_at"])
        back = self.assert_agree()
        self.assertEqual(back["current"]["safe_cents"], p["current"]["safe_cents"])
        st, redo, _ = self.req("POST", f"/api/series-rules/{r1[1]['rule']['id']}/redo", {})
        self.assertEqual((st, redo["rule"]["undone_at"]), (200, None))
        self.assertEqual(self.plan()["current"]["safe_cents"], p["current"]["safe_cents"] - 4321)
        self.assert_agree()

    def test_forward_amount_and_day_rules_move_coming_up(self):
        home = self.req("GET", "/api/home")[1]
        u = home["upcoming"][0]
        st, r, _ = self.rule(series_key=u["key"], field="amount", scope="forward", from_date=u["orig_date"], value=777)
        self.assertEqual(st, 201, r)
        st, r2, _ = self.rule(series_key=u["key"], field="day", scope="one", from_date=u["orig_date"], value="2030-06-16")
        self.assertEqual(st, 201, r2)
        home2 = self.req("GET", "/api/home")[1]
        moved = next(x for x in home2["upcoming"] if x["key"] == u["key"])
        self.assertEqual((moved["date"], moved["amount_cents"], moved["orig_date"]), ("2030-06-16", 777, u["orig_date"]))
        self.assertEqual(sorted(moved["rules"]), sorted([r["rule"]["id"], r2["rule"]["id"]]))
        series = next(s for s in self.req("GET", "/api/recurring")[1]["series"] if s["series_key"] == u["key"])
        self.assertEqual(series["typical_cents"], 777)
        self.assertIn("detected_typical_cents", series)
        self.assert_agree()

    def test_cadence_and_skip_round_trip_and_undo(self):
        p = self.plan()
        rows = lambda pl, k: sorted((r["orig_date"], r["cadence"]) for c in [pl["current"]] + pl["columns"] for r in c["bills"] if r["key"] == k)
        b = next(r for c in p["columns"] for r in c["bills"] if r["cadence"] == "monthly" and r["source"] == "detected")
        before = rows(p, b["key"])
        self.assertTrue(before and all(c == "monthly" for _, c in before), before)
        st, r, _ = self.rule(series_key=b["key"], field="cadence", scope="forward", from_date=b["orig_date"], value="weekly")
        self.assertEqual(st, 201, r)
        after = rows(self.plan(), b["key"])
        self.assertGreater(len(after), len(before))
        self.assertTrue(all(c == "weekly" for d, c in after if d >= b["orig_date"]), after)
        self.assert_agree()
        self.assertEqual(self.req("POST", f"/api/series-rules/{r['rule']['id']}/undo", {})[0], 200)
        self.assertEqual(rows(self.plan(), b["key"]), before)
        self.assertEqual(self.rule(series_key=b["key"], field="cadence", scope="one", from_date=b["orig_date"], value="weekly")[0], 400)
        self.assertEqual(self.rule(series_key=b["key"], field="cadence", scope="forward", from_date=b["orig_date"], value="semimonthly:15,31")[0], 400)
        pay = p["pay"][0]["key"]
        self.assertEqual(self.rule(series_key=pay, field="cadence", scope="forward", from_date=p["columns"][0]["payday"], value="quarterly")[0], 400)
        st, pr, _ = self.rule(series_key=pay, field="cadence", scope="forward", from_date=p["columns"][0]["payday"], value="semimonthly:15,31")
        self.assertEqual(st, 201, pr)
        semi = self.plan()["columns"]
        self.assertEqual([c["payday"] for c in semi[1:4]], ["2030-07-15", "2030-07-31", "2030-08-15"])
        self.assertTrue(all(pr["rule"]["id"] in c["pay_rules"] for c in semi))
        self.req("POST", f"/api/series-rules/{pr['rule']['id']}/undo", {})
        self.assertEqual([c["payday"] for c in self.plan()["columns"]], [c["payday"] for c in p["columns"]])
        st, sk, _ = self.rule(series_key=b["key"], field="skip", scope="one", from_date=b["orig_date"])
        self.assertEqual(st, 201, sk)
        self.assertEqual(rows(self.plan(), b["key"]), [x for x in before if x[0] != b["orig_date"]])
        self.assert_agree()
        self.req("POST", f"/api/series-rules/{sk['rule']['id']}/undo", {})
        self.assertEqual(rows(self.plan(), b["key"]), before)
        self.assert_agree()

    def test_pay_cadence_in_force_follows_the_rule_and_undo(self):
        p = self.plan()
        pay = p["pay"][0]
        self.assertEqual((pay["cadence"], pay["cadence_in_force"]), ("biweekly", "biweekly"))
        first = p["columns"][0]["payday"]
        self.assertEqual(pay["cadence_by_payday"][first], "biweekly")
        st, r, _ = self.rule(series_key=pay["key"], field="cadence", scope="forward", from_date=first, value="weekly")
        self.assertEqual(st, 201, r)
        q = self.plan()
        wk = next(x for x in q["pay"] if x["key"] == pay["key"])
        self.assertEqual(wk["cadence"], "biweekly")
        self.assertEqual(wk["cadence_in_force"], "weekly")
        days = [c["payday"] for c in q["columns"]]
        self.assertEqual([wk["cadence_by_payday"][d] for d in days], ["weekly"] * len(days))
        self.assertEqual(self.req("POST", f"/api/series-rules/{r['rule']['id']}/undo", {})[0], 200)
        back = next(x for x in self.plan()["pay"] if x["key"] == pay["key"])
        self.assertEqual(back["cadence_in_force"], "biweekly")
        self.assertEqual(set(back["cadence_by_payday"].values()), {"biweekly"})

    def test_validation_and_csrf(self):
        p = self.plan()
        a = (p["current"]["bills"] + p["columns"][0]["bills"])[0]
        cases = [
            ({"series_key": "nope|out", "field": "amount", "scope": "one", "from_date": a["orig_date"], "value": 1}, 404),
            ({"series_key": a["key"], "field": "colour", "scope": "one", "from_date": a["orig_date"], "value": 1}, 400),
            ({"series_key": a["key"], "field": "amount", "scope": "always", "from_date": a["orig_date"], "value": 1}, 400),
            ({"series_key": a["key"], "field": "amount", "scope": "one", "from_date": "2030-13-01", "value": 1}, 400),
            ({"series_key": a["key"], "field": "amount", "scope": "one", "from_date": "2030-06-03", "value": 1}, 400),
            ({"series_key": a["key"], "field": "amount", "scope": "one", "from_date": a["orig_date"], "value": -5}, 400),
            ({"series_key": a["key"], "field": "amount", "scope": "one", "from_date": a["orig_date"]}, 400),
            ({"series_key": a["key"], "field": "cadence", "scope": "one", "from_date": a["orig_date"], "value": "monthly"}, 400),
            ({"series_key": a["key"], "field": "cadence", "scope": "forward", "from_date": a["orig_date"], "value": "semimonthly:1,15"}, 400),
            ({"series_key": a["key"], "field": "paycheck", "scope": "one", "from_date": a["orig_date"], "value": "2030-06-20"}, 400),
            ({"series_key": a["key"], "field": "paycheck", "scope": "forward", "from_date": a["orig_date"], "value": "0"}, 400),
            ({"series_key": a["key"], "field": "category", "scope": "forward", "from_date": a["orig_date"], "value": "no.such"}, 400),
            ({"series_key": a["key"], "field": "skip", "scope": "one", "from_date": a["orig_date"], "value": "x"}, 400),
            ({"series_key": a["key"], "field": "amount", "scope": "one", "from_date": a["orig_date"], "value": 1, "until_date": "2030-12-01"}, 400),
        ]
        for body, code in cases:
            st, out, _ = self.rule(**body)
            self.assertEqual(st, code, (body, out))
        self.assertEqual(self.plan()["rules"], p["rules"])
        st, _, _ = self.req("POST", "/api/series-rules", {"series_key": a["key"], "field": "skip", "scope": "one", "from_date": a["orig_date"]},
                            headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        self.assertEqual(self.req("POST", "/api/series-rules/999999/undo", {})[0], 404)
        ok = self.rule(series_key=a["key"], field="paycheck", scope="one", from_date=a["orig_date"], value=p["columns"][1]["payday"])
        self.assertEqual(ok[0], 201, ok[1])
        self.assertEqual(ok[1]["next"]["column"], p["columns"][1]["payday"])
        self.assertEqual(self.rule(series_key=a["key"], field="paycheck", scope="forward", from_date=a["orig_date"], value="-1")[0], 201)

    def test_pay_edits_on_a_weekend_rolled_payday_key_on_the_nominal_date(self):
        p = self.plan()
        key = p["pay"][0]["key"]
        st, semi, _ = self.rule(series_key=key, field="cadence", scope="forward", from_date=p["columns"][0]["payday"], value="semimonthly:15,31")
        self.assertEqual(st, 201, semi)
        q = self.plan()
        orig = next(x for x in q["pay"] if x["key"] == key)["orig_by_payday"]
        self.assertEqual(orig["2030-09-13"], "2030-09-15")
        self.assertEqual(orig["2030-08-15"], "2030-08-15")
        col = lambda pl, d: next((c for c in pl["columns"] if c["payday"] == d), None)
        self.assertIsNotNone(col(q, "2030-09-13"))
        undo = lambda r: self.assertEqual(self.req("POST", f"/api/series-rules/{r['rule']['id']}/undo", {})[0], 200)
        self.assertEqual(self.rule(series_key=key, field="amount", scope="one", from_date="2030-09-13", value=1)[0], 400)
        st, r, _ = self.rule(series_key=key, field="amount", scope="one", from_date="2030-09-15", value=123400)
        self.assertEqual(st, 201, r)
        a = self.plan()
        self.assertEqual(col(a, "2030-09-13")["pay_cents"], 123400)
        self.assertNotEqual(col(a, "2030-08-15")["pay_cents"], 123400)
        self.assert_agree()
        undo(r)
        st, r, _ = self.rule(series_key=key, field="day", scope="one", from_date="2030-09-15", value="2030-09-12")
        self.assertEqual(st, 201, r)
        days = [c["payday"] for c in self.plan()["columns"]]
        self.assertIn("2030-09-12", days)
        self.assertNotIn("2030-09-13", days)
        undo(r)
        st, r, _ = self.rule(series_key=key, field="skip", scope="one", from_date="2030-09-15")
        self.assertEqual(st, 201, r)
        self.assertNotIn("2030-09-13", [c["payday"] for c in self.plan()["columns"]])
        undo(r)
        st, r, _ = self.rule(series_key=key, field="cadence", scope="forward", from_date="2030-09-15", value="monthly")
        self.assertEqual(st, 201, r)
        m = next(x for x in self.plan()["pay"] if x["key"] == key)["orig_by_payday"]
        after = sorted((d, o) for d, o in m.items() if o >= "2030-09-15")
        self.assertEqual(after[:4], [("2030-09-13", "2030-09-15"), ("2030-10-15", "2030-10-15"), ("2030-11-15", "2030-11-15"),
                                     ("2030-12-13", "2030-12-15")])
        self.assertTrue(all(o[8:] == "15" for _, o in after), after)
        self.assert_agree()
        undo(r)
        undo(semi)

    def legacy_rule(self, key, value, frm):
        hub = self.srv.app.hub
        with hub.lock:
            rid = hub.hub.execute("INSERT INTO series_rules(series_key, field, value, scope, from_date, created_at) VALUES(?,?,?,?,?,?)",
                                  (key, "cadence", value, "forward", frm, "2030-06-15T00:00:00")).lastrowid
            hub._bump()
        return {"rule": {"id": rid}}

    def assert_one_paycheck_each_and_carry(self, plan, key, cents):
        cols = plan["columns"]
        self.assertTrue(cols)
        for c in cols:
            self.assertEqual((c["pay_series"], c["pay_cents"]), ([key], cents), c["payday"])
            self.assertEqual(c["start_cents"], c["pay_cents"] + c["carry_in_cents"], c["payday"])
            self.assertEqual(c["left_cents"], c["start_cents"] - c["bills_cents"], c["payday"])
        for a, b in zip(cols, cols[1:]):
            self.assertEqual(b["carry_in_cents"], a["left_cents"], b["payday"])
        self.assertEqual(len({c["payday"] for c in cols}), len(cols))

    def test_pay_cadence_from_a_weekend_day_is_refused_and_never_doubles_a_paycheck(self):
        p = self.plan()
        key, cents = p["pay"][0]["key"], p["columns"][0]["pay_cents"]
        self.assertEqual([c["payday"] for c in p["columns"][:2]], ["2030-06-28", "2030-07-12"])
        undo = lambda r: self.assertEqual(self.req("POST", f"/api/series-rules/{r['rule']['id']}/undo", {})[0], 200)
        for frm, val, near in [("2030-06-30", "semimonthly:15,31", "2030-06-28"), ("2030-07-13", "monthly", "2030-07-12"),
                               ("2030-06-29", "monthly", "2030-06-28"), ("2030-07-01", "weekly", "2030-06-28")]:
            st, out, _ = self.rule(series_key=key, field="cadence", scope="forward", from_date=frm, value=val)
            self.assertEqual(st, 400, (frm, val, out))
            self.assertIn(near, out["error"], out)
        self.assertEqual(self.plan()["rules"], p["rules"])
        st, r, _ = self.rule(series_key=key, field="cadence", scope="forward", from_date="2030-06-28", value="semimonthly:15,31")
        self.assertEqual(st, 201, r)
        ref = self.plan()
        self.assert_one_paycheck_each_and_carry(ref, key, cents)
        self.assertEqual([c["payday"] for c in ref["columns"][:3]], ["2030-06-28", "2030-07-15", "2030-07-31"])
        self.assert_agree()
        undo(r)
        cols = lambda pl: [(c["payday"], c["pay_cents"], c["carry_in_cents"], c["left_cents"], c["pay_series"]) for c in pl["columns"]]
        r = self.legacy_rule(key, "semimonthly:15,31", "2030-06-30")
        q = self.plan()
        self.assert_one_paycheck_each_and_carry(q, key, cents)
        self.assertEqual(cols(q), cols(ref))
        self.assertEqual(next(x for x in q["pay"] if x["key"] == key)["orig_by_payday"]["2030-06-28"], "2030-06-30")
        self.assert_agree()
        undo(r)
        r = self.legacy_rule(key, "monthly", "2030-07-13")
        m = self.plan()
        self.assert_one_paycheck_each_and_carry(m, key, cents)
        self.assertEqual([c["payday"] for c in m["columns"][:3]], ["2030-06-28", "2030-07-12", "2030-08-13"])
        self.assertEqual(next(x for x in m["pay"] if x["key"] == key)["orig_by_payday"]["2030-07-12"], "2030-07-13")
        self.assert_agree()
        st, a, _ = self.rule(series_key=key, field="amount", scope="one", from_date="2030-07-13", value=111100)
        self.assertEqual(st, 201, a)
        self.assertEqual(next(c for c in self.plan()["columns"] if c["payday"] == "2030-07-12")["pay_cents"], 111100)
        undo(a)
        undo(r)
        self.assertEqual(cols(self.plan()), cols(p))

    def test_reach_monthly_pay_with_a_weekend_rolled_payday(self):
        det = next(x for x in self.plan()["pay"] if x["source"] == "detected" and x["active"])
        self.assertEqual(self.req("POST", "/api/pay-series", {"series_key": det["key"], "active": False})[0], 201)
        st, h, _ = self.req("POST", "/api/pay-series", {"label": "Monthly job", "cadence": "monthly", "anchor_date": "2030-06-15", "amount_cents": 300000})
        self.assertEqual(st, 201, h)
        try:
            q = self.plan()
            key = f"pay:{h['pay_series']['id']}"
            orig = next(x for x in q["pay"] if x["key"] == key)["orig_by_payday"]
            shown = [c["payday"] for c in q["columns"]]
            self.assertIn("2030-09-13", shown)
            self.assertEqual(orig["2030-09-13"], "2030-09-15")
            for d in shown:
                st, r, _ = self.rule(series_key=key, field="amount", scope="one", from_date=orig[d], value=111100)
                self.assertEqual(st, 201, (d, r))
                self.assertEqual(next(c for c in self.plan()["columns"] if c["payday"] == d)["pay_cents"], 111100, d)
                self.req("POST", f"/api/series-rules/{r['rule']['id']}/undo", {})
        finally:
            self.req("PATCH", f"/api/pay-series/{h['pay_series']['id']}", {"active": False})
            self.req("POST", "/api/pay-series", {"series_key": det["key"], "active": True})

    def test_a_paycheck_due_today_is_not_the_next_payday(self):
        p = self.plan()
        first, second = [c["payday"] for c in p["columns"][:2]]
        self.assertEqual(self.rule(series_key=p["pay"][0]["key"], field="day", scope="one", from_date=first, value=p["as_of"])[0], 201)
        self.assertEqual(self.plan()["current"]["until"], second)
        self.assertEqual(self.req("GET", "/api/home")[1]["safe"]["until"], second)

    def test_a_bill_on_the_last_day_of_the_month_is_still_to_come_this_month(self):
        st, bill, _ = self.req("POST", "/api/bills", {"label": "Monthend lessons", "amount_cents": 5000, "kind": "bill", "cadence": "monthly",
                                                      "category": "utilities", "next_date": "2030-06-30"})
        self.assertLess(st, 300, bill)
        self.addCleanup(self.req, "DELETE", f"/api/bills/{bill['id']}", {})
        st, bars, _ = self.req("GET", "/api/category-bars?period=month")
        self.assertIn(("Monthend lessons", "2030-06-30", 5000), [(x["label"], x["date"], x["cents"]) for x in bars["nodes"]["utilities"]["due"]])

    def test_paychecks_hand_entry_detected_off_and_carry(self):
        p = self.plan()
        det = next(x for x in p["pay"] if x["source"] == "detected" and x["active"])
        st, out, _ = self.req("POST", "/api/pay-series", {"series_key": det["key"], "active": False})
        self.assertEqual(st, 201, out)
        self.assertTrue(out["needs_pay"])
        none = self.plan()
        self.assertEqual(none["columns"], [])
        self.assertTrue(self.req("GET", "/api/reconcile")[1]["ok"])
        for bad in ({"cadence": "fortnightly", "anchor_date": "2030-06-20", "amount_cents": 1}, {"cadence": "biweekly", "amount_cents": 1},
                    {"cadence": "semimonthly", "days": [1], "amount_cents": 1}, {"cadence": "weekly", "anchor_date": "2030-06-20", "amount_cents": 0}):
            self.assertEqual(self.req("POST", "/api/pay-series", bad)[0], 400, bad)
        st, h, _ = self.req("POST", "/api/pay-series", {"label": "New job", "cadence": "semimonthly", "days": [15, 31], "amount_cents": 250000})
        self.assertEqual(st, 201, h)
        self.assertFalse(h["needs_pay"])
        q = self.plan()
        self.assertEqual([c["payday"] for c in q["columns"][:3]], ["2030-06-28", "2030-07-15", "2030-07-31"])
        self.assertEqual(q["columns"][0]["pay_cents"], 250000)
        home = self.req("GET", "/api/home")[1]
        self.assertEqual(home["safe"]["until"], "2030-06-28")
        self.assertEqual(home["safe"]["payday_source"], "hand")
        self.assert_agree()
        c = self.plan()
        self.assertTrue(c["carry"])
        self.assertEqual(c["columns"][0]["carry_in_cents"], c["current"]["safe_cents"])
        st, carry, _ = self.req("POST", "/api/planner/carry", {"on": False})
        self.assertEqual((st, carry), (200, {"carry": False}))
        off = self.plan()
        self.assertEqual([x["carry_in_cents"] for x in off["columns"]], [0] * len(off["columns"]))
        self.assertEqual([x["left_cents"] for x in off["columns"]], [x["pay_cents"] - x["bills_cents"] for x in off["columns"]])
        self.assertEqual(self.req("POST", "/api/planner/carry", {"on": "yes"})[0], 400)
        self.assertEqual(self.req("POST", "/api/planner/carry", {"on": True})[:2], (200, {"carry": True}))
        self.assertTrue(self.plan()["carry"])
        hid = h["pay_series"]["id"]
        self.assertEqual(self.req("PATCH", f"/api/pay-series/{hid}", {"amount_cents": 260000})[0], 200)
        self.assertEqual(self.plan()["columns"][0]["pay_cents"], 260000)
        self.assertEqual(self.req("PATCH", f"/api/pay-series/{hid}", {"active": False})[0], 200)
        st, back, _ = self.req("POST", "/api/pay-series", {"series_key": det["key"], "active": True})
        self.assertFalse(back["needs_pay"])
        self.assertEqual(self.req("PATCH", f"/api/pay-series/{back['pay_series']['id']}", {"amount_cents": 5})[0], 400)
        self.assertEqual(self.req("PATCH", "/api/pay-series/99999", {"active": True})[0], 404)
        self.assertEqual(self.plan()["columns"][0]["payday"], p["columns"][0]["payday"])
        self.assert_agree()
