from __future__ import annotations

import json
import os
import time
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import engine
from tests.test_core_engine import TAX, txn


def chk(cur=100000, avail=None):
    return [{"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": cur,
             "available_cents": cur if avail is None else avail, "limit_cents": None}]


def check(r, cid):
    return next(c for c in r["checks"] if c["id"] == cid)


class ReconcileOnThisBank(unittest.TestCase):

    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def rows(self, late=True):
        t = txn(date(2030, 6, 10), -5000, "A", "groceries")
        t["updated_at"] = "2030-06-13T11:00:00+00:00" if late else "2030-06-10T11:00:00+00:00"
        return [t, txn(date(2030, 6, 2), 50000, "Pay", "income.pay")]

    def test_a_row_posted_days_after_its_date_is_not_a_mismatch(self):
        hist = {"chk": [{"fetched_at": "2030-06-12T14:00:00+00:00", "current_cents": 105000}]}
        r = engine.reconcile(self.rows(), chk(), TAX, date(2030, 6, 15), history=hist)
        self.assertTrue(check(r, "balances")["ok"], check(r, "balances"))
        r = engine.reconcile(self.rows(late=False), chk(), TAX, date(2030, 6, 15), history=hist)
        self.assertTrue(check(r, "balances")["ok"], check(r, "balances"))
        self.assertIn("notes: 1 snapshots on 1 accounts matched 2-3 days behind", check(r, "balances")["detail"])
        r = engine.reconcile(self.rows(late=False), chk(), TAX, date(2030, 6, 15),
                             history={"chk": [{"fetched_at": "2030-06-14T14:00:00+00:00", "current_cents": 105000}]})
        self.assertFalse(check(r, "balances")["ok"])
        self.assertIn("1 off", check(r, "balances")["detail"])
        r = engine.reconcile(self.rows(late=False), chk(), TAX, date(2030, 6, 15),
                             history={"chk": [{"fetched_at": "2030-06-12T14:00:00+00:00", "current_cents": 105000 + 2345}]})
        self.assertFalse(check(r, "balances")["ok"])
        hist["chk"][0]["current_cents"] = 117345
        self.assertFalse(check(engine.reconcile(self.rows(), chk(), TAX, date(2030, 6, 15), history=hist), "balances")["ok"])

    def test_a_fetch_stamp_reads_as_its_stored_day(self):
        self.assertEqual(engine._snapshot_day("2030-06-03T01:10:00+00:00"), date(2030, 6, 3))
        self.assertEqual(engine._snapshot_day("2030-06-03T06:31:00"), date(2030, 6, 3))
        self.assertIsNone(engine._snapshot_day("junk"))

    def test_pending_deposits_explain_available_above_current(self):
        dep = txn(date(2030, 6, 14), 2000, "Refund", "income.other", pending=1)
        r = engine.reconcile(self.rows() + [dep], chk(100000, 102000), TAX, date(2030, 6, 15))
        self.assertTrue(check(r, "signs")["ok"], check(r, "signs"))
        r = engine.reconcile(self.rows(), chk(100000, 102000), TAX, date(2030, 6, 15))
        self.assertFalse(check(r, "signs")["ok"])


from datetime import timedelta  # noqa: E402

from moneyhub_oss import bills as billsmod, hubdb, subsuggest  # noqa: E402
from tests.test_api import AS_OF, ServerCase  # noqa: E402


class KeyedEngine(unittest.TestCase):
    def test_occurrences_follow_the_anchor_and_stop_at_the_end_date(self):
        b = {"next_date": "2030-01-31", "cadence": "monthly", "ends_on": "2030-05-15"}
        got = billsmod.occurrences(b, date(2030, 1, 1), date(2030, 12, 31), date(2030, 1, 10))
        self.assertEqual([d.isoformat() for d in got], ["2030-01-31", "2030-02-28", "2030-03-31", "2030-04-30"])
        w = {"next_date": "2030-06-03", "cadence": "weekly"}
        self.assertEqual(len(billsmod.occurrences(w, date(2030, 6, 1), date(2030, 6, 30), date(2030, 6, 1))), 4)
        y = {"next_date": "2031-02-10", "cadence": "yearly"}
        self.assertEqual(billsmod.occurrences(y, date(2030, 6, 1), date(2030, 12, 31), date(2030, 6, 1)), [])

    def test_a_posted_charge_pays_its_cycle_once(self):
        b = {"label": "Promptly", "amount_cents": 2000, "next_date": "2030-05-02", "cadence": "monthly", "match_key": "promptly"}
        paid = [txn(date(2030, 5, 1), -2000, "Promptly", "subscriptions.tech.software", tid="p1")]
        st = billsmod.keyed_status(b, paid, {}, date(2030, 5, 10))
        self.assertEqual((st["next_expected"], st["late"], st["last_charge"]), ("2030-06-02", False, "2030-05-01"))
        st = billsmod.keyed_status(b, [], {}, date(2030, 5, 4))
        self.assertEqual((st["next_expected"], st["late"]), ("2030-05-02", True))
        st = billsmod.keyed_status(b, [], {}, date(2030, 5, 20))
        self.assertEqual(st["next_expected"], "2030-06-02")
        small = [txn(date(2030, 5, 1), -300, "Promptly", "subscriptions.tech.software", tid="p2")]
        self.assertEqual(billsmod.keyed_status(b, small, {}, date(2030, 5, 3))["next_expected"], "2030-05-02")
        pend = [txn(date(2030, 5, 2), -2000, "Promptly", "subscriptions.tech.software", pending=1, tid="p3")]
        self.assertEqual(billsmod.keyed_status(b, pend, {}, date(2030, 5, 2))["next_expected"], "2030-06-02")

    def test_an_ended_plan_counts_nowhere(self):
        b = {"label": "Lyra", "amount_cents": 1500, "next_date": "2030-05-12", "cadence": "monthly", "ends_on": "2030-06-12"}
        self.assertFalse(billsmod.keyed_status(b, [], {}, date(2030, 6, 1))["ended"])
        st = billsmod.keyed_status(b, [], {}, date(2030, 6, 20))
        self.assertTrue(st["ended"])
        self.assertIsNone(st["next_expected"])
        self.assertFalse(engine.counts_as_due({"ended": True, "status": None}))


class KeyedMatching(unittest.TestCase):

    def series(self):
        return [{"series_key": "streamflix|out", "merchant_key": "streamflix", "merchant": "Streamflix", "kind": "subscription", "active": True,
                 "typical_cents": 1599, "due_day": 9, "cadence": "monthly", "occurrences": 12, "variable": False, "next_expected": "2030-07-09",
                 "category": "subscriptions.media.streaming", "last_seen": "2030-06-09", "first_seen": "2029-06-09"}]

    def test_a_list_bill_is_not_keyed_and_a_keyed_plan_needs_its_name(self):
        rows = [{"id": 1, "label": "Streamflix", "due_day": 9, "amount_cents": 1599, "active": 1},
                {"id": 2, "label": "Muselink", "due_day": 12, "amount_cents": 1500, "active": 1, "kind": "subscription", "cadence": "monthly",
                 "next_date": "2030-06-12"}]
        r = billsmod.reconcile_bills(rows, self.series(), {"streamflix": "Streamflix STREAMFLIX.COM"})
        by = {b["id"]: b for b in r["bills"]}
        self.assertTrue(by[1]["matched"] and not by[1]["keyed"])
        self.assertFalse(by[2]["matched"])
        self.assertTrue(by[2]["keyed"])
        billsmod.apply_keyed(r, self.series(), [], {}, date(2030, 6, 15))
        self.assertNotIn("keyed_bill_id", self.series()[0])
        self.assertEqual((by[2]["next_expected"], by[2]["late"]), ("2030-06-12", True))


class KeyedApi(ServerCase):
    def bars(self, period="year"):
        st, b, _ = self.req("GET", f"/api/category-bars?period={period}")
        self.assertEqual(st, 200)
        return b

    def due(self, b, label):
        tops = [n for n in b["nodes"] if "." not in n]
        return [x for n in tops for x in b["nodes"][n].get("due", []) if x["label"] == label]

    def test_1_a_keyed_plan_with_no_series_projects_from_its_last_charge(self):
        st, row, _ = self.req("POST", "/api/bills", {"label": "Promptly", "amount_cents": 2000, "kind": "subscription", "cadence": "monthly",
                                                      "next_date": (AS_OF - timedelta(days=14)).isoformat(), "tags": ["work"],
                                                      "category": "subscriptions.tech.software", "paid_from": "card"})
        self.assertEqual(st, 201, row)
        self.assertEqual((row["state"], row["tags"], row["cadence"]), ("confirmed", "work", "monthly"))
        _, r, _ = self.req("GET", "/api/recurring")
        k = next(x for x in r["keyed"] if x["bill_id"] == row["id"])
        nxt = billsmod.nth(AS_OF - timedelta(days=14), "monthly", 1).isoformat()
        self.assertEqual((k["next_expected"], k["last_charge"], k["tags"], k["estimate"]), (nxt, (AS_OF - timedelta(days=14)).isoformat(), ["work"], False))
        self.assertTrue(all(d >= nxt for d in k["dates"]) and len(k["dates"]) >= 2)
        year = self.due(self.bars("year"), "Promptly")
        self.assertEqual(len(year), 6)
        self.assertTrue(all(x["cents"] == 2000 and not x["estimate"] for x in year))
        self.assertEqual(self.due(self.bars("month"), "Promptly"), [])
        st, _, _ = self.req("PATCH", f"/api/bills/{row['id']}", {"ends_on": "2030-09-15"})
        self.assertEqual(st, 200)
        self.assertEqual(len(self.due(self.bars("year"), "Promptly")), 3)
        self.req("PATCH", f"/api/bills/{row['id']}", {"amount_cents": 2500})
        self.assertTrue(all(x["cents"] == 2500 for x in self.due(self.bars("year"), "Promptly")))
        self.assertEqual(self.req("PATCH", f"/api/bills/{row['id']}", {"cadence": "fortnightly"})[0], 400)
        self.assertEqual(self.req("PATCH", f"/api/bills/{row['id']}", {"ends_on": "2030-02-30"})[0], 400)
        self.assertEqual(self.req("PATCH", f"/api/bills/{row['id']}", {"tags": ["no spaces allowed"]})[0], 400)
        self.req("DELETE", f"/api/bills/{row['id']}")

    def test_2_a_keyed_plan_on_a_detected_series_takes_your_amount_and_kind(self):
        _, before, _ = self.req("GET", "/api/subscriptions")
        st, row, _ = self.req("POST", "/api/bills", {"label": "Fiberline", "amount_cents": 7500, "kind": "subscription", "cadence": "monthly", "tags": "work"})
        self.assertEqual(st, 201)
        _, r, _ = self.req("GET", "/api/recurring")
        b = next(x for x in r["bills"] if x["id"] == row["id"])
        self.assertTrue(b["matched"] and b["keyed"])
        s = next(x for x in r["series"] if x["series_key"] == b["series_key"])
        self.assertEqual((s["typical_cents"], s["kind"], s["detected_kind"]), (7500, "subscription", "bill"))
        self.assertEqual(r["keyed"], [])
        due = self.due(self.bars("year"), s["merchant"])
        self.assertTrue(due and all(x["cents"] == 7500 for x in due))
        _, after, _ = self.req("GET", "/api/subscriptions")
        self.assertEqual(after["summary"]["count"], before["summary"]["count"] + 1)
        self.assertTrue(next(v for v in after["active"] if v["series_key"] == s["series_key"])["keyed"])
        self.req("PATCH", f"/api/bills/{row['id']}", {"ends_on": (AS_OF + timedelta(days=1)).isoformat()})
        _, r, _ = self.req("GET", "/api/recurring")
        s = next(x for x in r["series"] if x["series_key"] == b["series_key"])
        self.assertTrue(s.get("ended") and not s["counted"])
        self.assertFalse(self.due(self.bars("year"), s["merchant"]))
        self.req("DELETE", f"/api/bills/{row['id']}")

    def test_3_a_suggestion_feeds_nothing_until_you_confirm_it(self):
        base = self.bars("year")["due_total_cents"]
        hub = self.srv.app.hub
        with hub.lock:
            n = subsuggest.store(hub.hub, [{"label": "Paperwing", "amount_cents": 1200, "cadence": "monthly", "next_date": (AS_OF + timedelta(days=5)).isoformat(),
                                            "kind": "subscription", "tags": ["work"], "category": "subscriptions.tech.software", "match_key": None,
                                            "basis": "test"}], hubdb.now())
        self.assertEqual(n["added"], 1)
        _, r, _ = self.req("GET", "/api/recurring")
        sug = r["suggested"]
        self.assertEqual([s["label"] for s in sug], ["Paperwing"])
        self.assertEqual(self.bars("year")["due_total_cents"], base)
        _, home, _ = self.req("GET", "/api/home")
        self.assertEqual(home["action"]["kind"], "subs")
        st, res, _ = self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sug[0]["id"], "ok": True, "amount_cents": 1300}]})
        self.assertEqual((st, res["confirmed"]), (200, 1))
        self.assertEqual(self.bars("year")["due_total_cents"], base + 7 * 1300)
        _, r, _ = self.req("GET", "/api/recurring")
        self.assertEqual(r["suggested"], [])
        st, _, _ = self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": b["id"], "state": b["state"], "amount_cents": b["amount_cents"]} for b in res["before"]]})
        self.assertEqual(st, 200)
        self.assertEqual(self.bars("year")["due_total_cents"], base)
        sid = sug[0]["id"]
        self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": False}]})
        with hub.lock:
            again = subsuggest.store(hub.hub, [{"label": "Paperwing", "amount_cents": 1200, "cadence": "monthly", "next_date": "2030-06-20"}], hubdb.now())
        self.assertEqual(again["added"], 0)
        self.assertEqual(self.req("POST", "/api/subscriptions/confirm", {"items": []})[0], 400)
        self.assertEqual(self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": 99999, "ok": True}]})[0], 404)
        self.assertEqual(self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": True, "amount_cents": 0}]})[0], 400)
        self.assertEqual(self.money_db.read_bytes(), self.money_sha)


class Suggest(ServerCase):
    def test_evidence_and_seeds(self):
        d = self.srv.app.hub.data()
        seeds = [{"label": "Lyra", "amount_cents": 1500, "cadence": "monthly", "next_date": "2030-06-12", "ends_on": "2030-11-12", "tags": ["work"], "said": "2030-06-15"},
                 {"label": "Notewise Writer", "amount_cents": 2000, "match": ["notewise"], "tags": ["work"]},
                 {"label": "No price", "match": ["nothing"]},
                 {"label": "Ask me", "ask_amount": True, "match": ["tunebox"]}]
        rec = [dict(r, category="subscriptions.tech.cloud") for r in d["recurring"] if r["kind"] == "subscription" and r["active"]]
        plain = {r["label"]: r for r in subsuggest.suggest(d["txns"], rec, d["tax"], d["as_of"], [])}
        self.assertTrue(plain, "the detected series are evidence on their own")
        self.assertTrue(all("detected as a plan" in r["basis"] and r["tags"] == [] for r in plain.values()))
        rows = subsuggest.suggest(d["txns"], rec, d["tax"], d["as_of"], seeds)
        by = {r["label"]: r for r in rows}
        self.assertEqual((by["Lyra"]["ends_on"], by["Lyra"]["match_key"]), ("2030-11-12", None))
        self.assertEqual((by["Notewise Writer"]["amount_cents"], by["Notewise Writer"]["match_key"]), (2000, "notewise"))
        self.assertNotIn("No price", by)
        self.assertIsNone(by["Ask me"]["amount_cents"])
        self.assertEqual(by["Ask me"]["match_key"], "tunebox")
        self.assertGreaterEqual(by["Ask me"]["next_date"], (d["as_of"] - timedelta(days=5)).isoformat())
        self.assertNotIn("Notewise", by)


import json as _json  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from moneyhub_oss import entries  # noqa: E402


class EntryParse(unittest.TestCase):
    T = date(2030, 6, 15)

    def p(self, text):
        return entries.parse(text, self.T)

    def test_lines_you_would_get(self):
        self.assertEqual(self.p("$12.50 lunch"), {"amount_cents": -1250, "date": "2030-06-15", "note": "lunch"})
        self.assertEqual(self.p("spent 40 on gas yesterday"), {"amount_cents": -4000, "date": "2030-06-14", "note": "gas"})
        self.assertEqual(self.p("cash 20 haircut 6/12")["date"], "2030-06-12")
        self.assertEqual(self.p("got $50 from Sam"), {"amount_cents": 5000, "date": "2030-06-15", "note": "Sam"})
        self.assertEqual(self.p("coffee $4 on tuesday")["date"], "2030-06-11")
        self.assertEqual(self.p("m 7 tacos")["amount_cents"], -700)
        self.assertEqual(self.p("+25 refund shoes")["amount_cents"], 2500)
        self.assertEqual(self.p("5/20 $30 dinner")["date"], "2030-05-20")
        self.assertEqual(self.p("3/14/2030 $30 flowers")["date"], "2030-03-14")

    def test_not_entries(self):
        for text in ("", "how much did I spend", "2 go", "i 5", "s sf", "$0 nothing", "$99999999 house", "12 and 14 tacos", "13/45 $5 x",
                     "$5 on 1/2/2020", "12/20 $30 dinner", "7 tacos"):
            with self.subTest(text=text), self.assertRaises(entries.NotAnEntry):
                self.p(text)

    def test_other_money_is_refused_not_stored_as_dollars(self):
        for text in ("spent 3000 yen on ramen", "paid €20 for lunch", "paid 20€ lunch", "lunch €20", "paid 20 EUR", "$20 CAD", "$20 CAD for lunch", "C$20 lunch",
                     "paid ¥3,000", "spent 50 centavos", "paid 5 canadian dollars tea", "paid 20円", "paid 20 pounds"):
            with self.subTest(text=text), self.assertRaisesRegex(entries.NotAnEntry, "only US dollars"):
                self.p(text)
        for text, cents, note in (("€20 ($22) lunch", -2200, "lunch"), ("$12 pound cake", -1200, "pound cake"), ("2 pounds beef $12", -1200, "pounds beef"),
                                  ("paid 20 dollars for euro adapter", -2000, "euro adapter"), ("paid 20 won ton soup", -2000, "won ton soup"),
                                  ("$40 CAD drawing course", -4000, "CAD drawing course"), ("$20 aud cable", -2000, "aud cable")):
            self.assertEqual((self.p(text)["amount_cents"], self.p(text)["note"]), (cents, note), text)

    def test_cents_and_round_numbers_are_never_saved_as_that_many_dollars(self):
        cases = json.loads((Path(__file__).parent / "data" / "quick-add.json").read_text())
        for text, cents, note in cases["saved"]:
            with self.subTest(text=text):
                self.assertEqual((self.p(text)["amount_cents"], self.p(text)["note"]), (cents, note))
        for text in cases["refused"]:
            with self.subTest(text=text), self.assertRaisesRegex(entries.NotAnEntry, "write the amount in digits"):
                self.p(text)
        with self.assertRaises(entries.NotAnEntry):  # it was $50
            self.p("spent 12:50 lunch")

    def test_a_note_keeps_its_letters(self):
        for text, note in (("spent $4.50 at Café Luna", "Café Luna"), ("$5 Crème brûlée", "Crème brûlée"), ("$5 Joe’s", "Joe’s"), ("$5 Łódź", "Łódź"),
                           ("$5 日本 ramen", "日本 ramen"), ("$5 — tea", "tea"), ("$5 pizza 🍕", "pizza"), ("$5 cafe\u0301", "cafe\u0301")):
            self.assertEqual(self.p(text)["note"], note, text)

    def test_category_guess(self):
        self.assertEqual(entries.guess_category("lunch", -1250, TAX, {}), "dining")
        self.assertEqual(entries.guess_category("gas", -4000, TAX, {}), "transport.gas")
        self.assertEqual(entries.guess_category("Sam", 5000, TAX, {}), "income.other")
        self.assertEqual(entries.guess_category("zzz", -100, TAX, {}), "other")
        self.assertEqual(entries.guess_category("riverbend thing", -100, TAX, {"riverbend apts": {"label": "Riverbend", "category": "rent"}}), "rent")

    def test_a_bank_charge_is_the_entry_once(self):
        e = [{"id": 1, "date": "2030-06-10", "amount_cents": -1250, "note": "lunch taco", "state": "open"},
             {"id": 2, "date": "2030-06-10", "amount_cents": -900, "note": "parking", "state": "open"}]
        bank = [txn(date(2030, 6, 12), -1250, "Taco Spot", "dining", tid="b1"), txn(date(2030, 6, 11), -900, "Meter A", "transport", tid="b2"),
                txn(date(2030, 6, 11), -900, "Meter B", "transport", tid="b3")]
        self.assertEqual(entries.match_bank(e, bank), {1: "b1"})
        rows = entries.raw_rows(e, {1: "b1"})
        self.assertEqual([r["transaction_id"] for r in rows], ["entry:2"])


class EntryApi(ServerCase):
    def test_an_entry_counts_once_and_shows_as_suggested(self):
        _, before, _ = self.req("GET", "/api/spend")
        st, e, _ = self.req("POST", "/api/entries", {"text": "$23.45 haircut cash"})
        self.assertEqual(st, 201, e)
        self.assertEqual((e["amount_cents"], e["category"], e["cat_state"]), (-2345, "personal.hair", "suggested"))
        _, after, _ = self.req("GET", "/api/spend")
        cur = lambda s: next(r["spend_cents"] for r in s["table"] if r["month"] == s["current"])
        self.assertEqual(cur(after), cur(before) + 2345)
        items = self.req("GET", "/api/transactions?limit=50")[1]["items"]
        mine = next(i for i, x in enumerate(items) if x["id"] == f"entry:{e['id']}")
        self.assertTrue(all(x["date"] >= items[mine]["date"] for x in items[:mine]))
        self.assertEqual((items[mine]["account"], items[mine]["entry"], items[mine]["confirmed"]), ("Your entries", True, False))
        _, lst, _ = self.req("GET", "/api/entries")
        self.assertEqual((lst["summary"]["count"], lst["entries"][0]["suggested"], lst["entries"][0]["matched"]), (1, True, False))
        self.assertTrue(self.srv.app.hub.data()["reconcile"]["ok"], [c for c in self.srv.app.hub.data()["reconcile"]["checks"] if not c["ok"]])
        st, _, _ = self.req("PATCH", f"/api/entries/{e['id']}", {"category": "personal"})
        self.assertEqual(st, 200)
        self.assertFalse(self.req("GET", "/api/entries")[1]["entries"][0]["suggested"])
        self.req("PATCH", f"/api/entries/{e['id']}", {"state": "dismissed"})
        self.assertEqual(cur(self.req("GET", "/api/spend")[1]), cur(before))
        self.assertEqual(self.req("POST", "/api/entries", {"text": "how are you"})[0], 400)
        self.assertEqual(self.req("PATCH", "/api/entries/999", {"state": "dismissed"})[0], 404)
        self.assertEqual(self.money_db.read_bytes(), self.money_sha)

    def test_an_entry_the_bank_also_shows_is_matched(self):
        d = self.srv.app.hub.data()
        t = next(t for t in d["txns"] if t["merchant_key"] == "promptly" and t["amount_cents"] < 0)
        _, before, _ = self.req("GET", "/api/spend")
        st, e, _ = self.req("POST", "/api/entries", {"text": f"${-t['amount_cents'] / 100:.2f} promptly {t['date'][5:7].lstrip('0')}/{t['date'][8:10].lstrip('0')}"})
        self.assertEqual(st, 201, e)
        lst = self.req("GET", "/api/entries")[1]
        mine = next(x for x in lst["entries"] if x["id"] == e["id"])
        self.assertTrue(mine["matched"])
        self.assertEqual(mine["transaction_id"], t["transaction_id"])
        self.assertEqual(self.req("GET", "/api/spend")[1]["table"], before["table"])
        self.req("PATCH", f"/api/entries/{e['id']}", {"state": "dismissed"})


class EntryCli(unittest.TestCase):
    def test_entry_add_is_light_dedupes_and_says_when_it_is_not_one(self):
        import tempfile
        from tests.test_api import AS_OF as A
        from moneyhub_oss import fixture
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        fixture.build(root / "money.sqlite", A)
        (root / "hub").mkdir(mode=0o700)
        hubdb.open_hub(root / "hub" / "hub.sqlite").close()
        env = {**os.environ, "MONEYHUB_DATA_DIR": str(root / "hub"), "MONEYHUB_BANK_DB": str(root / "money.sqlite"), "MONEYHUB_TODAY": A.isoformat()}
        run = lambda *a: subprocess.run([sys.executable, "-m", "moneyhub_oss", "entry-add", *a], env=env, capture_output=True, text=True, timeout=60)
        bank = (root / "money.sqlite").read_bytes()
        p = run("--text", "spent $8 on coffee", "--ref", "imsg:abc", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = _json.loads(p.stdout)
        self.assertEqual((out["amount_cents"], out["category"], out["suggested"], out["duplicate"]), (-800, "dining.coffee", True, False))
        p = run("--text", "spent $8 on coffee", "--ref", "imsg:abc", "--json")
        self.assertTrue(_json.loads(p.stdout)["duplicate"])
        p = run("--text", "taxi $30 yesterday", "--ref", "imsg:def", "--today", "2030-06-01", "--json")
        self.assertEqual(_json.loads(p.stdout)["date"], "2030-05-31")
        import resource  # noqa: F401
        p = subprocess.run(["/usr/bin/time", "-f", "%M", sys.executable, "-m", "moneyhub_oss", "entry-add", "--text", "$1 x", "--json"], env=env,
                           capture_output=True, text=True, timeout=60) if Path("/usr/bin/time").exists() else None
        if p is not None:
            self.assertLess(int(p.stderr.strip().splitlines()[-1]) / 1024, 60)
        p = run("--text", "what's waiting", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertFalse(_json.loads(p.stdout)["ok"])
        self.assertEqual((root / "money.sqlite").read_bytes(), bank)
        seed = root / "seed.json"
        seed.write_text(_json.dumps({"subscriptions": [{"label": "Muselink", "amount_cents": 1500, "ends_on": "2030-11-12", "tags": ["work"]}]}))
        seed.chmod(0o644)
        sug = lambda *a: subprocess.run([sys.executable, "-m", "moneyhub_oss", "subs-suggest", "--seed", str(seed), *a], env=env, capture_output=True, text=True, timeout=120)
        self.assertIn("must be 0600", sug().stdout)
        seed.chmod(0o600)
        self.assertIn("proposed=", sug("--dry-run").stdout)
        out = sug().stdout
        self.assertIn("added=", out)
        self.assertNotIn("Muselink", out)
        self.assertIn("added=0", sug().stdout)
        self.assertEqual((root / "money.sqlite").read_bytes(), bank)
        tmp.cleanup()


class EntryAndKeyedEdgeCases(unittest.TestCase):
    T = date(2030, 6, 15)

    def test_thousands_and_a_third_decimal(self):
        p = lambda t: entries.parse(t, self.T)
        self.assertEqual(p("$1,200 rent")["amount_cents"], -120000)
        self.assertEqual(p("$1,200.50 rent")["amount_cents"], -120050)
        self.assertEqual(p("spent 1,200 on rent")["amount_cents"], -120000)
        self.assertEqual(p("$12,50 lunch")["amount_cents"], -1250)
        with self.assertRaises(entries.NotAnEntry):
            p("$12.555 x")

    def test_a_weekday_named_on_that_day_is_today(self):
        self.assertEqual(entries.parse("$12 lunch saturday", self.T)["date"], "2030-06-15")
        self.assertEqual(entries.parse("$12 lunch last saturday", self.T)["date"], "2030-06-08")

    def test_never_a_transfer_card_payment_or_income_twin(self):
        e = [{"id": 1, "date": "2030-06-01", "amount_cents": -10000, "note": "dinner", "state": "open"},
             {"id": 2, "date": "2030-05-26", "amount_cents": -15000, "note": "dinner", "state": "open"},
             {"id": 3, "date": "2030-06-14", "amount_cents": 5000, "note": "Sam", "state": "open"}]
        bank = [dict(txn(date(2030, 6, 2), -10000, "To savings", "transfer.own", tid="t1"), category_primary="TRANSFER_OUT"),
                dict(txn(date(2030, 5, 27), -15000, "Visa payment", "transfer.card_payment", tid="t2"), category_primary="LOAN_PAYMENTS"),
                dict(txn(date(2030, 6, 14), 5000, "Payroll", "income.pay", tid="t3"), category_primary="INCOME")]
        self.assertEqual(entries.match_bank(e, bank), {})
        self.assertEqual(len(entries.raw_rows(e, {})), 3)

    def test_a_thousands_amount_is_never_cut_at_its_comma(self):
        today = date(2030, 6, 15)
        self.assertEqual(entries.parse("$1,200/mo rent", today)["amount_cents"], -120000)
        self.assertEqual(entries.parse("$12/mo gym", today)["amount_cents"], -1200)
        for refused in ("$1,2000 rent", "$1,200rent", "$1,234.567 rent", "spent 1,2000 on rent"):
            with self.assertRaises(entries.NotAnEntry, msg=refused):
                entries.parse(refused, today)
        self.assertEqual(entries.parse("$1,200 rent", today)["amount_cents"], -120000)
        self.assertEqual(entries.parse("$12,50 lunch", today)["amount_cents"], -1250)
        self.assertEqual(entries.parse("$20 dinner 6/1", today)["date"], "2030-06-01")

    def test_a_bad_stored_date_never_takes_the_app_down(self):
        e = [{"id": 1, "date": "2030-02-31", "amount_cents": -100, "note": "x", "state": "open"}]
        self.assertEqual(entries.match_bank(e, []), {})

    def test_a_keyed_plan_claims_the_series_a_list_bill_also_matches(self):
        series = KeyedMatching().series()
        rows = [{"id": 1, "label": "Streamflix", "due_day": 9, "amount_cents": 1599, "active": 1},
                {"id": 2, "label": "Streamflix Premium", "amount_cents": 2299, "active": 1, "kind": "subscription",
                 "cadence": "monthly", "next_date": "2030-07-09", "match_key": "streamflix"}]
        r = billsmod.reconcile_bills(rows, series, {"streamflix": "Streamflix STREAMFLIX.COM"})
        by = {b["id"]: b for b in r["bills"]}
        self.assertTrue(by[1]["matched"] and by[2]["matched"])
        self.assertEqual(by[1]["series_key"], by[2]["series_key"])
        billsmod.apply_keyed(r, series, [], {}, date(2030, 6, 15))
        self.assertEqual(series[0]["typical_cents"], 2299)
        self.assertNotIn(by[2], r["unmatched_bills"])
        safe = engine.safe_to_spend(chk(500000), series, date(2030, 7, 5), r["bills"], payday_hint=date(2030, 7, 20))
        self.assertEqual([b["merchant"] for b in safe["bills"]].count("Streamflix"), 1)
        self.assertEqual(len(safe["bills"]), 1)


class KeyedApiEdgeCases(ServerCase):
    def test_an_impossible_or_future_date_is_refused(self):
        st, e, _ = self.req("POST", "/api/entries", {"text": "$9 parking"})
        self.assertEqual(st, 201)
        for bad in ("2030-02-31", "2031-01-01", "1999-01-01", "junk"):
            self.assertEqual(self.req("PATCH", f"/api/entries/{e['id']}", {"date": bad})[0], 400, bad)
        self.assertEqual(self.req("GET", "/api/spend")[0], 200)
        self.req("PATCH", f"/api/entries/{e['id']}", {"state": "dismissed"})

    def test_a_date_inside_ten_years_but_outside_parse_window_is_refused(self):
        st, e, _ = self.req("POST", "/api/entries", {"text": "$9 parking"})
        self.assertEqual(st, 201)
        old = (AS_OF - timedelta(days=entries.MAX_BACK_DAYS + 1)).isoformat()
        for bad in ("2020-06-14", "2021-01-01", old):
            self.assertEqual(self.req("PATCH", f"/api/entries/{e['id']}", {"date": bad})[0], 400, bad)
        ok = (AS_OF - timedelta(days=entries.MAX_BACK_DAYS)).isoformat()
        self.assertEqual(self.req("PATCH", f"/api/entries/{e['id']}", {"date": ok})[0], 200)
        self.assertEqual(self.req("GET", "/api/spend")[0], 200)
        self.req("PATCH", f"/api/entries/{e['id']}", {"state": "dismissed"})

    def test_a_bad_stored_date_never_takes_a_read_down(self):
        st, e, _ = self.req("POST", "/api/entries", {"text": "$9 parking"})
        self.assertEqual(st, 201)
        hub = self.srv.app.hub
        try:
            for bad in ("2030-02-31", "garbage", "", "2030-13-01", "1900-01-01", "2020-06-14", "2031-01-01"):
                with hub.lock:
                    hub.hub.execute("UPDATE entries SET date=? WHERE id=?", (bad, e["id"]))
                    hub.hub.commit()
                    hub._version += 1
                for path in ("/api/spend", "/api/home", "/api/entries", "/api/category-bars", "/api/periods", "/api/transactions", "/api/recurring"):
                    self.assertEqual(self.req("GET", path)[0], 200, (bad, path))
                with hub.lock:
                    ids = [t["transaction_id"] for t in hub.data()["txns"]]
                self.assertNotIn(f"{entries.ENTRY_PREFIX}{e['id']}", ids, bad)
        finally:
            with hub.lock:
                hub.hub.execute("UPDATE entries SET date=?, state='dismissed' WHERE id=?", (AS_OF.isoformat(), e["id"]))
                hub.hub.commit()
                hub._version += 1

    def test_a_second_save_changes_nothing_undo_restores_and_a_missing_amount_is_refused(self):
        hub = self.srv.app.hub
        with hub.lock:
            subsuggest.store(hub.hub, [{"label": "Inkwell", "amount_cents": 900, "cadence": "monthly", "next_date": "2030-06-25",
                                        "kind": "subscription", "tags": [], "category": "subscriptions.tech.software"}], hubdb.now())
        sid = next(s["id"] for s in self.req("GET", "/api/recurring")[1]["suggested"] if s["label"] == "Inkwell")
        self.assertEqual(self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": True, "amount_cents": None}]})[0], 400)
        r1 = self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": True, "amount_cents": 900}]})[1]
        r2 = self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": True, "amount_cents": 900}]})[1]
        self.assertEqual((r1["changed"], r2["changed"], r2["before"]), (1, 0, []))
        self.req("POST", "/api/subscriptions/confirm", {"items": r1["before"]})
        self.assertIn("Inkwell", [s["label"] for s in self.req("GET", "/api/recurring")[1]["suggested"]])
        self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": False}]})


from tests.test_browser_ux import _Server as _SeededServer  # noqa: E402


class KeyedPlansOnTheSeededList(_SeededServer):

    def test_confirmed_keyed_plans_do_not_double_a_listed_series(self):
        before = self.api("GET", "/api/recurring")
        sb = self.api("GET", "/api/home")["safe"]
        rows = [{"label": "Notewise Writer", "amount_cents": 2000, "cadence": "monthly", "next_date": "2030-07-02", "kind": "subscription",
                 "tags": ["work"], "category": "subscriptions.tech.ai", "match_key": "notewise"},
                {"label": "Pagewise Books", "amount_cents": 299, "cadence": "monthly", "next_date": "2030-07-07", "kind": "subscription",
                 "tags": ["work"], "category": "subscriptions.other", "match_key": "pagewise"}]
        with self.hub.lock:
            subsuggest.store(self.hub.hub, rows, hubdb.now())
        sug = self.api("GET", "/api/recurring")["suggested"]
        self.api("POST", "/api/subscriptions/confirm", {"items": [{"id": s["id"], "ok": True, "amount_cents": s["amount_cents"]} for s in sug]})
        r = self.api("GET", "/api/recurring")
        self.assertEqual(r["keyed"], [])
        names = [b["merchant"] for b in self.api("GET", "/api/home")["safe"]["bills"]]
        self.assertEqual(len(names), len(set(names)), names)
        self.assertEqual(len(self.api("GET", "/api/home")["safe"]["bills"]), sb["bills_count"])
        cx = next(s for s in r["series"] if s["merchant_key"] == "notewise")
        self.assertEqual((cx["typical_cents"], cx["kind"]), (2000, "subscription"))
        self.assertEqual(r["summary"]["subs_count"], before["summary"]["subs_count"] + (0 if cx.get("detected_kind") == "subscription" else 1))
