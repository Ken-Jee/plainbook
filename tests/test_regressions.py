from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from moneyhub_oss import classify, engine, fixture, hubdb, syncer
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.taxonomy import Taxonomy
from tests.test_api import AS_OF, ServerCase
from tests.test_core_engine import TAX, txn

ROOT = Path(__file__).resolve().parent.parent


def fresh_hub(tmp: Path) -> Hub:
    os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
    fixture.build(tmp / "money.sqlite", AS_OF)
    cfg = Config(bank_db=tmp / "money.sqlite", data_dir=tmp / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0)
    return Hub(cfg)


def everything_to(cat: str, conf: float = 0.95):
    def classifier(clusters):
        return [{"key": c["key"], "category": cat, "confidence": conf, "what": "x", "reason": "x", "kind": "spend"} for c in clusters]
    return classifier


class BadBankRows(unittest.TestCase):
    """Rows a bank or file can get wrong are left out and counted; they must not stop or change any page."""

    def read(self, root, edit=None):
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            hub = fresh_hub(Path(tmp))
            try:
                if edit:
                    with sqlite3.connect(hub.money.path) as db:
                        edit(db)
                pages = {k: json.loads(json.dumps(getattr(hub, k)())) for k in ("home", "accounts", "reconcile", "insights")}
                return pages, pages["home"].pop("meta")["unusable_count"]
            finally:
                hub.close()

    def test_impossible_dates_and_amounts_change_nothing_else(self):
        top = 2**63 - 1
        rows = [("0001-01-01", 500), ("0026-06-01", 500), ("1899-12-31", 500), ("2030-02-31", 500), ("", 500), ("soon", 500),
                (AS_OF.isoformat(), top), (AS_OF.isoformat(), -top), (AS_OF.isoformat(), 10**13 + 1)]

        def add(db):
            aid, iid = db.execute("SELECT account_id, item_id FROM accounts ORDER BY account_id LIMIT 1").fetchone()
            for i, (day, cents) in enumerate(rows):
                db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,pending,updated_at)"
                           " VALUES(?,?,?,?,?,'USD','Bad row',0,?)", (f"bad-{i}", aid, iid, day, cents, AS_OF.isoformat()))

        with tempfile.TemporaryDirectory() as root:
            before, none = self.read(root)
            after, count = self.read(root, add)
        self.assertEqual((none, count), (0, len(rows)))
        self.assertEqual(after, before)

    def test_a_huge_balance_is_unavailable_and_the_rest_still_counts(self):
        def add(db):
            item = db.execute("SELECT item_id FROM accounts LIMIT 1").fetchone()[0]
            db.execute("INSERT INTO accounts(account_id,item_id,name,type,updated_at) VALUES('huge',?,'Huge','depository','x')", (item,))
            db.execute("INSERT INTO balances VALUES('huge',?,?,?,NULL,'USD')", (AS_OF.isoformat(), 2**63 - 1, 2**63 - 1))

        with tempfile.TemporaryDirectory() as root:
            before, _ = self.read(root)
            after, _ = self.read(root, add)
        was, now = before["accounts"]["net_worth"], after["accounts"]["net_worth"]
        self.assertEqual(now["total_cents"], was["total_cents"])
        self.assertEqual([a["current_cents"] for a in after["accounts"]["accounts"] if a["account_id"] == "huge"], [None])


class InsightsTellTheTruth(unittest.TestCase):
    def dataset(self):
        tx = []
        for m in range(1, 7):
            tx.append(txn(date(2030, m, 1), -100000, "Rent Co", "rent"))
            tx.append(txn(date(2030, m, 15), -20000, "Shop", "groceries"))
            tx.append(txn(date(2030, m, 6), 300000, "Payroll", "income.pay"))
        return tx

    def test_rent_paid_on_the_first_is_not_a_mover_and_is_projected_once(self):
        tx = self.dataset()
        as_of = date(2030, 6, 15)
        ts = engine.true_spend(tx, TAX, as_of)
        # the one $200 shop is the whole of a typical month's flexible spending: a one-off, counted once, not doubled
        self.assertEqual(ts["totals"]["projection_parts"], {"bills_cents": 100000, "flexible_cents": 20000})
        self.assertEqual(ts["totals"]["projection_cents"], 100000 + 20000)
        self.assertIsNone(ts["nodes"]["rent"]["typical_to_day_cents"])
        self.assertEqual(ts["nodes"]["groceries"]["typical_to_day_cents"], 20000)
        ins = engine.insights(tx, [], [{"account_id": "chk", "type": "depository", "current_cents": 1}], as_of, TAX, ts, None)
        self.assertFalse(any(i["kind"] == "mover" for i in ins), [i["text"] for i in ins])
        for i in ins:
            if i["kind"] == "pace":
                self.assertTrue(i["estimate"])
                self.assertIn("estimate", i["basis"])

    def test_projection_uses_the_bigger_of_paid_and_typical_for_bills(self):
        tx = self.dataset()
        tx.append(txn(date(2030, 6, 3), -30000, "Rent Co", "rent"))
        ts = engine.true_spend(tx, TAX, date(2030, 6, 15))
        self.assertEqual(ts["totals"]["projection_parts"]["bills_cents"], 130000)


class RulesPerDirection(unittest.TestCase):
    def test_profile_keys_the_inflow_side_of_a_two_direction_merchant_separately(self):
        tx = [txn(date(2030, 6, 1), -18999, "PartsHive", "tech.hardware", acct="card"), txn(date(2030, 6, 8), 4500, "PartsHive", "tech.hardware", acct="card"),
              txn(date(2030, 6, 6), 300000, "Payroll", "income.pay")]
        prof = {p["key"]: p for p in classify.profile(tx)}
        self.assertEqual(set(prof), {"partshive", "partshive|in", "payroll"})
        self.assertEqual((prof["partshive"]["inflow"], prof["partshive|in"]["inflow"], prof["partshive|in"]["merchant_key"]), (False, True, "partshive"))

    def test_each_direction_keeps_its_own_category_and_purchases_never_become_income(self):
        tmp = tempfile.TemporaryDirectory()
        hub = fresh_hub(Path(tmp.name))
        d = hub.data()

        def by_dir(clusters):
            return [{"key": c["key"], "category": "income.other" if c["inflow"] else "personal.gifts", "confidence": 0.95, "what": "x", "reason": "x", "kind": "spend"}
                    for c in clusters]
        r = classify.run_full(hub.hub, d["txns"], classifier=by_dir, log=lambda *_: None)
        self.assertEqual(r["skipped"], 0)
        hub._bump()
        rows = hub.data()["txns"]
        both = {t["merchant_key"] for t in rows if t["amount_cents"] < 0} & {t["merchant_key"] for t in rows if t["amount_cents"] > 0}
        self.assertIn("partshive", both)
        for k in both:
            outs = {t["category"] for t in rows if t["merchant_key"] == k and t["amount_cents"] < 0}
            ins = {t["category"] for t in rows if t["merchant_key"] == k and t["amount_cents"] > 0}
            self.assertEqual((outs, ins), ({"personal.gifts"}, {"income.other"}), k)
        self.assertEqual(sum(1 for t in rows if t["amount_cents"] < 0 and t["role"] == "income"), 0)
        hub.close()
        tmp.cleanup()

    def test_a_refund_at_a_purchase_only_rule_takes_the_purchase_category(self):
        raw = [{"transaction_id": "1", "account_id": "a", "date": "2030-06-01", "amount_cents": -5000, "name": "SHOPX", "merchant_name": "ShopX", "pending": 0, "pending_transaction_id": None, "category_primary": None, "category_detailed": None},
               {"transaction_id": "2", "account_id": "a", "date": "2030-06-03", "amount_cents": 2000, "name": "SHOPX", "merchant_name": "ShopX", "pending": 0, "pending_transaction_id": None, "category_primary": None, "category_detailed": None}]
        out = engine.apply_overlays(raw, {"shopx": {"category": "shopping.online", "source": "model", "confidence": 0.9, "confirmed": 0}}, {}, [], TAX)
        self.assertEqual([t["category"] for t in out], ["shopping.online", "shopping.online"])
        out = engine.apply_overlays(raw, {"shopx": {"category": "shopping.online", "source": "model", "confidence": 0.9, "confirmed": 0},
                                          "shopx|in": {"category": "income.other", "source": "model", "confidence": 0.9, "confirmed": 0}}, {}, [], TAX)
        self.assertEqual([t["category"] for t in out], ["shopping.online", "income.other"])


class YourWordWins(unittest.TestCase):
    RAW = [{"transaction_id": "1", "account_id": "a", "date": "2030-06-01", "amount_cents": -500, "name": "GIFTY STORE", "merchant_name": "Gifty",
            "pending": 0, "pending_transaction_id": None, "category_primary": None, "category_detailed": None}]

    def test_your_rule_beats_the_models_merchant_row(self):
        merchants = {"gifty": {"category": "fun.games", "source": "model", "confidence": 0.99, "confirmed": 0}}
        rules = [{"pattern": "gifty", "field": "any", "category": "personal.gifts"}]
        t = engine.apply_overlays(self.RAW, merchants, {}, rules, TAX)[0]
        self.assertEqual((t["category"], t["category_source"], t["confirmed"]), ("personal.gifts", "rule", True))
        merchants["gifty"] = {"category": "shopping.online", "source": "user", "confidence": None, "confirmed": 1}
        t = engine.apply_overlays(self.RAW, merchants, {}, rules, TAX)[0]
        self.assertEqual((t["category"], t["category_source"]), ("shopping.online", "merchant"))

    def test_new_pass_skips_rule_covered_merchants(self):
        tmp = tempfile.TemporaryDirectory()
        hub = fresh_hub(Path(tmp.name))
        d = hub.data()
        key = next(t["merchant_key"] for t in d["txns"] if t["category_source"] == "plaid" and engine.is_spend(t))
        raw = next(t for t in d["txns"] if t["merchant_key"] == key)
        hub.add_rule({"pattern": (raw.get("merchant_name") or raw["name"]).lower()[:12], "category": "personal.gifts"})
        hub._bump()
        classify.run_full(hub.hub, hub.data()["txns"], classifier=everything_to("fun.games"), only_unknown=True, log=lambda *_: None)
        hub._bump()
        cats = {(t["category"], t["category_source"], t["confirmed"]) for t in hub.data()["txns"] if t["merchant_key"] == key}
        self.assertEqual(cats, {("personal.gifts", "rule", True)})
        self.assertIsNone(hub.hub.execute("SELECT 1 FROM merchants WHERE merchant_key=?", (key,)).fetchone())
        hub.close()
        tmp.cleanup()

    def test_confirming_a_plaid_guess_writes_the_shown_category_and_survives_the_next_pass(self):
        tmp = tempfile.TemporaryDirectory()
        hub = fresh_hub(Path(tmp.name))
        item = next(i for i in hub.checks()["items"] if i["kind"] == "merchant" and i["source"] == "plaid")
        key, shown = item["merchant_key"], item["category"]
        hub.check_action(f"merchant:{key}", {"action": "confirm"})
        row = hub.hub.execute("SELECT category, source, confirmed FROM merchants WHERE merchant_key=?", (key,)).fetchone()
        self.assertEqual(tuple(row), (shown, "user", 1))
        self.assertEqual({(t["category"], t["confirmed"]) for t in hub.data()["txns"] if t["merchant_key"] == key}, {(shown, True)})
        self.assertFalse(any(i["kind"] == "merchant" and i.get("merchant_key") == key for i in hub.checks()["items"]))
        classify.run_full(hub.hub, hub.data()["txns"], classifier=everything_to("fun.games"), only_unknown=True, log=lambda *_: None)
        hub._bump()
        self.assertEqual({t["category"] for t in hub.data()["txns"] if t["merchant_key"] == key}, {shown})
        self.assertEqual(tuple(hub.hub.execute("SELECT category, source FROM merchants WHERE merchant_key=?", (key,)).fetchone()), (shown, "user"))
        hub.close()
        tmp.cleanup()


class MergeArchiveMovesPlaidRows(unittest.TestCase):
    def test_every_level_ties_out_after_merge_and_archive_and_no_row_stays_on_a_dead_node(self):
        tmp = tempfile.TemporaryDirectory()
        hub = fresh_hub(Path(tmp.name))
        d = hub.data()
        self.assertGreater(sum(1 for t in d["txns"] if t["category"] in ("dining.coffee", "dining.fast_food")), 50)
        hub.patch_node("dining.coffee", {"merge_into": "dining.restaurants"})
        hub.patch_node("dining.fast_food", {"archived": True})
        d = hub.data()
        tax, ts, txns = d["tax"], d["ts"], d["txns"]
        self.assertEqual(sum(1 for t in txns if t["category"] in ("dining.coffee", "dining.fast_food")), 0)
        self.assertTrue(d["reconcile"]["ok"], [c for c in d["reconcile"]["checks"] if not c["ok"]])
        arch = next(c for c in d["reconcile"]["checks"] if c["id"] == "archived")
        self.assertIn("2 retired categories, 0 rows", arch["detail"])
        for m in ts["months"][-3:]:
            own = {}
            for t in txns:
                if t["date"][:7] == m and engine.is_spend(t):
                    own[t["category"]] = own.get(t["category"], 0) - t["amount_cents"]
            for nid in tax.walk():
                kids = sum(ts["by_month"][m].get(c, 0) for c in tax.kids(nid))
                self.assertEqual(ts["by_month"][m].get(nid, 0), own.get(nid, 0) + kids, (m, nid))
        sp = hub.spend({"month": ts["months"][-2]})
        dining = next(k for b in sp["buckets"] for k in b["kids"] if k["id"] == "dining")
        self.assertEqual(dining["month_cents"], sum(k["month_cents"] for k in dining["kids"]) + ts["own_by_month"][ts["months"][-2]].get("dining", 0))
        self.assertGreater(ts["own_by_month"][ts["months"][-2]].get("dining", 0), 0)
        hub.close()
        tmp.cleanup()


class SplitFollowsTheMonth(ServerCase):
    def test_split_plus_own_rows_equals_the_hero_for_a_past_month(self):
        _, s, _ = self.req("GET", "/api/spend")
        past = [m for m in s["months"] if m < s["current"]][-3:]
        for m in past:
            st, c, _ = self.req("GET", f"/api/category/dining?month={m}")
            self.assertEqual(st, 200)
            hero = next(x["cents"] for x in c["monthly"] if x["month"] == m)
            self.assertEqual(sum(k["month_cents"] for k in c["kids"]) + c["own_cents"], hero, m)
            self.assertEqual(c["shown_month"], m)
            self.assertEqual(sum(-t["amount_cents"] for t in c["transactions"]), hero)
        self.assertEqual(self.req("GET", "/api/category/dining?month=junk")[0], 400)


class ReconciliationIsReal(unittest.TestCase):
    def accounts(self):
        return [{"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 100000, "limit_cents": None}]

    def txns(self):
        return [txn(date(2030, 6, 10), -5000, "A", "groceries"), txn(date(2030, 6, 2), 50000, "Pay", "income.pay"), txn(date(2030, 5, 20), -2000, "B", "dining.coffee")]

    def history(self, shift: int = 0):
        return {"chk": [{"fetched_at": "2030-06-01T06:31:00", "current_cents": 55000 + shift}, {"fetched_at": "2030-06-05T06:31:00", "current_cents": 105000},
                        {"fetched_at": "2030-06-12T06:31:00", "current_cents": 100000}, {"fetched_at": "2030-06-15T06:31:00", "current_cents": 100000}]}

    def check(self, r, cid):
        return next(c for c in r["checks"] if c["id"] == cid)

    def test_balances_walk_back_to_the_stored_snapshots(self):
        r = engine.reconcile(self.txns(), self.accounts(), TAX, date(2030, 6, 15), history=self.history())
        b = self.check(r, "balances")
        self.assertTrue(b["ok"], b)
        self.assertIn("3 past snapshots compared", b["detail"])
        r = engine.reconcile(self.txns(), self.accounts(), TAX, date(2030, 6, 15), history=self.history(shift=12345))
        self.assertFalse(self.check(r, "balances")["ok"])

    def test_a_wrong_current_balance_is_caught_by_the_snapshots(self):
        accts = self.accounts()
        accts[0]["current_cents"] = accts[0]["available_cents"] = 999
        r = engine.reconcile(self.txns(), accts, TAX, date(2030, 6, 15), history=self.history())
        self.assertFalse(self.check(r, "balances")["ok"])

    def test_a_broken_walk_back_is_caught_without_snapshots(self):
        orig = engine.daily_balances
        engine.daily_balances = lambda cur, txns, as_of, days=90, credit=False: [(d, v + 12345) for d, v in orig(cur, txns, as_of, days, credit)[:-1]] + [orig(cur, txns, as_of, days, credit)[-1]]
        try:
            r = engine.reconcile(self.txns(), self.accounts(), TAX, date(2030, 6, 15))
        finally:
            engine.daily_balances = orig
        self.assertFalse(self.check(r, "balances")["ok"])

    def test_partition_checks_every_level(self):
        tx = self.txns()
        ts = engine.true_spend(tx, TAX, date(2030, 6, 15))
        ok = engine.reconcile(tx, self.accounts(), TAX, date(2030, 6, 15), ts=ts)
        self.assertTrue(self.check(ok, "partition")["ok"])
        bad = copy.deepcopy(ts)
        bad["by_month"]["2030-05"]["dining"] -= 2000
        r = engine.reconcile(tx, self.accounts(), TAX, date(2030, 6, 15), ts=bad)
        p = self.check(r, "partition")
        self.assertFalse(p["ok"])
        self.assertIn("2 nodes not equal", p["detail"])

    def test_safe_to_spend_catches_a_bill_already_pending_under_a_new_key(self):
        tx = self.txns() + [txn(date(2030, 6, 14), -120000, "Rent Co", "rent", pending=1, tid="pend-rent")]
        safe = {"bills": [{"merchant": "Rent Co", "date": "2030-06-15", "amount_cents": 120000, "series_key": "rent co|late", "estimate": False}],
                "bills_cents": 120000, "available_cents": 100000, "safe_cents": -20000}
        r = engine.reconcile(tx, self.accounts(), TAX, date(2030, 6, 15), safe=safe)
        s = self.check(r, "safe")
        self.assertFalse(s["ok"])
        self.assertIn("1 already charged this cycle", s["detail"])
        r = engine.reconcile(self.txns(), self.accounts(), TAX, date(2030, 6, 15), safe=safe)
        self.assertTrue(self.check(r, "safe")["ok"])

    def test_data_side_shapes_are_counted_as_notes(self):
        tx = self.txns()
        dup = dict(tx[0])
        dup["transaction_id"] = "dup-1"
        p = txn(date(2030, 6, 9), -5000, "A", "groceries", pending=1, tid="p-a")
        r = engine.reconcile(tx + [dup, p], self.accounts(), TAX, date(2030, 6, 15))
        pend = self.check(r, "pending")
        self.assertTrue(pend["ok"])
        self.assertIn("1 look-alike posted rows, 1 pending rows resembling a posted one", pend["detail"])


class Concurrency(ServerCase):
    def test_600_mixed_requests_never_hang(self):
        paths = ["/api/spend", "/api/sync", "/api/meta", "/api/home", "/api/checks", "/api/accounts"]
        results: list = []
        lock = threading.Lock()

        def worker(i):
            for k in range(100):
                if k % 20 == 0:
                    self.srv.app.hub._bump()
                try:
                    st, _, _ = self.req("GET", paths[(i + k) % len(paths)])
                except Exception as e:
                    st = type(e).__name__
                with lock:
                    results.append(st)
        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(240)
        self.assertFalse(any(t.is_alive() for t in threads), "a request thread is still running")
        self.assertEqual(len(results), 600)
        self.assertEqual([r for r in results if r != 200], [])

    def test_ten_concurrent_resync_posts_give_exactly_one_202(self):
        hubdb.set_setting(self.srv.app.hub.hub, "sync.state", json.dumps({"state": "idle"}))
        before = self.srv.app.hub.hub.execute("SELECT count(*) FROM sync_requests").fetchone()[0]
        bar = threading.Barrier(10)
        out: list = []

        def go():
            bar.wait()
            try:
                st, _, _ = self.req("POST", "/api/sync", {})
            except Exception as e:
                st = type(e).__name__
            out.append(st)
        threads = [threading.Thread(target=go, daemon=True) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(sorted(out), [202] + [409] * 9)
        self.assertEqual(self.srv.app.hub.hub.execute("SELECT count(*) FROM sync_requests").fetchone()[0], before + 1)
        hubdb.set_setting(self.srv.app.hub.hub, "sync.state", json.dumps({"state": "idle"}))


class SyncJobNeverLoops(unittest.TestCase):
    class Source:
        name = "fake"

        def __init__(self, action):
            self.action = action

        def sync(self, cfg):
            return self.action()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conn = hubdb.open_hub(self.dir / "hub.sqlite")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_a_job_that_dies_early_removes_the_marker_records_the_failure_and_is_not_rerun(self):
        syncer.request(self.conn, self.dir, "fake")
        marker = self.dir / "sync-request"
        self.assertTrue(marker.exists())
        calls = []

        def dying():
            calls.append(marker.exists())
            raise KeyboardInterrupt("killed, say")
        with self.assertRaises(KeyboardInterrupt):
            syncer.run(self.conn, self.dir, self.Source(dying))
        self.assertEqual(calls, [False])
        self.assertFalse(marker.exists())
        st = syncer.state(self.conn)
        self.assertEqual((st["state"], st["cooldown"]), ("failed", True))
        self.assertIn("died", st["error"])
        self.assertEqual(self.conn.execute("SELECT state FROM sync_requests ORDER BY id DESC LIMIT 1").fetchone()[0], "failed")
        res = syncer.run(self.conn, self.dir, self.Source(lambda: (calls.append("ran"), {})[1]))
        self.assertEqual((res["state"], res["reason"]), ("skipped", "cooldown"))
        self.assertEqual(calls, [False])
        self.assertEqual(syncer.request(self.conn, self.dir, "fake")["reason"], "cooldown")

    def test_sigterm_is_recorded_too(self):
        syncer.request(self.conn, self.dir, "fake")

        def killed():
            raise SystemExit(143)
        with self.assertRaises(SystemExit):
            syncer.run(self.conn, self.dir, self.Source(killed))
        self.assertEqual(syncer.state(self.conn)["state"], "failed")
        self.assertFalse((self.dir / "sync-request").exists())

    def test_classification_respects_its_time_budget(self):
        tmp = Path(self.tmp.name)
        fixture.build(tmp / "m.sqlite", AS_OF)
        from moneyhub_oss.source import MoneySource
        tax = hubdb.load_taxonomy(self.conn)
        txns = engine.apply_overlays(MoneySource(tmp / "m.sqlite").transactions(), {}, {}, [], tax)
        calls = []

        def counting(clusters):
            calls.append(1)
            return fixture.fake_classifier(clusters)
        r = classify.run_full(self.conn, txns, classifier=counting, only_unknown=True, log=lambda *_: None, deadline=0.0)
        self.assertEqual((r["batches"], r["applied"], len(calls)), (0, 0, 0))
        self.assertGreaterEqual(r["skipped_batches"], 1)


if __name__ == "__main__":
    unittest.main()
