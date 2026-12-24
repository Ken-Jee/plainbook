from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from moneyhub_oss import bills, classify, engine, fixture, hubdb, syncer
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.taxonomy import Taxonomy
from tests.test_api import ServerCase, AS_OF

TAX = Taxonomy.default()


def txn(d, cents, merchant, cat, pending=0, tid=None, acct="chk"):
    key = merchant.lower()
    return {"transaction_id": tid or f"{key}-{d.isoformat()}-{cents}", "account_id": acct, "date": d.isoformat(), "amount_cents": cents,
            "name": merchant.upper(), "merchant_name": merchant, "merchant": merchant, "merchant_key": key, "category": cat,
            "category_source": "plaid", "pending": pending, "pending_transaction_id": None, "role": TAX.role(cat), "confirmed": False}


class TaxonomyTree(unittest.TestCase):
    def test_roles_inherit_and_paths_roll_up(self):
        self.assertEqual(TAX.role("subscriptions.tech.ai"), "subscription")
        self.assertEqual(TAX.bucket("dining.coffee"), "discretionary")
        self.assertEqual(TAX.ancestors("dining.coffee"), ["discretionary", "dining", "dining.coffee"])
        self.assertEqual(TAX.plan_role("groceries"), "flex")
        self.assertEqual(TAX.plan_role("transfer.own"), "excluded")
        self.assertEqual(TAX.check(), [])

    def test_archived_node_normalises_to_its_merge_target(self):
        nodes = [{"id": n[0], "parent_id": n[1], "label": n[2], "role": n[3]} for n in [("a", None, "A", "discretionary"), ("a.x", "a", "X", None), ("a.y", "a", "Y", None)]]
        nodes[2]["archived"] = 1
        nodes[2]["merged_into"] = "a.x"
        t = Taxonomy(nodes)
        self.assertEqual(t.normalise("a.y"), "a.x")
        self.assertEqual(t.normalise("nope"), "other")

    def test_rollup_sums_descendants(self):
        leaf = {"dining.coffee": 100, "dining.restaurants": 200, "groceries": 50}
        r = engine.rollup(leaf, TAX)
        self.assertEqual((r["dining"], r["discretionary"], r["essentials"]), (300, 300, 50))


class TrueSpend(unittest.TestCase):
    def setUp(self):
        self.tx = []
        for m in range(1, 7):
            self.tx.append(txn(date(2030, m, 3), -100000, "Rent Co", "rent"))
            self.tx.append(txn(date(2030, m, 5), -20000, "Shop", "groceries"))
            self.tx.append(txn(date(2030, m, 6), 300000, "Payroll", "income.pay"))
            self.tx.append(txn(date(2030, m, 7), -50000, "To savings", "transfer.own"))
        self.tx.append(txn(date(2030, 6, 8), 5000, "Shop", "groceries"))
        self.tx.append(txn(date(2030, 6, 9), -1000, "Cafe", "dining.coffee", pending=1))

    def test_totals_net_refunds_exclude_transfers_and_mark_partial(self):
        ts = engine.true_spend(self.tx, TAX, date(2030, 6, 15))
        self.assertEqual(ts["current"], "2030-06")
        self.assertEqual(ts["by_month"]["2030-06"]["groceries"], 15000)
        self.assertEqual(ts["by_month"]["2030-06"]["essentials"], 15000)
        self.assertNotIn("transfer", ts["by_month"]["2030-06"])
        self.assertEqual(ts["pending_by_month"]["2030-06"], 1000)
        self.assertEqual(ts["totals"]["this_month_cents"], 100000 + 15000 + 1000)
        self.assertEqual(ts["totals"]["typical_cents"], 120000)
        # the $200 shop (net $150 after its refund) is a whole typical month in one charge: counted once; coffee is stretched
        self.assertEqual(ts["totals"]["projection_cents"], 100000 + 15000 + int(1000 * 30 / 15))
        self.assertEqual(ts["totals"]["projection_parts"], {"bills_cents": 100000, "flexible_cents": 17000})
        self.assertIn("estimate", ts["basis"]["projection"])
        self.assertEqual(ts["nodes"]["groceries"]["vs_typical_cents"], 15000 - 20000)

    def test_not_enough_months_means_no_typical(self):
        tx = [t for t in self.tx if t["date"] >= "2030-05"]
        ts = engine.true_spend(tx, TAX, date(2030, 6, 15))
        self.assertIsNone(ts["totals"]["typical_cents"])
        self.assertIn("not enough", ts["basis"]["typical"])


class Reconcile(unittest.TestCase):
    def accounts(self):
        return [{"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 90000, "limit_cents": None},
                {"account_id": "card", "type": "credit", "subtype": "credit card", "current_cents": 30000, "available_cents": 70000, "limit_cents": 100000}]

    def test_all_pass_on_consistent_data(self):
        tx = [txn(date(2030, 6, 1), -5000, "A", "groceries"), txn(date(2030, 6, 2), 100000, "Pay", "income.pay"), txn(date(2030, 6, 3), -2000, "B", "dining", acct="card")]
        r = engine.reconcile(tx, self.accounts(), TAX, date(2030, 6, 15))
        self.assertTrue(r["ok"], r["checks"])
        self.assertEqual([c["id"] for c in r["checks"]], ["partition", "pending", "balances", "signs", "taxonomy", "archived", "splits"])
        for c in r["checks"]:
            self.assertNotRegex(c["detail"], r"\$")

    def test_pending_twin_and_bad_signs_fail(self):
        tx = [txn(date(2030, 6, 1), -5000, "A", "groceries", tid="p1", pending=1)]
        posted = txn(date(2030, 6, 2), -5000, "A", "groceries", tid="t1")
        posted["pending_transaction_id"] = "p1"
        tx.append(posted)
        accts = self.accounts()
        accts[1]["available_cents"] = 10000
        r = engine.reconcile(tx, accts, TAX, date(2030, 6, 15))
        by = {c["id"]: c for c in r["checks"]}
        self.assertFalse(by["pending"]["ok"])
        self.assertFalse(by["signs"]["ok"])
        self.assertFalse(r["ok"])

    def test_safe_to_spend_duplicate_series_fails(self):
        safe = {"bills": [{"series_key": "x|out", "amount_cents": 100}, {"series_key": "x|out", "amount_cents": 100}], "bills_cents": 200, "available_cents": 1000, "safe_cents": 800}
        r = engine.reconcile([], self.accounts(), TAX, date(2030, 6, 15), safe=safe)
        self.assertFalse(next(c for c in r["checks"] if c["id"] == "safe")["ok"])


class BillsList(unittest.TestCase):
    def series(self):
        return [{"series_key": "sunshine power|out", "merchant_key": "sunshine power", "merchant": "Sunshine Power", "kind": "bill", "typical_cents": 13000, "due_day": 12,
                 "variable": True, "next_expected": "2030-07-12", "occurrences": 20, "cadence": "monthly", "category": "utilities.electric", "active": True},
                {"series_key": "fiberline|out", "merchant_key": "fiberline", "merchant": "Fiberline", "kind": "bill", "typical_cents": 6999, "due_day": 5,
                 "variable": False, "next_expected": "2030-07-05", "occurrences": 20, "cadence": "monthly", "category": "utilities.internet", "active": True}]

    def test_name_match_then_amount_and_day(self):
        text = {"sunshine power": "SUNSHINE POWER CO BILLPAY", "fiberline": "FIBERLINE INTERNET"}
        s, how = bills.match_bill({"label": "Electricity Sunshine", "amount_cents": 18700, "due_day": 21}, self.series(), text)
        self.assertEqual((s["merchant_key"], how), ("sunshine power", "name"))
        s, how = bills.match_bill({"label": "Internet", "amount_cents": 7000, "due_day": 6}, self.series(), text)
        self.assertEqual((s["merchant_key"], how), ("fiberline", "amount+day"))
        s, how = bills.match_bill({"label": "Renters insurance", "amount_cents": 1800, "due_day": 28}, self.series(), text)
        self.assertEqual((s, how), (None, "none"))

    def test_reconcile_flags_day_and_amount_differences_and_unlisted(self):
        rows = [{"id": 1, "label": "Electricity Sunshine", "amount_cents": 18700, "due_day": 21, "active": 1},
                {"id": 2, "label": "Renters insurance", "amount_cents": 1800, "due_day": 28, "active": 1}]
        r = bills.reconcile_bills(rows, self.series(), {"sunshine power": "SUNSHINE POWER", "fiberline": "FIBERLINE"})
        b = r["bills"][0]
        self.assertTrue(b["matched"] and b["real_due_day"] == 12 and "day 12" in b["note_auto"] and "differs" in b["note_auto"])
        self.assertFalse(r["bills"][1]["matched"])
        self.assertTrue(r["bills"][1]["estimate"])
        self.assertEqual([s["merchant_key"] for s in r["unlisted_series"]], ["fiberline"])

    def test_manual_bill_counts_as_an_estimate_in_safe_to_spend_unless_paid_elsewhere(self):
        accounts = [{"account_id": "c", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 100000}]
        manual = [{"id": 1, "label": "Renters", "due_day": 20, "amount_cents": 1800, "active": 1, "paid_from": None},
                  {"id": 2, "label": "Card-paid", "due_day": 21, "amount_cents": 5000, "active": 1, "paid_from": "card"}]
        s = engine.safe_to_spend(accounts, [], date(2030, 6, 15), manual)
        self.assertEqual((s["bills_count"], s["estimates"], s["bills_cents"], s["safe_cents"]), (1, 1, 1800, 98200))
        self.assertTrue(s["bills"][0]["estimate"])

    def test_paydays_confirmed_against_deposits(self):
        rec = [{"kind": "income", "active": True, "cadence": "biweekly", "next_expected": "2030-06-28", "last_seen": "2030-06-14", "typical_cents": 180000, "occurrences": 40, "weekday": 4}]
        p = bills.confirm_paydays(rec, {"cadence": "biweekly", "anchor": "2030-05-31"}, date(2030, 6, 15))
        self.assertTrue(p["confirmed"] and p["source"] == "deposits")
        p = bills.confirm_paydays(rec, {"cadence": "biweekly", "anchor": "2030-06-07"}, date(2030, 6, 15))
        self.assertFalse(p["confirmed"])
        p = bills.confirm_paydays([], {"cadence": "biweekly", "anchor": "2030-06-07"}, date(2030, 6, 15))
        self.assertEqual((p["source"], p["next"]), ("calendar", "2030-06-21"))


class Syncer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conn = hubdb.open_hub(self.dir / "hub.sqlite")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    class Source:
        name = "fake"

        def __init__(self, counts=None, error=None):
            self.counts, self.error, self.calls = counts or {"added": 3, "modified": 1, "removed": 0}, error, 0

        def sync(self, cfg):
            self.calls += 1
            if self.error:
                raise self.error
            return self.counts

    def test_request_run_done_and_cooldown(self):
        r = syncer.request(self.conn, self.dir, "fake")
        self.assertTrue(r["accepted"] and (self.dir / "sync-request").exists())
        self.assertEqual(syncer.request(self.conn, self.dir, "fake")["reason"], "already running")
        src = self.Source()
        res = syncer.run(self.conn, self.dir, src)
        self.assertEqual((res["state"], res["added"], res["modified"], src.calls), ("done", 3, 1, 1))
        self.assertFalse((self.dir / "sync-request").exists())
        st = syncer.state(self.conn)
        self.assertTrue(st["cooldown"])
        self.assertEqual(syncer.request(self.conn, self.dir, "fake")["reason"], "cooldown")
        self.assertEqual(self.conn.execute("SELECT state FROM sync_requests").fetchone()[0], "done")

    def test_a_clock_that_was_ahead_does_not_block_a_resync(self):
        syncer.run(self.conn, self.dir, self.Source())
        for saved in ({"state": "done", "finished_at": "2099-01-01T00:00:00+00:00"},
                      {"state": "syncing", "requested_at": "2099-01-01T00:00:00+00:00"}):
            with self.subTest(saved=saved):
                syncer._save(self.conn, saved)
                self.assertTrue(syncer.request(self.conn, self.dir, "fake")["accepted"])

    def test_nothing_runs_without_a_bank_source(self):
        r = syncer.request(self.conn, self.dir, None)
        self.assertEqual((r["accepted"], r["reason"]), (False, syncer.NO_SOURCE))
        self.assertFalse((self.dir / "sync-request").exists())
        res = syncer.run(self.conn, self.dir, None)
        self.assertEqual((res["state"], res["reason"]), ("skipped", syncer.NO_SOURCE))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sync_requests").fetchone()[0], 0)

    def test_failure_keeps_the_reason_and_receipts_errors_never_block(self):
        syncer.request(self.conn, self.dir, "fake")
        res = syncer.run(self.conn, self.dir, self.Source(error=RuntimeError("the bank refused")))
        self.assertEqual(res["state"], "failed")
        self.assertIn("the bank refused", res["error"])

        def boom():
            raise RuntimeError("no matcher")
        hubdb.set_setting(self.conn, "sync.state", json.dumps({"state": "idle"}))
        syncer.request(self.conn, self.dir, "fake")
        res = syncer.run(self.conn, self.dir, self.Source(), receipts=boom)
        self.assertEqual(res["state"], "done")
        self.assertIn("matching receipts failed", res["error"])


class Classification(unittest.TestCase):
    def test_a_supplied_classifier_applies_and_flags_low_confidence(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        fixture.build(root / "m.sqlite", AS_OF)
        conn = hubdb.open_hub(root / "hub.sqlite")
        from moneyhub_oss.source import MoneySource
        tax = hubdb.load_taxonomy(conn)
        raw = MoneySource(root / "m.sqlite").transactions()
        txns = engine.apply_overlays(raw, {}, {}, [], tax)
        self.assertEqual(classify.run_full(conn, txns, log=lambda *_: None)["applied"], 0)
        counts = classify.run_full(conn, txns, classifier=fixture.fake_classifier, log=lambda *_: None)
        self.assertGreater(counts["applied"], 40)
        self.assertGreaterEqual(counts["unconfirmed"], 3)
        row = conn.execute("SELECT category, confidence, confirmed, source FROM merchants WHERE merchant_key='notewise'").fetchone()
        self.assertEqual((row[0], row[3], row[2]), ("subscriptions.tech.ai", "model", 0))
        conn.execute("UPDATE merchants SET source='user', category='fun' WHERE merchant_key='notewise'")
        classify.run_full(conn, txns, classifier=fixture.fake_classifier, only_unknown=False, log=lambda *_: None)
        self.assertEqual(conn.execute("SELECT category FROM merchants WHERE merchant_key='notewise'").fetchone()[0], "fun")
        c2 = classify.run_full(conn, txns, classifier=fixture.fake_classifier, only_unknown=True, log=lambda *_: None)
        self.assertEqual(c2["clusters"], 0)
        conn.close()
        tmp.cleanup()

class CoreApi(ServerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.anchor = (AS_OF - timedelta(days=1)).isoformat()
        fixture.seed_hub(cls.srv.app.hub, cls.anchor)

    def tearDown(self):
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "bank data changed")

    def test_spend_table_ties_out_to_reconcile_and_links_to_transactions(self):
        st, d, _ = self.req("GET", "/api/spend")
        self.assertEqual(st, 200)
        self.assertTrue(d["reconcile"]["ok"], d["reconcile"]["checks"])
        cur = next(r for r in d["table"] if r["month"] == d["current"])
        self.assertTrue(cur["partial"])
        self.assertEqual(cur["spend_cents"], sum(cur["buckets"][b] for b in cur["buckets"] if b not in ("income", "transfer")))
        st, c, _ = self.req("GET", f"/api/category/discretionary?month={d['current']}")
        self.assertEqual(sum(-t["amount_cents"] for t in c["transactions"]), cur["buckets"]["discretionary"])
        self.assertEqual(self.req("GET", "/api/category/nope")[0], 404)
        self.assertEqual(self.req("GET", "/api/spend?month=1999-01")[0], 404)

    def test_merchant_page_has_history_charts_and_bill_match(self):
        st, d, _ = self.req("GET", "/api/merchant/sunshine%20power")
        self.assertEqual(st, 200)
        self.assertEqual(d["series"]["kind"], "bill")
        self.assertTrue(d["bill"] and d["bill"]["matched"])
        self.assertGreaterEqual(len(d["monthly"]), 12)
        self.assertTrue(all("status" in r for r in d["on_time"]))
        self.assertEqual(d["stats"]["count"], len(d["charges"]))
        self.assertTrue(d["path"].startswith("Fixed bills"))
        self.assertEqual(self.req("GET", "/api/merchant/nobody")[0], 404)

    def test_checks_and_one_tap_actions(self):
        st, d, _ = self.req("GET", "/api/checks")
        kinds = {i["kind"] for i in d["items"]}
        self.assertEqual(kinds, {"merchant", "series", "bill"})
        m = next(i for i in d["items"] if i["kind"] == "merchant" and i["merchant_key"] == "cafe luna")
        st, r, _ = self.req("POST", f"/api/checks/{quote(m['key'])}", {"action": "confirm"})
        self.assertEqual((st, r["remaining"]), (200, d["count"] - 1))
        _, t, _ = self.req("GET", "/api/transactions?merchant=cafe%20luna&limit=1")
        self.assertTrue(t["items"][0]["confirmed"])
        s = next(i for i in d["items"] if i["kind"] == "series")
        st, r, _ = self.req("POST", f"/api/checks/{quote(s['key'])}", {"action": "bill"})
        self.assertEqual(st, 200)
        _, rec, _ = self.req("GET", "/api/recurring")
        self.assertTrue(any(b["series_key"] == s["series_key"] and b["matched"] for b in rec["bills"]))
        b = next(i for i in d["items"] if i["kind"] == "bill")
        st, r, _ = self.req("POST", f"/api/checks/{b['key']}", {"action": "card"})
        self.assertEqual(st, 200)
        self.assertEqual(self.req("POST", f"/api/checks/{b['key']}", {"action": "nope"})[0], 400)
        self.assertEqual(self.req("POST", "/api/checks/zzz:1", {"action": "confirm"})[0], 404)
        _, h, _ = self.req("GET", "/api/home")
        self.assertEqual(h["checks_count"], d["count"] - 3)
        refile = next(i for i in self.req("GET", "/api/checks")[1]["items"] if i["kind"] == "merchant")
        st, r, _ = self.req("POST", f"/api/checks/{quote(refile['key'])}", {"action": "refile", "category": "fun.games"})
        self.assertEqual(st, 200)
        _, t, _ = self.req("GET", f"/api/transactions?merchant={refile['merchant_key'].replace(' ', '%20')}&limit=1")
        self.assertEqual((t["items"][0]["category"], t["items"][0]["category_source"]), ("fun.games", "merchant"))

    def test_taxonomy_add_rename_move_merge(self):
        st, n, _ = self.req("POST", "/api/taxonomy", {"label": "Pets", "parent_id": "discretionary"})
        self.assertEqual((st, n["id"]), (201, "discretionary.pets"))
        self.assertEqual(self.req("POST", "/api/taxonomy", {"label": "Pets", "parent_id": "discretionary"})[0], 409)
        self.assertEqual(self.req("POST", "/api/taxonomy", {"label": "Loose", "parent_id": None})[0], 400)
        st, r, _ = self.req("PATCH", "/api/taxonomy/discretionary.pets", {"label": "Pets & vet", "parent_id": "essentials"})
        self.assertEqual((st, r["parent_id"]), (200, "essentials"))
        self.assertEqual(self.req("PATCH", "/api/taxonomy/essentials", {"parent_id": "discretionary.pets"})[0], 400)
        self.req("PATCH", "/api/merchants/quickcuts", {"category": "discretionary.pets"})
        st, r, _ = self.req("PATCH", "/api/taxonomy/discretionary.pets", {"merge_into": "personal.hair"})
        self.assertEqual((st, r["archived"], r["merged_into"]), (200, True, "personal.hair"))
        _, t, _ = self.req("GET", "/api/transactions?merchant=quickcuts&limit=1")
        self.assertEqual(t["items"][0]["category"], "personal.hair")
        _, m, _ = self.req("GET", "/api/meta")
        self.assertTrue(any(c["id"] == "discretionary.pets" and c["archived"] for c in m["categories"]))
        self.assertEqual(self.req("PATCH", "/api/transactions/txn_syn_00001", {"category": "discretionary.pets"})[0], 400)

    def test_bills_crud_and_reconciled_view(self):
        st, b, _ = self.req("POST", "/api/bills", {"label": "Storage unit", "due_day": 15, "amount_cents": 12345, "paid_from": "elsewhere"})
        self.assertEqual(st, 201)
        _, rec, _ = self.req("GET", "/api/recurring")
        row = next(x for x in rec["bills"] if x["id"] == b["id"])
        self.assertFalse(row["matched"])
        self.assertIn("elsewhere", row["basis"])
        _, h, _ = self.req("GET", "/api/home")
        self.assertFalse(any(x.get("bill_id") == b["id"] for x in h["safe"]["bills"]))
        st, r, _ = self.req("PATCH", f"/api/bills/{b['id']}", {"due_day": 40})
        self.assertEqual(st, 400)
        self.assertEqual(self.req("DELETE", f"/api/bills/{b['id']}")[0], 200)
        self.assertEqual(self.req("DELETE", f"/api/bills/{b['id']}")[0], 404)
        self.assertGreaterEqual(rec["summary"]["listed"], 12)
        self.assertGreaterEqual(rec["summary"]["matched"], 10)
        self.assertTrue(rec["paydays"]["confirmed"])

    def test_home_answers_what_changed_and_one_action(self):
        st, h, _ = self.req("GET", "/api/home?since=2000-01-01T00:00:00")
        self.assertEqual(st, 200)
        self.assertGreater(h["changed"]["new_count"], 0)
        self.assertTrue(h["action"] and h["action"]["kind"] == "checks")
        self.assertNotIn("credit", h)
        self.assertTrue(h["reconcile"]["ok"])
        self.assertTrue(all(i["basis"] for i in h["insights"]))
        self.assertEqual(self.req("GET", "/api/home?since=garbage")[0], 400)

    def test_sync_request_marker_and_409_on_repeat(self):
        hubdb.set_setting(self.srv.app.hub.hub, "sync.state", json.dumps({"state": "idle"}))
        st, r, _ = self.req("POST", "/api/sync")
        self.assertEqual((st, r["accepted"]), (202, True))
        self.assertTrue((Path(self.tmp.name) / "hub" / "sync-request").exists())
        st, r, _ = self.req("POST", "/api/sync")
        self.assertEqual((st, r["reason"]), (409, "already running"))
        st, s, _ = self.req("GET", "/api/sync")
        self.assertEqual((st, s["state"]), (200, "requested"))
        _, m, _ = self.req("GET", "/api/meta")
        self.assertEqual(m["sync"]["state"], "requested")
        class Src:
            name = "fake"
            sync = staticmethod(lambda cfg: {"added": 2, "modified": 0, "removed": 0})
        res = syncer.run(self.srv.app.hub.hub, Path(self.tmp.name) / "hub", Src())
        self.assertEqual(res["state"], "done")
        st, r, _ = self.req("POST", "/api/sync")
        self.assertEqual((st, r["reason"]), (409, "cooldown"))

    def test_resync_without_a_bank_source_says_so_and_writes_no_marker(self):
        hub = self.srv.app.hub
        hub.cfg.bank_source, was = None, hub.cfg.bank_source
        try:
            hubdb.set_setting(hub.hub, "sync.state", json.dumps({"state": "idle"}))
            marker = Path(self.tmp.name) / "hub" / "sync-request"
            marker.unlink(missing_ok=True)
            st, r, _ = self.req("POST", "/api/sync")
            self.assertEqual((st, r["accepted"], r["reason"]), (409, False, syncer.NO_SOURCE))
            self.assertFalse(marker.exists())
        finally:
            hub.cfg.bank_source = was

    def test_the_resync_uses_the_source_the_sync_worker_published(self):
        hub = self.srv.app.hub
        hub.cfg.bank_source, was = None, hub.cfg.bank_source
        try:
            hubdb.set_setting(hub.hub, "sync.state", json.dumps({"state": "idle"}))
            syncer.publish_source(hub.hub, "demo")
            st, r, _ = self.req("POST", "/api/sync")
            self.assertEqual((st, r["accepted"]), (202, True), "the app needs no bank setting of its own")
        finally:
            hub.cfg.bank_source = was
            syncer.publish_source(hub.hub, "")

    def test_every_core_write_route_leaves_bank_data_untouched(self):
        for method, path, body in [
            ("POST", "/api/taxonomy", {"label": "Zzz", "parent_id": "fun"}),
            ("PATCH", "/api/taxonomy/fun.zzz", {"label": "Zzz2"}),
            ("POST", "/api/bills", {"label": "B", "due_day": 1}),
            ("PATCH", "/api/bills/1", {"note": "n"}),
            ("DELETE", "/api/bills/999", {}),
            ("POST", "/api/checks/merchant:costbox", {"action": "later"}),
            ("POST", "/api/sync", {}),
            ("PATCH", "/api/merchants/costbox", {"confirm": True}),
        ]:
            st, _, _ = self.req(method, path, body)
            self.assertIn(st, (200, 201, 202, 404, 409), f"{method} {path} -> {st}")
            self.assertEqual(self.money_db.read_bytes(), self.money_sha, f"{method} {path} touched the bank data")


class CardPaymentsCountBeforePayday(unittest.TestCase):
    def test_card_payment_from_checking_is_a_recurring_debt_payment_not_income(self):
        tx = []
        for m in range(1, 6):
            tx.append(txn(date(2030, m, 27), -15000, "Visa Payment", "transfer.card_payment"))
            tx.append(txn(date(2030, m, 27), 15000, "Payment Thank You", "transfer.card_payment", acct="card"))
            tx.append(txn(date(2030, m, 2), -10000, "To savings", "transfer.own"))
        rec = engine.detect_recurring(tx, date(2030, 6, 15))
        self.assertEqual([(r["kind"], r["merchant_key"]) for r in rec], [("debt_payment", "visa payment")])
        self.assertEqual(rec[0]["next_expected"], "2030-06-27")


class ApplyOverlaysConfidence(unittest.TestCase):
    def test_model_call_below_the_bar_is_unconfirmed_until_you_confirm(self):
        raw = [{"transaction_id": "1", "account_id": "a", "date": "2030-06-01", "amount_cents": -500, "name": "X", "merchant_name": "X",
                "pending": 0, "pending_transaction_id": None, "category_primary": None, "category_detailed": None}]
        low = {"x": {"category": "dining.coffee", "source": "model", "confidence": 0.5, "confirmed": 0}}
        t = engine.apply_overlays(raw, low, {}, [], TAX)[0]
        self.assertEqual((t["category"], t["category_source"], t["confirmed"]), ("dining.coffee", "model", False))
        high = {"x": {"category": "dining.coffee", "source": "model", "confidence": 0.9, "confirmed": 0}}
        self.assertTrue(engine.apply_overlays(raw, high, {}, [], TAX)[0]["confirmed"])
        mine = {"x": {"category": "dining.coffee", "source": "user", "confidence": 0.5, "confirmed": 1}}
        t = engine.apply_overlays(raw, mine, {}, [], TAX)[0]
        self.assertEqual((t["category_source"], t["confirmed"]), ("merchant", True))


if __name__ == "__main__":
    unittest.main()
