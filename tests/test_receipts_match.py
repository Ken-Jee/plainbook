from __future__ import annotations

import contextlib
import io
import json
import os
import random
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, engine, fixture, hubdb, syncer
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.receipts import categorize as rcat, match, parse
from moneyhub_oss.receipts import store as rstore
from moneyhub_oss.taxonomy import Taxonomy
from tests.test_api import AS_OF

ROOT = Path(__file__).resolve().parent.parent

TAX = Taxonomy.default()
DAY = "2030-06-10"


def rows(conn, sql: str, args: tuple = ()) -> list[tuple]:
    return [tuple(r) for r in conn.execute(sql, args)]


class MatchCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        self.money_db = root / "money.sqlite"
        fixture.build(self.money_db, AS_OF)
        self.cfg = Config(bank_db=self.money_db, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=True)
        self.h = Hub(self.cfg)
        self.conn = self.h.hub

    def tearDown(self):
        self.h.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def charge(self, tid: str, cents: int, day: str = DAY, merchant: str = "Walmart", pending: int = 0, pending_id: str | None = None,
               account: str = fixture.CHK, plaid=("GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES")) -> str:
        fixture.add_charge(self.money_db, tid, date.fromisoformat(day), cents / 100, merchant.upper(), merchant, plaid[0], plaid[1],
                           account=account, pending=pending, pending_id=pending_id)
        return tid

    def vanish(self, tid: str) -> None:
        c = sqlite3.connect(self.money_db)
        c.execute("DELETE FROM transactions WHERE transaction_id=?", (tid,))
        c.commit()
        c.close()

    def receipt(self, store: str, lines: list[tuple], day: str = DAY, status: str = "decoded", key: str | None = None,
                duplicate_of: int | None = None, alias: str | None = None) -> int:
        stamp = hubdb.now()
        total = sum(c for _, c in lines)
        rid = self.conn.execute("INSERT INTO receipts(created_at, updated_at, status, source, store, purchased_at, subtotal_cents, tax_cents, "
                                "total_cents, item_count, identity_key, duplicate_of, checks) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (stamp, stamp, status, "camera", store, f"{day}T10:15", total, 0, total, len(lines), key, duplicate_of, "{}")).lastrowid
        for k, (cat, cents) in enumerate(lines, 1):
            self.conn.execute("INSERT INTO receipt_items(receipt_id, line, raw_text, description, line_cents, category, cat_source, confidence) "
                              "VALUES(?,?,?,?,?,?,?,?)", (rid, k, f"ITEM {k}", f"ITEM {k}", cents, cat, "seed" if cat else None, "plain"))
        if alias:
            self.conn.execute("INSERT INTO receipt_aliases(receipt_id, alias, created_at) VALUES(?,?,?)", (rid, alias, stamp))
        self.h._bump()
        return rid

    def sync(self) -> dict:
        before = self.money_db.read_bytes()
        c = rstore.open_store(self.cfg.hub_db)
        try:
            return match.run_job(c, self.money_db)
        finally:
            c.close()
            self.assertEqual(self.money_db.read_bytes(), before, "the matcher must never touch the bank store")

    def status(self, rid: int) -> str:
        return self.conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0]

    def links(self, rid: int) -> list[tuple]:
        return rows(self.conn, "SELECT transaction_id, state, category FROM receipt_links WHERE receipt_id=? ORDER BY transaction_id", (rid,))

    def splits(self, tid: str) -> list[tuple]:
        return rows(self.conn, "SELECT part, category, amount_cents, source, receipt_id FROM txn_splits WHERE transaction_id=? ORDER BY part", (tid,))

    def match_info(self, rid: int) -> dict | None:
        return json.loads(self.conn.execute("SELECT checks FROM receipts WHERE id=?", (rid,)).fetchone()[0] or "{}").get("match")

    def fb(self, **body) -> tuple[int, dict]:
        before = self.money_db.read_bytes()
        res = self.h.handle("POST", "/api/feedback", {}, body)
        self.assertEqual(self.money_db.read_bytes(), before, "a correction must never touch the bank store")
        return res

    def undo(self, fid: int) -> tuple[int, dict]:
        return self.h.handle("POST", f"/api/feedback/{fid}/undo", {}, {})

    def recon(self) -> dict:
        r = self.h.data()["reconcile"]
        self.assertTrue(r["ok"], [c for c in r["checks"] if not c["ok"]])
        return {c["id"]: c for c in r["checks"]}

    def dump(self) -> dict:
        out = {t: rows(self.conn, f"SELECT * FROM {t} ORDER BY rowid") for t in
               ("receipts", "receipt_links", "txn_splits", "txn_overrides", "receipt_aliases", "receipt_items")}
        out["settings"] = rows(self.conn, "SELECT * FROM settings WHERE key NOT IN ('reconcile.last', 'sync.state') ORDER BY key")
        return out


class Matcher(MatchCase):
    def test_one_posted_charge_links_and_splits_per_category_to_the_bank_amount(self):
        tid = self.charge("t-wm", 5000)
        rid = self.receipt("walmart", [("groceries", 1200), ("household", 2000), ("groceries", 800), (None, 1000)])
        counts = self.sync()
        self.assertEqual(counts.get("linked"), 1, counts)
        self.assertEqual(self.status(rid), "linked")
        self.assertEqual(self.links(rid), [(tid, "linked", None)])
        sp = self.splits(tid)
        base = self.h.data()["bank_amounts"][tid]
        self.assertEqual(sum(x[2] for x in sp), -base)
        self.assertEqual({x[1]: x[2] for x in sp}, {"groceries": 2000, "household": 2000, "shopping": 1000})
        self.assertTrue(all(x[3] == "receipt" and x[4] == rid for x in sp))
        parts = [t for t in self.h.data()["txns"] if t.get("split_of") == tid]
        self.assertEqual(len(parts), 3)
        self.assertTrue(all(p["receipt_id"] == rid for p in parts))
        self.recon()
        self.assertEqual(self.sync().get("linked"), 1)
        self.assertEqual(self.splits(tid), sp)

    def test_one_category_stays_on_the_link_never_in_your_edit_table(self):
        tid = self.charge("t-one", 3000)
        self.h.handle("PATCH", f"/api/transactions/{tid}", {}, {"merchant_label": "My shop", "note": "milk run"})
        before = rows(self.conn, "SELECT * FROM txn_overrides")
        rid = self.receipt("walmart", [("groceries", 1000), ("groceries", 2000)])
        self.sync()
        self.assertEqual(self.links(rid), [(tid, "linked", "groceries")])
        self.assertEqual(self.splits(tid), [])
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_overrides"), before)
        st, v = self.h.handle("GET", f"/api/transactions/{tid}", {}, None)
        self.assertEqual((st, v["category"], v["category_source"], v["merchant"], v["note"]), (200, "groceries", "receipt", "My shop", "milk run"))
        self.recon()

    def test_your_own_edit_beats_the_receipts_one_category(self):
        tid = self.charge("t-user", 3000)
        rid = self.receipt("walmart", [("groceries", 3000)])
        self.sync()
        self.h.handle("PATCH", f"/api/transactions/{tid}", {}, {"category": "fun"})
        st, v = self.h.handle("GET", f"/api/transactions/{tid}", {}, None)
        self.assertEqual((v["category"], v["category_source"]), ("fun", "edit"))
        self.assertEqual(self.links(rid), [(tid, "linked", "groceries")])
        self.recon()

    def test_only_a_pending_charge_is_a_hint_with_its_snapshot_and_nothing_split(self):
        tid = self.charge("p-wm", 4200, pending=1)
        rid = self.receipt("walmart", [("groceries", 2100), ("household", 2100)])
        self.sync()
        self.assertEqual(self.status(rid), "pending_hint")
        snap = rows(self.conn, "SELECT state, snap_account_id, snap_amount_cents, snap_date, snap_merchant_key FROM receipt_links WHERE receipt_id=?", (rid,))
        self.assertEqual(snap, [("pending_hint", fixture.CHK, -4200, DAY, "walmart")])
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        self.recon()

    def test_several_candidates_ask_with_at_most_three_and_none_of_these(self):
        for k, day in enumerate(("2030-06-10", "2030-06-11", "2030-06-12", "2030-06-13")):
            self.charge(f"t-{k}", 2500, day=day)
        rid = self.receipt("walmart", [("groceries", 2500)])
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        self.assertEqual([x[0] for x in self.links(rid)], ["t-0", "t-1", "t-2"])
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        card = next(c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}")
        self.assertEqual([o["action"] for o in card["options"]], ["link", "link", "link", "none"])
        self.assertEqual(card["impact_cents"], 2500)
        self.recon()

    def test_store_date_amount_rejected_duplicates_and_open_questions_never_match(self):
        self.charge("t-other", 1500, merchant="Corner Cafe")
        self.charge("t-early", 1600, day="2030-06-08")
        self.charge("t-late", 1700, day="2030-06-16")
        self.charge("t-ok", 1800, day="2030-06-15")
        a = self.receipt("walmart", [("groceries", 1500)])
        b = self.receipt("walmart", [("groceries", 1600)])
        c = self.receipt("walmart", [("groceries", 1700)])
        d = self.receipt("walmart", [("groceries", 1801)])
        e = self.receipt("walmart", [("groceries", 1800)], status="duplicate", key="k1", duplicate_of=d)
        f = self.receipt("walmart", [("groceries", 1800)], status="asked", key="k2", duplicate_of=d)
        g = self.receipt("walmart", [("groceries", 1800)], status="needs_look")
        self.sync()
        for rid in (a, b, c, d, e, f, g):
            self.assertEqual(self.links(rid), [], rid)
        self.assertEqual([self.status(x) for x in (a, b, c, d, e, f, g)], ["decoded"] * 4 + ["duplicate", "asked", "needs_look"])
        h = self.receipt("walmart", [("groceries", 1800)])
        self.sync()
        self.assertEqual(self.links(h), [("t-ok", "linked", "groceries")])

    def test_an_unknown_store_only_ever_asks(self):
        self.charge("t-gen", 990, merchant="Corner Cafe")
        rid = self.receipt("generic", [("dining", 990)])
        self.sync()
        self.assertEqual((self.status(rid), self.links(rid)), ("asked", [("t-gen", "asked", None)]))
        self.assertEqual(self.match_info(rid)["reason"], "store_unknown")

    def test_a_charge_another_receipt_holds_is_not_offered(self):
        self.charge("t-a", 2000)
        r1 = self.receipt("walmart", [("groceries", 2000)])
        r2 = self.receipt("walmart", [("groceries", 2000)])
        self.sync()
        self.assertEqual((self.status(r1), self.status(r2)), ("linked", "decoded"))
        self.charge("t-b", 2000, day="2030-06-11")
        self.sync()
        self.assertEqual(self.links(r2), [("t-b", "linked", "groceries")])
        self.recon()

    def test_your_hand_split_and_his_own_category_are_asked_about_never_overwritten(self):
        t1 = self.charge("t-split", 3000)
        t2 = self.charge("t-cat", 4000, day="2030-06-11")
        t3 = self.charge("t-same", 5000, day="2030-06-12")
        st, _ = self.fb(target="txn", id=t1, action="split", parts=[{"category": "fun", "amount_cents": 1000}, {"category": "household", "amount_cents": 2000}])
        self.assertEqual(st, 201)
        self.h.handle("PATCH", f"/api/transactions/{t2}", {}, {"category": "fun"})
        self.h.handle("PATCH", f"/api/transactions/{t3}", {}, {"category": "groceries"})
        user_splits = self.splits(t1)
        r1 = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        r2 = self.receipt("walmart", [("groceries", 4000)], day="2030-06-11")
        r3 = self.receipt("walmart", [("groceries", 5000)], day="2030-06-12")
        self.sync()
        self.assertEqual((self.status(r1), self.match_info(r1)["reason"]), ("asked", "user_split"))
        self.assertEqual((self.status(r2), self.match_info(r2)["reason"]), ("asked", "user_category"))
        self.assertEqual(self.status(r3), "linked")
        self.assertEqual(self.splits(t1), user_splits)
        self.assertEqual(self.conn.execute("SELECT category FROM txn_overrides WHERE transaction_id=?", (t2,)).fetchone()[0], "fun")
        cards = {c["key"]: c for c in self.h.checks()["items"]}
        self.assertEqual([o["action"] for o in cards[f"match:{r1}"]["options"]], ["link", "keep_mine"])
        self.assertIn("Use the receipt's split", cards[f"match:{r1}"]["options"][0]["label"])
        self.recon()

    def test_more_than_twelve_categories_fold_the_smallest_into_their_parent(self):
        cats = ["groceries", "household", "health.pharmacy", "health.care", "dining.restaurants", "dining.coffee", "shopping.online",
                "shopping.clothing", "shopping.home", "tech.hardware", "tech.gadgets", "fun.games", "fun.events", "personal.hair", "personal.gifts"]
        lines = [(c, 100 * (k + 1)) for k, c in enumerate(cats)]
        tid = self.charge("t-many", sum(c for _, c in lines))
        self.receipt("walmart", lines)
        self.sync()
        sp = self.splits(tid)
        self.assertLessEqual(len(sp), 12)
        self.assertEqual(sum(x[2] for x in sp), sum(c for _, c in lines))
        self.assertTrue(all(x[1] in TAX.nodes for x in sp))
        folded = dict(match.fold({"health": 5, "health.care": 1, **{c: 10 + k for k, c in enumerate([x for x in cats if not x.startswith("health")][:11])}}, TAX))
        self.assertEqual((len(folded), folded["health"], "health.care" in folded), (12, 6, False))
        self.recon()

    def test_the_learned_store_map_matches_a_merchant_whose_name_does_not(self):
        self.charge("t-wm", 1234, merchant="WM Supercenter")
        rid = self.receipt("walmart", [("groceries", 1234)])
        self.sync()
        self.assertEqual(self.links(rid), [])
        st, res = self.fb(target="receipt", id=f"{rid}:t-wm", action="link")
        self.assertEqual(st, 201, res)
        self.assertEqual(json.loads(hubdb.get_setting(self.conn, match.STORE_MAP)), {"walmart": ["wm supercenter"]})
        self.charge("t-wm2", 4321, merchant="WM Supercenter", day="2030-06-12")
        r2 = self.receipt("walmart", [("groceries", 4321)], day="2030-06-12")
        self.sync()
        self.assertEqual(self.links(r2), [("t-wm2", "linked", "groceries")])


class TwinFinder(MatchCase):
    def hinted(self, cents=4200, lines=None) -> int:
        self.charge("p-1", cents, pending=1)
        rid = self.receipt("walmart", lines or [("groceries", cents // 2), ("household", cents - cents // 2)])
        self.sync()
        self.assertEqual(self.status(rid), "pending_hint")
        return rid

    def test_one_posted_twin_moves_the_link_and_writes_the_split(self):
        rid = self.hinted()
        self.vanish("p-1")
        self.charge("t-1", 4200, day="2030-06-11")
        counts = self.sync()
        self.assertEqual(counts.get("twin_moved"), 1, counts)
        self.assertEqual(self.links(rid), [("t-1", "linked", None)])
        self.assertEqual(sum(x[2] for x in self.splits("t-1")), 4200)
        self.recon()

    def test_pending_transaction_id_is_used_first(self):
        rid = self.hinted()
        self.charge("t-decoy", 4200, day="2030-06-10")
        self.charge("t-1", 4200, day="2030-06-12", pending_id="p-1")
        counts = self.sync()
        self.assertEqual(counts.get("twin_moved"), 1, counts)
        self.assertEqual(self.links(rid), [("t-1", "linked", None)])
        self.assertEqual(self.splits("t-decoy"), [])
        self.recon()

    def test_no_twin_drops_the_vanished_id_and_asks_keeping_the_snapshot(self):
        rid = self.hinted()
        self.vanish("p-1")
        self.sync()
        self.assertEqual((self.status(rid), self.links(rid)), ("asked", []))
        m = self.match_info(rid)
        self.assertEqual((m["reason"], m["candidates"]), ("twin_lost", []))
        self.assertEqual(m["pending"], {"account_id": fixture.CHK, "amount_cents": -4200, "date": DAY, "merchant_key": "walmart"})
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        card = next(c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}")
        self.assertEqual([o["action"] for o in card["options"]], ["none"])
        self.recon()
        self.sync()
        self.assertEqual(self.match_info(rid)["pending"]["amount_cents"], -4200)

    def test_several_twins_ask_with_the_candidates(self):
        rid = self.hinted()
        self.vanish("p-1")
        self.charge("t-1", 4200, day="2030-06-10")
        self.charge("t-2", 4200, day="2030-06-11")
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        self.assertEqual([x[:2] for x in self.links(rid)], [("t-1", "asked"), ("t-2", "asked")])
        self.assertEqual(self.match_info(rid)["candidates"], ["t-1", "t-2"])
        self.assertIn("pending", self.match_info(rid))
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        self.recon()

    def test_another_account_or_merchant_is_not_a_twin_and_pending_is_never_split(self):
        rid = self.hinted()
        self.vanish("p-1")
        self.charge("t-card", 4200, account=fixture.CARD, merchant="Walmart")
        self.charge("p-2", 4200, pending=1, day="2030-06-11")
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        self.recon()

    def test_a_link_on_any_vanished_id_is_dropped_so_no_orphan_survives(self):
        self.charge("t-a", 2500)
        self.charge("t-b", 2500, day="2030-06-11")
        rid = self.receipt("walmart", [("groceries", 2500)])
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        self.vanish("t-a")
        self.sync()
        self.assertEqual(self.links(rid), [("t-b", "linked", "groceries")])
        self.vanish("t-b")
        self.sync()
        self.assertEqual((self.status(rid), self.links(rid)), ("decoded", []))
        self.recon()


class UnlinkUndo(MatchCase):
    def test_link_unlink_rerun_keeps_it_unlinked_and_your_split_back_byte_for_byte_then_undo_matches_again(self):
        tid = self.charge("t-1", 3000)
        st, kfb = self.fb(target="txn", id=tid, action="split", parts=[{"category": "fun", "amount_cents": 1000}, {"category": "household", "amount_cents": 2000}])
        self.assertEqual(st, 201)
        user_splits = rows(self.conn, "SELECT * FROM txn_splits WHERE transaction_id=? ORDER BY rowid", (tid,))
        rid = self.receipt("walmart", [("groceries", 1200), ("household", 1800)])
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        st, lk = self.fb(target="receipt", id=f"{rid}:{tid}", action="link")
        self.assertEqual(st, 201, lk)
        self.assertEqual(lk["check_key"], f"match:{rid}")
        self.assertEqual({x[1]: x[2] for x in self.splits(tid)}, {"groceries": 1200, "household": 1800})
        self.assertTrue(all(x[3] == "receipt" for x in self.splits(tid)))
        self.recon()
        linked = self.dump()
        st, ul = self.fb(target="receipt", id=str(rid), action="unlink")
        self.assertEqual(st, 201, ul)
        self.assertIn("your own split is back", ul["summary"])
        self.assertGreaterEqual(ul["applied"]["transactions"], 1)
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits WHERE transaction_id=? ORDER BY rowid", (tid,)), user_splits)
        self.assertEqual(self.links(rid), [(tid, "rejected", None)])
        self.recon()
        for _ in range(2):
            self.sync()
            self.assertEqual(self.links(rid), [(tid, "rejected", None)])
            self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits WHERE transaction_id=? ORDER BY rowid", (tid,)), user_splits)
            self.assertEqual(self.status(rid), "decoded")
        st, res = self.undo(lk["id"])
        self.assertEqual(st, 409)
        st, res = self.undo(ul["id"])
        self.assertEqual(st, 200, res)
        self.assertEqual(self.dump(), linked)
        self.sync()
        self.assertEqual(self.dump()["txn_splits"], linked["txn_splits"])
        st, res = self.undo(lk["id"])
        self.assertEqual(st, 200, res)
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits WHERE transaction_id=? ORDER BY rowid", (tid,)), user_splits)
        self.assertEqual(self.status(rid), "asked")
        self.recon()

    def test_an_auto_match_unlinked_stays_unlinked_and_undoing_the_rejection_lets_it_match(self):
        tid = self.charge("t-1", 3000)
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        self.sync()
        self.assertEqual(self.status(rid), "linked")
        st, ul = self.fb(target="receipt", id=str(rid), action="unlink")
        self.assertEqual(st, 201, ul)
        self.assertEqual(self.splits(tid), [])
        self.sync()
        self.assertEqual((self.status(rid), self.links(rid)), ("decoded", [(tid, "rejected", None)]))
        st, _ = self.undo(ul["id"])
        self.assertEqual(st, 200)
        self.assertEqual(self.links(rid), [(tid, "linked", None)])
        self.assertEqual(rows(self.conn, "SELECT count(*) FROM receipt_links WHERE state='rejected'"), [(0,)])
        self.sync()
        self.assertEqual(self.status(rid), "linked")
        self.recon()

    def test_a_rejected_pending_pair_follows_its_charge_to_the_posted_id(self):
        self.charge("p-1", 2000, pending=1)
        rid = self.receipt("walmart", [("groceries", 2000)])
        self.sync()
        st, _ = self.fb(target="receipt", id=str(rid), action="unlink")
        self.assertEqual(st, 201)
        self.charge("t-1", 2000, day="2030-06-11", pending_id="p-1")
        self.sync()
        self.assertEqual(self.links(rid), [("t-1", "rejected", None)])
        self.recon()

    def test_one_category_over_your_category_his_label_and_note_untouched_and_undo_clean(self):
        tid = self.charge("t-1", 3000)
        self.h.handle("PATCH", f"/api/transactions/{tid}", {}, {"category": "fun", "merchant_label": "Mine", "note": "a note"})
        user_row = rows(self.conn, "SELECT * FROM txn_overrides")
        rid = self.receipt("walmart", [("groceries", 3000)])
        self.sync()
        self.assertEqual(self.match_info(rid)["reason"], "user_category")
        self.assertEqual(self.h.transaction(tid)["category"], "fun")
        before = self.dump()
        st, lk = self.fb(target="receipt", id=f"{rid}:{tid}", action="link")
        self.assertEqual(st, 201, lk)
        v = self.h.transaction(tid)
        self.assertEqual((v["category"], v["category_source"], v["merchant"], v["note"]), ("groceries", "receipt", "Mine", "a note"))
        self.recon()
        st, ul = self.fb(target="receipt", id=str(rid), action="unlink")
        self.assertEqual(st, 201)
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_overrides"), user_row)
        self.assertEqual(self.undo(ul["id"])[0], 200)
        self.assertEqual(self.undo(lk["id"])[0], 200)
        self.assertEqual(self.dump(), before)
        self.recon()

    def test_keep_mine_and_none_of_these(self):
        tid = self.charge("t-1", 3000)
        self.h.handle("PATCH", f"/api/transactions/{tid}", {}, {"category": "fun"})
        rid = self.receipt("walmart", [("groceries", 3000)])
        self.sync()
        before = self.dump()
        st, km = self.fb(target="receipt", id=f"{rid}:{tid}", action="keep_mine")
        self.assertEqual(st, 201, km)
        self.assertEqual((self.status(rid), self.links(rid)), ("linked", [(tid, "linked", None)]))
        self.assertEqual(self.h.transaction(tid)["category"], "fun")
        self.recon()
        self.sync()
        self.assertEqual(self.status(rid), "linked")
        self.assertEqual(self.undo(km["id"])[0], 200)
        self.assertEqual(self.dump(), before)
        for k, day in enumerate(("2030-06-11", "2030-06-12")):
            self.charge(f"t-n{k}", 2222, day=day)
        r2 = self.receipt("walmart", [("groceries", 2222)])
        self.sync()
        st, no = self.fb(target="receipt", id=str(r2), action="none")
        self.assertEqual(st, 201, no)
        self.assertEqual([x[1] for x in self.links(r2)], ["rejected", "rejected"])
        self.sync()
        self.assertEqual((self.status(r2), [x[1] for x in self.links(r2)]), ("decoded", ["rejected", "rejected"]))
        self.assertNotIn(f"match:{r2}", {c["key"] for c in self.h.checks()["items"]})
        self.recon()

    def test_you_splitting_a_receipt_split_charge_keeps_his_split_and_undo_is_exact(self):
        tid = self.charge("t-1", 3000)
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        self.sync()
        before = self.dump()
        st, ks = self.fb(target="txn", id=tid, action="split", parts=[{"category": "fun", "amount_cents": 1500}, {"category": "household", "amount_cents": 1500}])
        self.assertEqual(st, 201, ks)
        self.assertEqual({x[3] for x in self.splits(tid)}, {"user"})
        self.assertTrue(self.match_info(rid)["kept"])
        self.recon()
        self.sync()
        self.assertEqual({x[3] for x in self.splits(tid)}, {"user"})
        self.assertEqual(self.undo(ks["id"])[0], 200)
        self.assertEqual(self.dump(), before)
        self.recon()

    def test_teaching_a_line_recuts_a_linked_receipts_split_and_undo_is_exact(self):
        tid = self.charge("t-1", 3000)
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        self.sync()
        before = self.dump()
        st, res = self.h.handle("POST", "/api/feedback", {}, {"target": "item", "id": f"{rid}:1", "action": "category", "scope": "this", "category": "household"})
        self.assertEqual(st, 201, res)
        self.assertEqual(self.links(rid), [(tid, "linked", "household")])
        self.assertEqual(self.splits(tid), [])
        self.recon()
        self.assertEqual(self.undo(res["id"])[0], 200)
        self.assertEqual(self.dump(), before)

    def test_refusals(self):
        tid = self.charge("t-1", 3000)
        self.charge("t-2", 2999, day="2030-06-11")
        rid = self.receipt("walmart", [("groceries", 3000)])
        self.assertEqual(self.fb(target="receipt", id="999", action="unlink")[0], 404)
        self.assertEqual(self.fb(target="receipt", id=str(rid), action="link")[0], 400)
        self.assertEqual(self.fb(target="receipt", id=f"{rid}:{tid}", action="unlink")[0], 400)
        self.assertEqual(self.fb(target="receipt", id=str(rid), action="unlink")[0], 409)
        self.assertEqual(self.fb(target="receipt", id=str(rid), action="none")[0], 409)
        self.assertEqual(self.fb(target="receipt", id=f"{rid}:t-2", action="link")[0], 400)
        self.assertEqual(self.fb(target="receipt", id=f"{rid}:nope", action="link")[0], 404)
        self.assertEqual(self.fb(target="receipt", id=f"{rid}:{tid}", action="keep_mine")[0], 409)
        self.assertEqual(self.fb(target="receipt", id=f"{rid}:{tid}", action="link", category="fun")[0], 400)
        self.assertEqual(self.fb(target="receipt", id=str(rid), action="keep_photo")[0], 409)
        self.sync()
        self.assertEqual(self.fb(target="receipt", id=f"{rid}:{tid}", action="link")[0], 409)
        self.h.cfg.receipts = False
        self.assertEqual(self.fb(target="receipt", id=str(rid), action="unlink")[0], 404)


class Duplicates(MatchCase):
    def test_keep_the_better_photo_swaps_the_primary_without_double_counting(self):
        tid = self.charge("t-1", 3000)
        p = self.receipt("walmart", [("groceries", 1000), ("household", 2000)], key="walmart|9901|txn:1|2030-06-10T10:15|3000", alias="txn:walmart:9901:1")
        dup = self.receipt("walmart", [(None, 1000), (None, 2000)], status="duplicate", key="walmart|9901|txn:1|2030-06-10T10:15|3000", duplicate_of=p)
        self.conn.execute("UPDATE receipt_items SET description='MILK', raw_text='MILK' WHERE receipt_id=? AND line=1", (dup,))
        self.sync()
        self.assertEqual((self.status(p), self.status(dup)), ("linked", "duplicate"))
        before = self.dump()
        self.assertEqual(self.recon()["receipt_once"]["ok"], True)
        st, res = self.fb(target="receipt", id=str(dup), action="keep_photo")
        self.assertEqual(st, 201, res)
        self.assertEqual((self.status(dup), self.status(p)), ("linked", "duplicate"))
        self.assertEqual(self.conn.execute("SELECT duplicate_of FROM receipts WHERE id=?", (p,)).fetchone()[0], dup)
        self.assertEqual(self.links(dup), [(tid, "linked", None)])
        self.assertEqual({x[4] for x in self.splits(tid)}, {dup})
        self.assertEqual(sum(x[2] for x in self.splits(tid)), 3000)
        self.assertEqual(rows(self.conn, "SELECT receipt_id FROM receipt_aliases"), [(dup,)])
        self.recon()
        self.sync()
        self.assertEqual((self.status(dup), self.status(p)), ("linked", "duplicate"))
        self.assertEqual(self.undo(res["id"])[0], 200)
        self.assertEqual(self.dump(), before)
        self.recon()


class Invariants(MatchCase):
    def setup_all(self):
        self.charge("t-multi", 3000)
        self.charge("t-one", 2000, day="2030-06-11")
        self.charge("p-hint", 1500, pending=1, day="2030-06-12")
        self.charge("t-ask1", 1700, day="2030-06-12")
        self.charge("t-ask2", 1700, day="2030-06-13")
        self.charge("t-rej", 1900, day="2030-06-13")
        a = self.receipt("walmart", [("groceries", 1000), ("household", 2000)], key="k-a")
        b = self.receipt("walmart", [("groceries", 2000)], day="2030-06-11", key="k-b")
        c = self.receipt("walmart", [("groceries", 1500)], day="2030-06-12", key="k-c")
        d = self.receipt("walmart", [("groceries", 1700)], day="2030-06-12", key="k-d")
        e = self.receipt("walmart", [("groceries", 1900)], day="2030-06-13", key="k-e")
        f = self.receipt("walmart", [("groceries", 3000)], status="duplicate", key="k-a", duplicate_of=a)
        self.sync()
        self.assertEqual(self.fb(target="receipt", id=str(e), action="unlink")[0], 201)
        return a, b, c, d, e, f

    def failed(self) -> list[str]:
        self.h._bump()
        return [c["id"] for c in self.h.data()["reconcile"]["checks"] if not c["ok"]]

    def test_all_pass_with_receipts_linked_hinted_asked_rejected_and_duplicated(self):
        a, b, c, d, e, f = self.setup_all()
        self.assertEqual([self.status(x) for x in (a, b, c, d, e, f)], ["linked", "linked", "pending_hint", "asked", "decoded", "duplicate"])
        checks = self.recon()
        for cid in ("receipts_add_up", "receipt_one_charge", "receipt_orphans", "receipt_once"):
            self.assertTrue(checks[cid]["ok"], checks[cid])

    def test_each_broken_shape_turns_only_its_own_check_red(self):
        a, b, c, d, e, f = self.setup_all()
        self.assertEqual(self.failed(), [])
        self.conn.execute("UPDATE txn_splits SET amount_cents=amount_cents-1 WHERE receipt_id=? AND part=1", (a,))
        self.assertEqual(self.failed(), ["receipts_add_up"])
        self.conn.execute("UPDATE txn_splits SET amount_cents=amount_cents+1 WHERE receipt_id=? AND part=1", (a,))
        self.charge("t-one2", 2000, day="2030-06-11")
        self.conn.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, category, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                          (b, "t-one2", "linked", "groceries", hubdb.now(), hubdb.now()))
        self.assertEqual(self.failed(), ["receipt_one_charge"])
        self.conn.execute("DELETE FROM receipt_links WHERE transaction_id='t-one2'")
        self.vanish("p-hint")
        self.assertEqual(self.failed(), ["receipt_orphans"])
        self.sync()
        self.assertEqual(self.failed(), [])
        self.conn.execute("UPDATE receipts SET status='decoded' WHERE id=?", (f,))
        self.assertEqual(self.failed(), ["receipt_once"])

    def test_your_own_split_on_a_vanished_pending_row_is_a_note_not_red(self):
        tid = self.charge("p-user", 3000, pending=1)
        self.assertEqual(self.fb(target="txn", id=tid, action="split", parts=[{"category": "fun", "amount_cents": 1000}, {"category": "household", "amount_cents": 2000}])[0], 201)
        self.vanish(tid)
        checks = self.recon()
        self.assertIn("notes: 1 of your own splits on a vanished charge", checks["receipt_orphans"]["detail"])


class Jobs(MatchCase):
    def test_receipts_match_and_receipts_reconcile_print_counts_only(self):
        self.charge("t-1", 3000)
        self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.money_db), }
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["receipts-match"]), 0)
        self.assertEqual(json.loads(out.getvalue().split(" ", 1)[1]), {"linked": 1})
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["receipts-reconcile", "--counts"]), 0)
        res = json.loads(out.getvalue())
        self.assertTrue(res["ok"])
        self.assertEqual(set(res), {"ok", "checks", "counts"})
        self.assertTrue(all(set(c) == {"id", "ok"} for c in res["checks"]))
        self.assertIn("receipt_orphans", {c["id"] for c in res["checks"]})
        self.assertEqual(res["counts"]["links"], {"linked": 1})
        self.assertEqual(res["counts"]["receipt_split_rows"], 2)
        self.assertNotIn("3000", out.getvalue().replace('"transactions"', ""))
        self.assertNotIn("walmart", out.getvalue().lower())

    class Src:
        name = "fake"

        @staticmethod
        def sync(cfg):
            return {"added": 1, "modified": 0, "removed": 0}

    def test_the_sync_job_matches_after_the_bank_source_and_a_failure_never_blocks_it(self):
        order = []
        res = syncer.run(self.conn, self.cfg.data_dir, self.Src, receipts=lambda: order.append("receipts") or {"linked": 0})
        self.assertEqual((order, res["state"], res["receipts"]), (["receipts"], "done", {"linked": 0}))
        hubdb.set_setting(self.conn, "sync.state", json.dumps({"state": "idle"}))

        def boom():
            raise RuntimeError("x")
        res = syncer.run(self.conn, self.cfg.data_dir, self.Src, receipts=boom)
        self.assertEqual(res["state"], "done")
        self.assertIn("matching receipts failed", res["error"])

    def test_the_sync_command_runs_the_matcher_under_the_heavy_lock(self):
        src = (ROOT / "moneyhub_oss" / "cli.py").read_text()
        self.assertIn("receipts=match_receipts", src)
        self.assertIn("heavylock.hold(cfg.data_dir)", src)


class PendingPicks(MatchCase):

    def user_picks_pending(self, store: str) -> tuple[int, dict]:
        self.charge("p-1", 3000, pending=1, merchant="Walmart" if store == "walmart" else "Corner Shop")
        if store == "walmart":
            self.charge("p-2", 3000, pending=1, day="2030-06-11")
        rid = self.receipt(store, [("groceries", 1000), ("household", 2000)])
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        st, res = self.fb(target="receipt", id=f"{rid}:p-1", action="link")
        self.assertEqual(st, 201, res)
        self.assertEqual((self.status(rid), self.match_info(rid)), ("pending_hint", {"by": "user"}))
        return rid, res

    def test_your_pick_of_one_of_two_pending_charges_survives_syncs_and_undoes(self):
        rid, res = self.user_picks_pending("walmart")
        before = self.dump()
        for _ in range(2):
            self.sync()
            self.assertEqual(self.dump(), before)
        self.assertNotIn(f"match:{rid}", {c["key"] for c in self.h.checks()["items"]})
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        self.recon()
        st, un = self.undo(res["id"])
        self.assertEqual(st, 200, un)
        self.assertEqual(self.status(rid), "asked")

    def test_your_pending_pick_moves_to_its_posted_twin_and_splits(self):
        rid, _ = self.user_picks_pending("walmart")
        self.sync()
        self.charge("t-1", 3000, day="2030-06-12", pending_id="p-1")
        counts = self.sync()
        self.assertEqual(counts.get("twin_moved"), 1, counts)
        self.assertEqual(self.links(rid), [("t-1", "linked", None)])
        self.assertEqual({x[1]: x[2] for x in self.splits("t-1")}, {"groceries": 1000, "household": 2000})
        self.assertEqual(self.match_info(rid), {"by": "user"})
        self.recon()

    def test_your_pending_pick_at_an_unknown_store_survives_and_links_when_it_posts_under_the_same_id(self):
        rid, _ = self.user_picks_pending("generic")
        self.sync()
        self.assertEqual(self.status(rid), "pending_hint")
        c = sqlite3.connect(self.money_db)
        c.execute("UPDATE transactions SET pending=0 WHERE transaction_id='p-1'")
        c.commit()
        c.close()
        self.sync()
        self.assertEqual(self.links(rid), [("p-1", "linked", None)])
        self.assertEqual(sum(x[2] for x in self.splits("p-1")), 3000)
        self.recon()

    def test_a_category_that_nets_negative_asks_and_nets_into_the_biggest_part_on_yes(self):
        tid = self.charge("t-1", 4000)
        rid = self.receipt("walmart", [("groceries", 3000), ("household", 1500), ("fun", -500)])
        self.sync()
        self.assertEqual((self.status(rid), self.match_info(rid)["reason"]), ("asked", "lines"))
        card = next(c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}")
        self.assertIn("below zero", card["question"])
        self.assertEqual([o["action"] for o in card["options"]], ["link", "none"])
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        before = self.dump()
        st, res = self.fb(target="receipt", id=f"{rid}:{tid}", action="link")
        self.assertEqual(st, 201, res)
        self.assertEqual({x[1]: x[2] for x in self.splits(tid)}, {"groceries": 2500, "household": 1500})
        self.assertTrue(self.match_info(rid)["netted"])
        self.recon()
        self.sync()
        self.assertEqual({x[1]: x[2] for x in self.splits(tid)}, {"groceries": 2500, "household": 1500})
        self.assertEqual(self.undo(res["id"])[0], 200)
        self.assertEqual(self.dump(), before)

    def test_a_charge_that_vanishes_during_a_pass_is_retried_on_a_fresh_view(self):
        self.charge("p-1", 3000, pending=1)
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        real = match.bank_view
        calls = []

        def racing(conn, money_db, tax):
            view = real(conn, money_db, tax)
            if not calls:
                self.vanish("p-1")
                self.charge("t-1", 3000, day="2030-06-11")
            calls.append(1)
            return view
        c = rstore.open_store(self.cfg.hub_db)
        try:
            with mock.patch.object(match, "bank_view", racing):
                counts = match.run_job(c, self.money_db)
        finally:
            c.close()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("stale_view", counts)
        self.assertEqual(self.links(rid), [("t-1", "linked", None)])
        self.recon()

    def test_an_older_rule_undo_waits_for_a_later_receipt_answer_so_both_stay_undoable(self):
        self.charge("t-0", 3000)
        rid0 = self.receipt("walmart", [("groceries", 1000), ("household", 2000)], key="k0")
        self.sync()
        st, f0 = self.h.handle("POST", "/api/feedback", {}, {"target": "item", "id": f"{rid0}:1", "action": "category", "scope": "store", "category": "fun"})
        self.assertEqual(st, 201, f0)
        self.charge("t-2", 3000, day="2030-06-20")
        self.charge("t-3", 3000, day="2030-06-21")
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)], day="2030-06-20", key="k1")
        rcat.recategorize(self.conn, hubdb.load_taxonomy(self.conn), rcat.defaults_from_txns(self.h.data()["txns"]), [rid])
        self.assertEqual(self.conn.execute("SELECT category, cat_source FROM receipt_items WHERE receipt_id=? AND line=1", (rid,)).fetchone()[:],
                         ("fun", "store_name"))
        self.h._bump()
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        st, f1 = self.fb(target="receipt", id=f"{rid}:t-2", action="link")
        self.assertEqual(st, 201, f1)
        linked = self.dump()
        st, res = self.undo(f0["id"])
        self.assertEqual(st, 409, res)
        self.assertEqual(self.dump(), linked)
        self.sync()
        self.assertEqual(self.dump()["txn_splits"], linked["txn_splits"])
        self.assertEqual(self.undo(f1["id"])[0], 200)
        self.assertEqual(self.undo(f0["id"])[0], 200)
        line = self.conn.execute("SELECT category, cat_source FROM receipt_items WHERE receipt_id=? AND line=1", (rid,)).fetchone()
        self.assertNotEqual(tuple(line), ("fun", "store_name"))
        self.sync()
        self.recon()

    def test_an_undo_made_by_a_newer_version_is_a_clean_409(self):
        stamp = hubdb.now()
        before = self.dump()
        fid = self.conn.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, before, summary) VALUES(?,?,?,?,?,?,?)",
                                (stamp, "receipt", "1", "future", "{}", json.dumps({"entries": [{"table": "receipt_future", "key": 1, "rows": []}]}),
                                 "from a newer version")).lastrowid
        st, res = self.undo(fid)
        self.assertEqual(st, 409, res)
        self.assertIn("newer version", res["error"])
        self.assertEqual(self.dump(), before)


class PicksThatVanishOrReprice(MatchCase):

    def user_picks_p1(self) -> int:
        self.charge("p-1", 3000, pending=1)
        self.charge("p-2", 3000, pending=1, day="2030-06-11")
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        self.sync()
        st, res = self.fb(target="receipt", id=f"{rid}:p-1", action="link")
        self.assertEqual(st, 201, res)
        return rid

    def setpost(self, tid: str, cents: int | None = None) -> None:
        c = sqlite3.connect(self.money_db)
        c.execute("UPDATE transactions SET pending=0" + (", amount_cents=?" if cents is not None else "") + " WHERE transaction_id=?",
                  ((cents, tid) if cents is not None else (tid,)))
        c.commit()
        c.close()

    def test_your_pick_vanishing_without_a_twin_asks_and_never_picks_the_other(self):
        rid = self.user_picks_p1()
        self.vanish("p-1")
        for _ in range(2):
            self.sync()
            self.assertEqual(self.status(rid), "asked")
            self.assertEqual(self.links(rid), [("p-2", "asked", None)])
            m = self.match_info(rid)
            self.assertEqual((m["reason"], m["by"], m["candidates"]), ("twin_lost", "user", ["p-2"]))
            self.assertEqual(m["pending"]["amount_cents"], -3000)
        card = next(c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}")
        self.assertEqual([o["action"] for o in card["options"]], ["link", "none"])
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        self.recon()

    def test_the_charge_you_passed_over_posting_is_not_split(self):
        rid = self.user_picks_p1()
        self.vanish("p-1")
        self.sync()
        self.charge("t-2", 3000, day="2030-06-11", pending_id="p-2")
        self.sync()
        self.assertEqual(self.status(rid), "asked")
        self.assertEqual(self.links(rid), [("t-2", "asked", None)])
        self.assertEqual(self.splits("t-2"), [])
        st, no = self.fb(target="receipt", id=str(rid), action="none")
        self.assertEqual(st, 201, no)
        self.sync()
        self.assertEqual((self.status(rid), self.match_info(rid)), ("decoded", None))
        self.recon()

    def test_a_lost_pending_charge_that_was_not_your_pick_still_links_a_single_posted_one(self):
        self.charge("p-1", 3000, pending=1)
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        self.sync()
        self.assertEqual(self.status(rid), "pending_hint")
        self.vanish("p-1")
        self.charge("t-1", 3000, day="2030-06-11", merchant="Walmart Supercenter")
        self.sync()
        self.assertEqual(self.links(rid), [("t-1", "linked", None)])
        self.assertEqual(sum(x[2] for x in self.splits("t-1")), 3000)
        self.recon()

    def test_your_pick_posting_at_another_amount_asks_about_the_amount_and_its_answers_work(self):
        rid = self.user_picks_p1()
        self.setpost("p-1", 3100)
        self.sync()
        self.assertEqual((self.status(rid), self.match_info(rid)), ("asked", {"by": "user", "reason": "amount", "candidates": ["p-1"]}))
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        card = next(c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}")
        self.assertIn("different amount", card["question"])
        self.assertEqual([o["action"] for o in card["options"]], ["none", "later"])
        st, res = self.h.handle("POST", f"/api/checks/match:{rid}", {}, {"action": "later"})
        self.assertEqual(st, 200, res)
        self.sync()
        self.assertEqual(self.links(rid), [("p-1", "asked", None)])
        self.setpost("p-1", 3000)
        self.sync()
        self.assertEqual(self.links(rid), [("p-1", "linked", None)])
        self.assertEqual(self.match_info(rid), {"by": "user"})
        self.recon()

    def test_not_this_charge_on_the_amount_card(self):
        rid = self.user_picks_p1()
        self.setpost("p-1", 3100)
        self.sync()
        st, res = self.fb(target="receipt", id=str(rid), action="none")
        self.assertEqual(st, 201, res)
        self.sync()
        self.assertEqual(self.links(rid)[0], ("p-1", "rejected", None))
        self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
        self.recon()

    def receipts_reconcile(self) -> None:
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.money_db), }
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["receipts-reconcile", "--counts"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"], out.getvalue())
        self.recon()

    def test_your_pick_at_another_amount_then_gone_asks_and_never_picks_the_other(self):
        rid = self.user_picks_p1()
        self.setpost("p-1", 3100)
        self.sync()
        self.assertEqual(self.match_info(rid)["reason"], "amount")
        self.vanish("p-1")
        for _ in range(2):
            self.sync()
            self.assertEqual(self.status(rid), "asked")
            self.assertEqual(self.links(rid), [("p-2", "asked", None)])
            m = self.match_info(rid)
            self.assertEqual((m["reason"], m["by"], m["candidates"]), ("twin_lost", "user", ["p-2"]))
            self.assertEqual(m["pending"]["amount_cents"], -3000)
            self.assertEqual(rows(self.conn, "SELECT * FROM txn_splits"), [])
            self.receipts_reconcile()
        card = next(c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}")
        self.assertEqual([o["action"] for o in card["options"]], ["link", "none"])
        before = self.dump()
        st, no = self.fb(target="receipt", id=str(rid), action="none")
        self.assertEqual(st, 201, no)
        self.assertEqual(self.undo(no["id"])[0], 200)
        self.assertEqual(self.dump(), before)
        self.receipts_reconcile()
        st, res = self.fb(target="receipt", id=f"{rid}:p-2", action="link")
        self.assertEqual(st, 201, res)
        self.sync()
        self.assertEqual((self.links(rid), self.splits("p-2")), ([("p-2", "pending_hint", None)], []))
        self.charge("t-2", 3000, day="2030-06-11", pending_id="p-2")
        self.sync()
        self.assertEqual(self.links(rid), [("t-2", "linked", None)])
        self.assertEqual(self.match_info(rid), {"by": "user"})
        self.assertEqual(sorted(x[2] for x in self.splits("t-2")), [1000, 2000])
        self.sync()
        self.assertEqual(self.links(rid), [("t-2", "linked", None)])
        self.receipts_reconcile()


class KeepWaiting(MatchCase):

    def setpost(self, tid: str, cents: int) -> None:
        c = sqlite3.connect(self.money_db)
        c.execute("UPDATE transactions SET pending=0, amount_cents=? WHERE transaction_id=?", (cents, tid))
        c.commit()
        c.close()

    def card(self, rid: int) -> dict | None:
        return next((c for c in self.h.checks()["items"] if c["key"] == f"match:{rid}"), None)

    def marks(self) -> list[tuple]:
        return rows(self.conn, "SELECT key, action FROM check_marks ORDER BY key")

    def pick_p1_at_other_amount(self, others=(("p2", 1, "2030-06-11"),)) -> int:
        self.charge("p1", 3000, pending=1)
        for tid, pend, day in others:
            self.charge(tid, 3000, pending=pend, day=day)
        rid = self.receipt("walmart", [("groceries", 1000), ("household", 2000)])
        self.sync()
        st, res = self.fb(target="receipt", action="link", id=f"{rid}:p1")
        self.assertEqual(st, 201, res)
        self.setpost("p1", -3200)
        self.sync()
        self.assertEqual(self.match_info(rid).get("reason"), "amount")
        return rid

    def keep_waiting(self, rid: int) -> None:
        st, res = self.h.handle("POST", f"/api/checks/match:{rid}", {}, {"action": "later"})
        self.assertEqual(st, 200, res)
        self.assertIsNone(self.card(rid))
        self.assertEqual(self.marks(), [(f"match:{rid}", "later")])

    def test_keep_waiting_then_the_bank_removes_the_pick_shows_the_new_question(self):
        rid = self.pick_p1_at_other_amount()
        self.keep_waiting(rid)
        self.vanish("p1")
        self.sync(); self.sync()
        self.assertEqual(self.status(rid), "asked")
        m = self.match_info(rid)
        self.assertEqual((m["reason"], m["by"], m["candidates"]), ("twin_lost", "user", ["p2"]))
        c = self.card(rid)
        self.assertIsNotNone(c, "the new question must show: you deferred a different one")
        self.assertEqual([o["action"] for o in c["options"]], ["link", "none"])
        self.assertEqual(self.marks(), [])
        self.assertIs(self.h.handle("GET", f"/api/receipts/{rid}", {}, None)[1]["match"]["later"], False)
        self.assertEqual(rows(self.conn, "SELECT count(*) FROM txn_splits WHERE source='receipt'"), [(0,)])
        self.recon()

    def test_keep_waiting_holds_while_the_question_is_the_same(self):
        rid = self.pick_p1_at_other_amount()
        self.keep_waiting(rid)
        self.sync(); self.sync()
        self.assertEqual(self.match_info(rid).get("reason"), "amount")
        self.assertIsNone(self.card(rid))
        self.assertEqual(self.marks(), [(f"match:{rid}", "later")])
        self.assertIs(self.h.handle("GET", f"/api/receipts/{rid}", {}, None)[1]["match"]["later"], True)

    def test_an_answer_that_clears_the_mark_undoes_exactly(self):
        rid = self.pick_p1_at_other_amount()
        self.keep_waiting(rid)
        before = {**self.dump(), "check_marks": self.marks()}
        st, res = self.fb(target="receipt", action="none", id=str(rid))
        self.assertEqual(st, 201, res)
        self.assertEqual(self.marks(), [])
        self.assertEqual(self.undo(res["id"])[0], 200)
        self.assertEqual({**self.dump(), "check_marks": self.marks()}, before)
        self.assertIsNone(self.card(rid))
        self.recon()

    def test_the_zero_candidate_card_never_says_was_pending(self):
        rid = self.pick_p1_at_other_amount(others=())
        self.vanish("p1")
        self.sync()
        a = self.card(rid)
        self.assertEqual((a["reason"], a["candidates"]), ("twin_lost", []))
        self.charge("q1", 4200, pending=1, merchant="Target")
        rid2 = self.receipt("target", [("household", 4200)])
        self.sync()
        self.assertEqual(self.status(rid2), "pending_hint")
        self.vanish("q1")
        self.sync()
        b = self.card(rid2)
        self.assertEqual((b["reason"], b["candidates"]), ("twin_lost", []))
        for c, store in ((a, "Walmart"), (b, "Target")):
            self.assertNotIn("pending", c["question"])
            self.assertEqual(c["question"], f"Your {store} charge left the bank's list; no posted charge matches it yet")
            self.assertEqual([o["label"] for o in c["options"]], ["Stop looking"])
        self.recon()


if __name__ == "__main__":
    unittest.main()
