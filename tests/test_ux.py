from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from moneyhub_oss import engine, fixture, hubdb
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.taxonomy import Taxonomy

TAX = Taxonomy.default()
AS_OF = date(2030, 6, 15)
TABLES = {"merchants": "merchant_key", "txn_overrides": "transaction_id", "txn_splits": "transaction_id, part",
          "recurring_marks": "series_key", "bills": "id", "check_marks": "key"}


def txn(d, cents, merchant, cat, tid=None, acct="chk", pending=0):
    key = merchant.lower()
    return {"transaction_id": tid or f"{key}-{d.isoformat()}-{cents}", "account_id": acct, "date": d.isoformat(), "amount_cents": cents,
            "name": merchant.upper(), "merchant_name": merchant, "merchant": merchant, "merchant_key": key, "category": cat,
            "category_source": "plaid", "pending": pending, "pending_transaction_id": None, "role": TAX.role(cat), "confirmed": True}


def spend_all(txns) -> int:
    return sum(-t["amount_cents"] for t in txns if engine.is_spend(t))


class CountsAsDue(unittest.TestCase):
    def test_marks_and_a_charge_after_cancel(self):
        self.assertTrue(engine.counts_as_due({"status": None}))
        self.assertTrue(engine.counts_as_due({"status": "keep"}))
        self.assertFalse(engine.counts_as_due({"status": "notbill"}))
        self.assertFalse(engine.counts_as_due({"status": "cancelled"}))
        self.assertTrue(engine.counts_as_due({"status": "cancelled", "charged_after_cancel": True}))


class SplitMaths(unittest.TestCase):
    def test_parts_replace_the_row_keep_its_sign_and_add_up(self):
        tx = [txn(date(2030, 6, 5), -20000, "Costbox", "groceries", tid="c1"), txn(date(2030, 6, 6), 4500, "Costbox", "groceries", tid="r1")]
        splits = {"c1": [{"part": 1, "category": "groceries", "amount_cents": 15000}, {"part": 2, "category": "household", "amount_cents": 5000}],
                  "r1": [{"part": 1, "category": "groceries", "amount_cents": 4000}, {"part": 2, "category": "household", "amount_cents": 500}]}
        out = engine.apply_splits(tx, splits, TAX)
        self.assertEqual([t["transaction_id"] for t in out], ["c1~1", "c1~2", "r1~1", "r1~2"])
        self.assertEqual([t["amount_cents"] for t in out], [-15000, -5000, 4000, 500])
        self.assertEqual({t["split_of"] for t in out}, {"c1", "r1"})
        self.assertTrue(all(t["category_source"] == "split" and t["confirmed"] for t in out))
        self.assertEqual(spend_all(out), spend_all(tx))
        leaf = engine.spent_by_category(out, "2030-06", TAX)
        self.assertEqual((leaf["groceries"], leaf["household"]), (11000, 4500))
        ok = engine.reconcile(out, [], TAX, AS_OF, bank_amounts={"c1": -20000, "r1": 4500})
        self.assertTrue(ok["ok"], ok["checks"])
        self.assertIn("2 split transactions, 4 parts, 0 not adding up", next(c for c in ok["checks"] if c["id"] == "splits")["detail"])

    def test_a_split_that_no_longer_adds_up_is_not_applied(self):
        tx = [txn(date(2030, 6, 5), -20000, "Costbox", "groceries", tid="c1")]
        out = engine.apply_splits(tx, {"c1": [{"part": 1, "category": "groceries", "amount_cents": 15000}, {"part": 2, "category": "household", "amount_cents": 4000}]}, TAX)
        self.assertEqual([t["transaction_id"] for t in out], ["c1"])

    def test_the_splits_invariant_sees_a_cent_off_and_a_whole_row_kept(self):
        tx = [txn(date(2030, 6, 5), -20000, "Costbox", "groceries", tid="c1")]
        out = engine.apply_splits(tx, {"c1": [{"part": 1, "category": "groceries", "amount_cents": 15000}, {"part": 2, "category": "household", "amount_cents": 5000}]}, TAX)
        off = [dict(t) for t in out]
        off[0]["amount_cents"] -= 1
        r = engine.reconcile(off, [], TAX, AS_OF, bank_amounts={"c1": -20000})
        self.assertEqual([c["id"] for c in r["checks"] if not c["ok"]], ["splits"])
        r = engine.reconcile(out + tx, [], TAX, AS_OF, bank_amounts={"c1": -20000})
        self.assertEqual([c["id"] for c in r["checks"] if not c["ok"]], ["splits"])

    def test_a_split_pending_row_with_its_posted_twin_still_counts_as_twice(self):
        pend = txn(date(2030, 6, 5), -20000, "Costbox", "groceries", tid="p1", pending=1)
        posted = dict(txn(date(2030, 6, 6), -20000, "Costbox", "groceries", tid="t1"), pending_transaction_id="p1")
        out = engine.apply_splits([pend, posted], {"p1": [{"part": 1, "category": "groceries", "amount_cents": 15000}, {"part": 2, "category": "household", "amount_cents": 5000}]}, TAX)
        r = engine.reconcile(out, [], TAX, AS_OF, bank_amounts={"p1": -20000, "t1": -20000})
        pending = next(c for c in r["checks"] if c["id"] == "pending")
        self.assertFalse(pending["ok"])
        self.assertTrue(pending["detail"].startswith("1 pending, 1 with a posted twin"), pending["detail"])

    def test_a_split_monthly_charge_is_still_one_charge_of_its_series(self):
        tx, splits = [], {}
        for m in range(1, 7):
            t = txn(date(2030, m, 3), -12000, "Phone Co", "utilities.phone", tid=f"p{m}")
            tx.append(t)
            splits[t["transaction_id"]] = [{"part": 1, "category": "utilities.phone", "amount_cents": 9000}, {"part": 2, "category": "shopping", "amount_cents": 3000}]
        rec = engine.detect_recurring(engine.apply_splits(tx, splits, TAX), date(2030, 6, 20))
        self.assertEqual([(r["merchant_key"], r["typical_cents"], r["occurrences"]) for r in rec], [("phone co", 12000, 6)])


class MarkMaths(unittest.TestCase):
    def test_not_a_bill_and_cancelled_leave_safe_to_spend_but_stay_listed(self):
        accts = [{"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 100000}]
        series = [{"series_key": f"{k}|out", "merchant": k, "kind": kind, "active": True, "next_expected": "2030-06-20", "typical_cents": c, "occurrences": 5, "status": st}
                  for k, kind, c, st in [("power", "bill", 9000, None), ("gym", "subscription", 3000, "notbill"), ("tv", "subscription", 1500, "cancelled"),
                                         ("box", "subscription", 700, "cancel")]]
        s = engine.safe_to_spend(accts, series, date(2030, 6, 15))
        self.assertEqual(([b["merchant"] for b in s["bills"]], s["bills_cents"], s["safe_cents"]), (["power", "box"], 9700, 90300))
        ins = engine.insights([], [dict(r, yearly_cents=r["typical_cents"] * 12) for r in series], accts, date(2030, 6, 15), TAX)
        self.assertIn("1 subscription adds up", next(i["text"] for i in ins if i["kind"] == "subs"))


class FeedbackApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        fixture.build(root / "money.sqlite", AS_OF)
        cls.money = root / "money.sqlite"
        cls.money_bytes = cls.money.read_bytes()
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cls.hub = Hub(Config(bank_db=cls.money, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0))
        fixture.seed_hub(cls.hub, (AS_OF - timedelta(days=1)).isoformat())

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def tearDown(self):
        self.assertEqual(self.money.read_bytes(), self.money_bytes, "bank data changed")
        self.assertTrue(self.hub.data()["reconcile"]["ok"], [c for c in self.hub.data()["reconcile"]["checks"] if not c["ok"]])

    def call(self, method, path, body=None, query=None):
        return self.hub.handle(method, path, query or {}, body)

    def fb(self, body, status=201):
        st, r = self.call("POST", "/api/feedback", body)
        self.assertEqual(st, status, r)
        return r

    def undo(self, fid, status=200):
        st, r = self.call("POST", f"/api/feedback/{fid}/undo", {})
        self.assertEqual(st, status, r)
        return r

    def state(self):
        d = self.hub.data()
        tables = {t: hubdb.rows(self.hub.hub, f"SELECT * FROM {t} ORDER BY {k}") for t, k in TABLES.items()}
        return {"tables": tables, "totals": d["ts"]["totals"], "by_month": d["ts"]["by_month"], "safe": d["safe"],
                "recon": [(c["id"], c["ok"], c["detail"]) for c in d["reconcile"]["checks"]], "spend": spend_all(d["txns"])}

    def figures(self):
        d = self.hub.data()
        return spend_all(d["txns"]), d["safe"]["safe_cents"], d

    def rows_of(self, mkey, inflow=False):
        return [t for t in self.hub.data()["txns"] if t["merchant_key"] == mkey and (t["amount_cents"] > 0) == inflow]

    def test_ignore_this_charge_only_moves_exactly_its_amount_and_undo_restores_bit_for_bit(self):
        before = self.state()
        d = self.hub.data()
        t = next(x for x in d["txns"] if x["date"][:7] == "2030-06" and engine.is_spend(x) and x["amount_cents"] < 0 and not x["pending"]
                 and x["merchant_key"] == "sushi go")
        r = self.fb({"target": "txn", "id": t["transaction_id"], "action": "ignore", "scope": "this"})
        self.assertEqual(r["summary"], "Applied to this charge only; not counted as spending")
        self.assertEqual((r["applied"]["transactions"], r["applied"]["cents"], r["applied"]["months"]), (1, -t["amount_cents"], ["2030-06"]))
        spend, safe, d1 = self.figures()
        self.assertEqual(spend - before["spend"], r["spend_delta_cents"])
        self.assertEqual(r["spend_delta_cents"], t["amount_cents"])
        self.assertEqual(d1["ts"]["totals"]["this_month_cents"], before["totals"]["this_month_cents"] + t["amount_cents"])
        self.assertEqual(safe - before["safe"]["safe_cents"], r["safe_delta_cents"])
        st, v = self.call("GET", f"/api/transactions/{t['transaction_id']}")
        self.assertEqual((v["category"], v["spend"], v["category_source"]), ("transfer.ignored", False, "edit"))
        u = self.undo(r["id"])
        self.assertTrue(u["summary"].startswith("Undone: Applied to this charge only"))
        self.assertEqual(self.state(), before)

    def test_merchant_category_applies_to_every_past_charge_and_moves_exactly_that_money(self):
        before = self.state()
        rows = self.rows_of("zappy")
        t = rows[0]
        old = t["category"]
        r = self.fb({"target": "txn", "id": t["transaction_id"], "action": "category", "category": "shopping.online"})
        self.assertEqual(r["applied"]["transactions"], len(rows))
        self.assertEqual(r["applied"]["cents"], sum(-x["amount_cents"] for x in rows))
        self.assertTrue(r["summary"].startswith(f"Applied to {len(rows)} past charges ("), r["summary"])
        self.assertEqual(r["spend_delta_cents"], 0)
        d1 = self.hub.data()
        for m in {x["date"][:7] for x in rows}:
            moved = sum(-x["amount_cents"] for x in rows if x["date"][:7] == m)
            self.assertEqual(d1["ts"]["by_month"][m].get("shopping.online", 0) - before["by_month"][m].get("shopping.online", 0), moved)
            self.assertEqual(before["by_month"][m].get(old, 0) - d1["ts"]["by_month"][m].get(old, 0), moved)
        self.assertEqual(self.hub.hub.execute("SELECT category, source, confirmed FROM merchants WHERE merchant_key='zappy'").fetchone()[:], ("shopping.online", "user", 1))
        self.undo(r["id"])
        self.assertEqual(self.state(), before)

    def test_a_refund_writes_the_inflow_row_and_never_refiles_the_purchases(self):
        before = self.state()
        refund = self.rows_of("partshive", inflow=True)[0]
        purchases = self.rows_of("partshive")
        self.assertEqual(self.fb({"target": "txn", "id": purchases[0]["transaction_id"], "action": "refund"}, 400)["error"], "only money coming in can be a refund")
        r = self.fb({"target": "txn", "id": refund["transaction_id"], "action": "refund", "category": "tech.hardware"})
        self.assertTrue(r["summary"].endswith("nets against Hardware & parts"), r["summary"])
        self.assertEqual(self.hub.hub.execute("SELECT category FROM merchants WHERE merchant_key='partshive|in'").fetchone()[0], "tech.hardware")
        self.assertEqual([x["category"] for x in self.rows_of("partshive")], [x["category"] for x in purchases])
        self.assertEqual(self.rows_of("partshive", inflow=True)[0]["category"], "tech.hardware")
        spend, _, _ = self.figures()
        self.assertEqual(spend - before["spend"], r["spend_delta_cents"])
        self.undo(r["id"])
        self.assertEqual(self.state(), before)
        r = self.fb({"target": "txn", "id": refund["transaction_id"], "action": "refund", "scope": "this"})
        self.assertEqual(self.hub.data()["txns"] and self.rows_of("partshive", inflow=True)[0]["category"], purchases[0]["category"])
        self.assertEqual(r["summary"], f"Applied to this charge only; nets against {TAX.label(purchases[0]['category'])}")
        self.undo(r["id"])
        self.assertEqual(self.state(), before)

    def test_transfer_on_a_merchant_target(self):
        before = self.state()
        rows = self.rows_of("bowl o rama")
        r = self.fb({"target": "merchant", "id": "bowl o rama", "action": "transfer"})
        self.assertTrue(r["summary"].endswith("; counted as a transfer"), r["summary"])
        spend, _, _ = self.figures()
        self.assertEqual(spend - before["spend"], -sum(-x["amount_cents"] for x in rows))
        self.assertEqual(r["spend_delta_cents"], spend - before["spend"])
        self.undo(r["id"])
        self.assertEqual(self.state(), before)

    def test_confirm_from_check_these_settles_the_check_and_counts_progress_by_money(self):
        before = self.state()
        c0 = self.call("GET", "/api/checks")[1]
        item = next(i for i in c0["items"] if i["kind"] == "merchant" and i["merchant_key"] == "cafe luna")
        r = self.fb({"target": "merchant", "id": "cafe luna", "action": "confirm", "check_key": item["key"]})
        self.assertEqual(r["check_key"], item["key"])
        self.assertEqual(r["remaining_checks"], c0["count"] - 1)
        self.assertEqual(r["progress"]["done_count"] - c0["progress"]["done_count"], 1)
        self.assertEqual(r["progress"]["done_cents"] - c0["progress"]["done_cents"], item["impact_cents"])
        self.assertEqual(r["progress"]["total_cents"], c0["progress"]["total_cents"])
        self.assertTrue(r["summary"].startswith("Confirmed "), r["summary"])
        self.assertEqual(r["spend_delta_cents"], 0)
        self.assertFalse(any(i["key"] == item["key"] for i in self.call("GET", "/api/checks")[1]["items"]))
        self.assertEqual(self.fb({"target": "merchant", "id": "cafe luna", "action": "confirm", "check_key": item["key"]}, 409)["error"], "that check is already answered")
        u = self.undo(r["id"])
        self.assertEqual((u["remaining_checks"], u["progress"]), (c0["count"], c0["progress"]))
        self.assertEqual(self.state(), before)

    def test_split_adds_up_ties_out_undoes_in_order(self):
        before = self.state()
        t = next(x for x in self.rows_of("costbox") if x["date"][:7] == "2030-05" and not x["pending"])
        amt = -t["amount_cents"]
        bad = [{"category": "groceries", "amount_cents": amt - 1}, {"category": "household", "amount_cents": 2}]
        self.assertEqual(self.fb({"target": "txn", "id": t["transaction_id"], "action": "split", "parts": bad}, 400)["error"], "the parts must add up to the charge")
        self.fb({"target": "txn", "id": t["transaction_id"], "action": "split", "parts": [{"category": "groceries", "amount_cents": amt}]}, 400)
        self.fb({"target": "txn", "id": t["transaction_id"], "action": "split", "parts": [{"category": "groceries", "amount_cents": amt}, {"category": "household", "amount_cents": 0}]}, 400)
        self.fb({"target": "txn", "id": t["transaction_id"], "action": "split", "parts": [{"category": "groceries", "amount_cents": amt - 1000, "x": 1}, {"category": "household", "amount_cents": 1000}]}, 400)
        self.fb({"target": "txn", "id": t["transaction_id"], "action": "unsplit"}, 409)
        parts = [{"category": "groceries", "amount_cents": amt - 1000}, {"category": "household", "amount_cents": 1000}]
        r1 = self.fb({"target": "txn", "id": t["transaction_id"], "action": "split", "parts": parts})
        self.assertEqual((r1["summary"], r1["applied"]["transactions"], r1["applied"]["cents"]), ("Split into 2 parts", 1, amt))
        d1 = self.hub.data()
        got = [x for x in d1["txns"] if x.get("split_of") == t["transaction_id"]]
        self.assertEqual([x["transaction_id"] for x in got], [t["transaction_id"] + "~1", t["transaction_id"] + "~2"])
        self.assertEqual(sum(x["amount_cents"] for x in got), t["amount_cents"])
        self.assertFalse(any(x["transaction_id"] == t["transaction_id"] for x in d1["txns"]))
        self.assertEqual(d1["ts"]["by_month"]["2030-05"].get("household", 0) - before["by_month"]["2030-05"].get("household", 0), 1000)
        self.assertEqual(d1["ts"]["by_month"]["2030-05"]["essentials"], before["by_month"]["2030-05"]["essentials"])
        self.assertIn("1 split transactions, 2 parts, 0 not adding up", next(c for c in d1["reconcile"]["checks"] if c["id"] == "splits")["detail"])
        st, page = self.call("GET", "/api/merchant/costbox")
        self.assertEqual((page["stats"]["count"], len(page["charges"])), (len(self.rows_of("costbox")) - 1,) * 2)
        self.assertIn(t["transaction_id"], [c["id"] for c in page["charges"]])
        self.assertEqual(page["transactions_total"], len(self.rows_of("costbox")) + len(self.rows_of("costbox", inflow=True)))
        st, v = self.call("GET", f"/api/transactions/{t['transaction_id']}~2")
        self.assertEqual((st, v["split_of"], v["amount_cents"], len(v["split"]["parts"]), v["split"]["total_cents"]), (200, t["transaction_id"], -1000, 2, t["amount_cents"]))
        self.assertEqual(self.call("PATCH", f"/api/transactions/{t['transaction_id']}~2", {"category": "fun"}), (400, {"error": "edit the split instead"}))
        self.assertEqual(self.call("PATCH", f"/api/transactions/{t['transaction_id']}", {"category": "fun"}), (400, {"error": "edit the split instead"}))
        self.assertEqual(self.fb({"target": "txn", "id": t["transaction_id"] + "~1", "action": "category", "scope": "this", "category": "fun"}, 400)["error"], "edit the split instead")
        r2 = self.fb({"target": "txn", "id": t["transaction_id"] + "~1", "action": "unsplit"})
        self.assertEqual(r2["summary"], "Back to one charge")
        self.assertEqual(self.undo(r1["id"], 409)["error"], "undo the later change first")
        self.undo(r2["id"])
        self.assertEqual(len([x for x in self.hub.data()["txns"] if x.get("split_of") == t["transaction_id"]]), 2)
        self.undo(r1["id"])
        self.undo(r1["id"], 409)
        self.assertEqual(self.state(), before)

    def test_not_a_bill_leaves_safe_to_spend_and_upcoming_but_stays_listed(self):
        before = self.state()
        d = self.hub.data()
        due = next(b for b in d["safe"]["bills"] if b.get("series_key") and not b.get("estimate"))
        s = next(r for r in d["recurring"] if r["series_key"] == due["series_key"])
        rec0 = self.call("GET", "/api/recurring")[1]
        r = self.fb({"target": "series", "id": s["series_key"], "action": "not_bill"})
        self.assertEqual(r["safe_delta_cents"], due["amount_cents"])
        self.assertTrue(r["summary"].startswith("Stops counting it in bills and safe to spend; safe to spend +"), r["summary"])
        self.assertEqual(r["applied"]["transactions"], len([x for x in d["txns"] if x["merchant_key"] == s["merchant_key"] and x["amount_cents"] < 0]))
        _, safe, d1 = self.figures()
        self.assertEqual(safe - before["safe"]["safe_cents"], r["safe_delta_cents"])
        self.assertTrue(d1["reconcile"]["ok"])
        rec = self.call("GET", "/api/recurring")[1]
        listed = next(x for x in rec["series"] if x["series_key"] == s["series_key"])
        self.assertEqual((listed["status"], listed["counted"]), ("notbill", False))
        self.assertFalse(any(x["series_key"] == s["series_key"] for x in rec["upcoming"]))
        self.assertFalse(any(x["series_key"] == s["series_key"] for x in self.call("GET", "/api/home")[1]["upcoming"]))
        if s["kind"] in ("bill", "debt_payment"):
            self.assertEqual(rec0["summary"]["bills_monthly_cents"] - rec["summary"]["bills_monthly_cents"],
                             (sum(x["yearly_cents"] for x in rec0["series"] if x["kind"] in ("bill", "debt_payment") and x["active"] and x["counted"]) // 12)
                             - (sum(x["yearly_cents"] for x in rec0["series"] if x["kind"] in ("bill", "debt_payment") and x["active"] and x["counted"] and x["series_key"] != s["series_key"]) // 12))
        self.undo(r["id"])
        self.assertEqual(self.state(), before)

    def test_cancelled_and_subscription_marks(self):
        before = self.state()
        rec0 = self.call("GET", "/api/recurring")[1]
        sub = next(x for x in rec0["series"] if x["kind"] == "subscription" and x["active"] and x["counted"])
        r = self.fb({"target": "series", "id": sub["series_key"], "action": "cancelled"})
        rec = self.call("GET", "/api/recurring")[1]
        self.assertEqual(rec0["summary"]["subs_yearly_cents"] - rec["summary"]["subs_yearly_cents"], sub["yearly_cents"])
        self.assertEqual(next(x for x in rec["series"] if x["series_key"] == sub["series_key"])["status"], "cancelled")
        self.undo(r["id"])
        self.assertEqual(self.state(), before)
        bill = next(x for x in rec0["series"] if x["kind"] == "bill" and x["active"])
        r = self.fb({"target": "series", "id": bill["series_key"], "action": "subscription"})
        self.assertEqual(r["summary"], "Counted as a subscription")
        got = next(x for x in self.call("GET", "/api/recurring")[1]["series"] if x["series_key"] == bill["series_key"])
        self.assertEqual((got["kind"], got["detected_kind"], got["status"], got["counted"]), ("subscription", "bill", None, True))
        self.assertEqual(r["safe_delta_cents"], 0)
        r2 = self.fb({"target": "series", "id": bill["series_key"], "action": "keep"})
        self.assertEqual(self.hub.hub.execute("SELECT status, kind FROM recurring_marks WHERE series_key=?", (bill["series_key"],)).fetchone()[:], ("keep", "subscription"))
        self.undo(r["id"], 409)
        self.undo(r2["id"])
        self.undo(r["id"])
        self.assertEqual(self.state(), before)

    def test_track_as_bill_and_listed_bill_answers(self):
        before = self.state()
        c0 = self.call("GET", "/api/checks")[1]
        s = next(i for i in c0["items"] if i["kind"] == "series")
        r = self.fb({"target": "series", "id": s["series_key"], "action": "bill"})
        self.assertEqual((r["summary"].split(";")[0], r["check_key"]), ("Tracked as a bill on your list", s["key"]))
        self.assertEqual(r["applied"]["transactions"], len([x for x in self.hub.data()["txns"] if x["merchant_key"] == s["merchant_key"] and x["amount_cents"] < 0]))
        self.assertEqual(self.fb({"target": "series", "id": s["series_key"], "action": "bill"}, 409)["error"], "already on your list")
        self.undo(r["id"])
        self.assertEqual(self.state(), before)
        b = next(i for i in c0["items"] if i["kind"] == "bill")
        r = self.fb({"target": "bill", "id": str(b["bill_id"]), "action": "card"})
        self.assertEqual(self.hub.hub.execute("SELECT paid_from FROM bills WHERE id=?", (b["bill_id"],)).fetchone()[0], "card")
        self.assertEqual(r["check_key"], b["key"])
        _, safe, _ = self.figures()
        self.assertEqual(safe - before["safe"]["safe_cents"], r["safe_delta_cents"])
        self.undo(r["id"])
        r = self.fb({"target": "bill", "id": str(b["bill_id"]), "action": "remove"})
        self.assertTrue(r["summary"].startswith("Removed from your list"))
        self.undo(r["id"])
        self.assertEqual(self.state(), before)

    def test_undo_refuses_when_the_rows_changed_again_elsewhere(self):
        r = self.fb({"target": "merchant", "id": "homebase depot", "action": "category", "category": "shopping.home"})
        self.assertEqual(self.call("PATCH", "/api/merchants/homebase depot", {"label": "Homebase"})[0], 200)
        self.assertEqual(self.undo(r["id"], 409)["error"], "it was changed again since; undo the later change first")

    def test_checks_are_one_calm_queue_by_money_with_a_guess_and_options(self):
        c = self.call("GET", "/api/checks")[1]
        impacts = [i["impact_cents"] for i in c["items"]]
        self.assertEqual(impacts, sorted(impacts, reverse=True))
        self.assertEqual({i["kind"] for i in c["items"]}, {"merchant", "series", "bill"})
        for i in c["items"]:
            self.assertTrue(i["impact_basis"])
            self.assertTrue(1 <= len(i["options"]) <= 3, i)
            if i["kind"] == "merchant":
                self.assertEqual((i["guess"]["action"], i["guess"]["category"]), ("confirm", i["category"]))
                first = i["options"][0]
                if i["category"] == "other":  # saying yes to Unsorted would settle nothing
                    self.assertEqual((first["label"], first["category"], i["question"]), ("Choose a category", None, f"What is {i['merchant']}?"))
                    self.assertNotIn("Yes, Unsorted", [o["label"] for o in i["options"]])
                else:
                    self.assertEqual((first["action"], first["category"]), ("confirm", i["category"]))
                self.assertEqual(i["guess"]["source"], "model" if i["source"] == "model" else i["source"])
            if i["kind"] == "series":
                self.assertEqual([o["action"] for o in i["options"]], ["bill", "subscription", "not_bill"])
                self.assertEqual(i["impact_cents"], i["cents"] * i["count"])
            if i["kind"] == "bill":
                self.assertEqual(i["impact_cents"], i["cents"] * 12)
        self.assertIn("other", {i["category"] for i in c["items"] if i["kind"] == "merchant"})
        p = c["progress"]
        self.assertEqual(p["total_cents"], p["done_cents"] + sum(impacts))
        renters = next(i for i in c["items"] if i["kind"] == "bill" and "Renters" in i["merchant"])
        self.assertEqual(renters["guess"]["action"], "card")

    def test_validation_and_history(self):
        d = self.hub.data()
        t = next(x for x in d["txns"] if x["amount_cents"] < 0 and engine.is_spend(x))
        base = {"target": "txn", "id": t["transaction_id"]}
        for body, err in [
            ({**base, "action": "ignore", "extra": 1}, "unknown field extra"),
            ({**base, "target": "account", "action": "ignore"}, "bad target"),
            ({**base, "action": "bill"}, "that action does not fit that target"),
            ({**base, "action": "category", "category": "nope"}, "unknown category"),
            ({**base, "action": "category"}, "category required"),
            ({**base, "action": "ignore", "scope": "all"}, "bad scope"),
            ({"target": "merchant", "id": "zappy", "action": "ignore", "scope": "this"}, "scope is for transactions"),
            ({**base, "id": 5, "action": "ignore"}, "id must be a string"),
            ({**base, "action": ["ignore"]}, "action must be a string"),
            ({**base, "action": "split", "parts": "two"}, "parts must be a list of 2 to 12"),
            ({**base, "action": "split", "parts": [{"category": "fun", "amount_cents": "x"}, {"category": "fun", "amount_cents": 1}]}, "amount_cents must be a number"),
        ]:
            self.assertEqual(self.fb(body, 400)["error"], err, body)
        for body in [{**base, "id": "nope", "action": "ignore"}, {"target": "merchant", "id": "nobody", "action": "confirm"},
                     {"target": "series", "id": "nobody|out", "action": "keep"}, {"target": "bill", "id": "9999", "action": "card"}]:
            self.fb(body, 404)
        self.call("POST", "/api/taxonomy", {"label": "Old stuff", "parent_id": "fun"})
        self.call("PATCH", "/api/taxonomy/fun.old_stuff", {"archived": True})
        self.assertEqual(self.fb({**base, "action": "category", "category": "fun.old_stuff"}, 400)["error"], "unknown category")
        self.assertEqual(self.undo(999999, 404)["error"], "no such change")
        self.assertEqual(self.call("POST", "/api/feedback/abc/undo", {})[0], 404)
        r = self.fb({"target": "merchant", "id": "quickcuts", "action": "confirm"})
        st, h = self.call("GET", "/api/feedback", query={"limit": "5"})
        self.assertEqual((st, h["items"][0]["id"], h["items"][0]["label"], h["items"][0]["undone_at"]), (200, r["id"], "QuickCuts", None))
        self.assertEqual([i["id"] for i in h["items"]], sorted([i["id"] for i in h["items"]], reverse=True))
        self.assertLessEqual(len(h["items"]), 5)
        self.undo(r["id"])
        self.assertTrue(self.call("GET", "/api/feedback")[1]["items"][0]["undone_at"])
        self.assertEqual(self.call("GET", "/api/feedback", query={"limit": "x"})[0], 400)

    def test_the_new_node_exists_under_transfers(self):
        tax = hubdb.load_taxonomy(self.hub.hub)
        self.assertEqual((tax.role("transfer.ignored"), tax.label("transfer.ignored")), ("transfer", "Ignored (not spending)"))


if __name__ == "__main__":
    unittest.main()


class CancelledOnInAppTime(unittest.TestCase):

    setUpClass = FeedbackApi.__dict__["setUpClass"]
    tearDownClass = FeedbackApi.__dict__["tearDownClass"]
    tearDown, call, fb, undo, state = FeedbackApi.tearDown, FeedbackApi.call, FeedbackApi.fb, FeedbackApi.undo, FeedbackApi.state

    def setUp(self):
        if not self.hub._has_cancelled_on():
            self.hub.hub.execute("ALTER TABLE recurring_marks ADD COLUMN cancelled_on TEXT")

    def test_cancelled_on_is_the_app_day_kept_cleared_and_undone(self):
        rec = self.call("GET", "/api/recurring")[1]
        sub = next(x for x in rec["series"] if x["kind"] == "subscription" and x["active"])
        day = lambda: self.hub.hub.execute("SELECT cancelled_on FROM recurring_marks WHERE series_key=?", (sub["series_key"],)).fetchone()
        before = self.state()
        r1 = self.fb({"target": "series", "id": sub["series_key"], "action": "cancelled"})
        self.assertEqual(day()[0], AS_OF.isoformat())
        os.environ["MONEYHUB_TODAY"] = (AS_OF + timedelta(days=3)).isoformat()
        try:
            r2 = self.fb({"target": "series", "id": sub["series_key"], "action": "cancelled"}, status=201)
            self.assertEqual(day()[0], AS_OF.isoformat(), "a repeat tap keeps the first day")
            r3 = self.fb({"target": "series", "id": sub["series_key"], "action": "keep"})
            self.assertIsNone(day()[0])
            for r in (r3, r2, r1):
                self.undo(r["id"])
        finally:
            os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        self.assertEqual(self.state(), before)
