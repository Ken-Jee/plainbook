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
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, fixture, hubdb
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.receipts import categorize as rcat, parse
from moneyhub_oss.receipts import store as rstore
from moneyhub_oss.taxonomy import Taxonomy
from tests.test_api import AS_OF

ROOT = Path(__file__).resolve().parent.parent

TAX = Taxonomy.default()


def upc12(rng: random.Random, lead: str = "0") -> str:
    body = lead + "".join(str(rng.randrange(10)) for _ in range(10))
    odd = sum(int(c) for c in body[0::2])
    even = sum(int(c) for c in body[1::2])
    return body + str((10 - (odd * 3 + even) % 10) % 10)


def upc(n: int) -> str:
    u = upc12(random.Random(n), "0")
    assert parse.upc_ok(u)
    return u


def add_receipt(conn, store: str | None, number: str | None, lines: list[dict], status: str = "decoded", taxes=None, fs=(), taxed=None,
                learned=None, read=None) -> int:
    stamp = hubdb.now()
    taxes = taxes or []
    sub = sum(x["cents"] - x.get("disc", 0) for x in lines)
    tax = sum(t[1] for t in taxes)
    chk = {"checks": {}, "taxes": taxes, "fs_lines": list(fs), **({"learned": learned} if learned else {}), **(read or {})}
    rid = conn.execute("INSERT INTO receipts(created_at, updated_at, status, source, store, store_number, purchased_at, subtotal_cents, "
                       "tax_cents, total_cents, item_count, checks) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (stamp, stamp, status, "camera", store, number, "2030-06-20T10:15", sub, tax, sub + tax, len(lines), json.dumps(chk))).lastrowid
    taxed_flags = set(taxed) if taxed is not None else {f for t in taxes for f in (t[2] or [])}
    for k, x in enumerate(lines, 1):
        conn.execute("INSERT INTO receipt_items(receipt_id, line, raw_text, description, upc, qty, unit_cents, line_cents, discount_cents, "
                     "flag, taxed) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (rid, k, x["desc"], parse.normalize_desc(x["desc"]), x.get("upc"), 1.0, x["cents"], x["cents"], x.get("disc", 0),
                      x.get("flag"), (1 if x.get("flag") in taxed_flags else 0) if x.get("flag") else None))
    return rid


def items(conn, rid: int) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT line, category, cat_source, confidence FROM receipt_items WHERE receipt_id=? ORDER BY line", (rid,))]


def rows(conn, sql: str) -> list[tuple]:
    return [tuple(r) for r in conn.execute(sql)]


def dump(conn) -> dict:
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in ("receipt_items", "item_rules", "check_marks")}


class Allocation(unittest.TestCase):
    def test_spread_is_exact_largest_remainder_and_deterministic(self):
        self.assertEqual(rcat.spread(10, [1, 1, 1]), [4, 3, 3])
        self.assertEqual(rcat.spread(100, [333, 333, 334]), [33, 33, 34])
        self.assertEqual(rcat.spread(5, [0, 0]), [3, 2])
        self.assertEqual(rcat.spread(7, [5, 0, 2]), [5, 0, 2])
        self.assertEqual(rcat.spread(-7, [1, 1]), [-4, -3])
        self.assertEqual(rcat.spread(0, [3, 4]), [0, 0])

    def test_500_random_receipts_add_up_to_the_cent(self):
        rng = random.Random(3003)
        for k in range(500):
            n = rng.randint(1, 40)
            lines = []
            for _ in range(n):
                c = rng.choice([rng.randint(1, 99), rng.randint(100, 2999), rng.randint(3000, 25000)]) * rng.choice([1, 1, 1, 2, 3])
                d = rng.randint(0, c) if rng.random() < 0.15 else 0
                lines.append((c, d))
            net = sum(c - d for c, d in lines)
            coupon = rng.randint(1, net) if net and rng.random() < 0.3 else 0
            taxes = []
            for _ in range(rng.choice([0, 1, 1, 2, 3])):
                idx = sorted(rng.sample(range(n), rng.randint(1, n)))
                base = sum(lines[i][0] - lines[i][1] for i in idx)
                amount = max(0, round(base * rng.choice([0.06, 0.07, 0.065, 0.01, 0.02])) + rng.choice([-1, 0, 0, 1]))
                taxes.append((amount, idx))
            total = net - coupon + sum(a for a, _ in taxes)
            out = rcat.allocate(lines, coupon, taxes)
            self.assertEqual(out, rcat.allocate(lines, coupon, taxes), k)
            per_line = [c - d + t for (c, _), (d, t) in zip(lines, out)]
            self.assertEqual(sum(per_line), total, k)
            self.assertTrue(all(v >= 0 for v in per_line), k)
            taxed = {i for _, idx in taxes for i in idx}
            self.assertTrue(all(t == 0 for i, (_, t) in enumerate(out) if i not in taxed), k)
            self.assertEqual(sum(t for _, t in out), sum(a for a, _ in taxes), k)
            share = [d - own for (_, own), (d, _) in zip(lines, out)]
            self.assertTrue(all(s >= 0 for s in share), k)
            self.assertEqual(sum(share), coupon, k)
            if not coupon:
                self.assertEqual([d for d, _ in out], [d for _, d in lines], k)
            for amount, idx in taxes:
                alone = rcat.allocate(lines, coupon, [(amount, idx)])
                self.assertEqual(sum(t for _, t in alone), amount, k)

    def test_stored_receipts_add_up_and_a_rerun_never_stacks_the_coupon(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = hubdb.open_hub(Path(tmp.name) / "hub.sqlite")
        self.addCleanup(conn.close)
        rng = random.Random(77)
        for k in range(60):
            lines = [{"desc": f"ITEM {i}", "cents": rng.randint(50, 4000), "flag": rng.choice("NXT")} for i in range(rng.randint(1, 15))]
            for x in lines:
                x["disc"] = rng.randint(0, x["cents"] // 2) if rng.random() < 0.2 else 0
            fsets = [["X"], ["T"], ["X", "T"]][k % 3]
            nets = sum(x["cents"] - x["disc"] for x in lines if x["flag"] in fsets)
            taxes = [["7.000", round(nets * 0.07), fsets]] if k % 4 else [["6.000", round(nets * 0.06), None]]
            rid = add_receipt(conn, "walmart", "9901", lines, taxes=taxes, taxed=fsets)
            coupon = rng.randint(0, 300) if k % 5 == 0 else 0
            coupon = min(coupon, sum(x["cents"] - x["disc"] for x in lines))
            conn.execute("UPDATE receipts SET subtotal_cents=subtotal_cents-?, total_cents=total_cents-? WHERE id=?", (coupon, coupon, rid))
            for _ in range(2):
                self.assertTrue(rcat.allocate_receipt(conn, rid), k)
                rows = conn.execute("SELECT line_cents, discount_cents, tax_cents, flag, taxed FROM receipt_items WHERE receipt_id=? ORDER BY line", (rid,)).fetchall()
                total = conn.execute("SELECT total_cents FROM receipts WHERE id=?", (rid,)).fetchone()[0]
                self.assertEqual(sum(r[0] - r[1] + r[2] for r in rows), total, k)
                self.assertTrue(all(r[2] == 0 for r in rows if r[3] not in fsets), k)
                self.assertEqual(sum(r[1] for r in rows), sum(x["disc"] for x in lines) + coupon, k)
            alloc = json.loads(conn.execute("SELECT checks FROM receipts WHERE id=?", (rid,)).fetchone()[0])["alloc"]
            self.assertEqual((alloc["item_disc"], alloc["coupon_cents"]), ([x["disc"] for x in lines], coupon))

    def test_a_receipt_that_cannot_add_up_is_left_alone(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = hubdb.open_hub(Path(tmp.name) / "hub.sqlite")
        self.addCleanup(conn.close)
        rid = add_receipt(conn, "walmart", "9901", [{"desc": "A", "cents": 500}], taxes=[["7.000", 35, ["X"]]])
        conn.execute("UPDATE receipts SET total_cents=total_cents+1 WHERE id=?", (rid,))
        self.assertFalse(rcat.allocate_receipt(conn, rid))
        nl = add_receipt(conn, "walmart", "9901", [{"desc": "A", "cents": 500}], status="needs_look")
        self.assertFalse(rcat.allocate_receipt(conn, nl))
        self.assertEqual(conn.execute("SELECT sum(tax_cents) FROM receipt_items").fetchone()[0], 0)


class AmbiguousTaxSet(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = hubdb.open_hub(Path(tmp.name) / "hub.sqlite")
        self.addCleanup(self.conn.close)
        lines = [{"desc": "FOOD A", "flag": "N", "cents": 1000}, {"desc": "SOAP", "flag": "X", "cents": 2000}, {"desc": "FOOD B", "flag": "N", "cents": 500}]
        self.rid = add_receipt(self.conn, "walmart", "9901", lines, taxes=[["7.000", 140, None]], taxed=set(),
                               learned={"TAX 1 7.000%": ["N", "X"]})

    def flags(self, **taxed):
        self.conn.execute("DELETE FROM store_flags")
        for f, v in taxed.items():
            self.conn.execute("INSERT INTO store_flags(store_key, flag, taxed, evidence_count, updated_at) VALUES('walmart:9901',?,?,2,?)", (f, v, hubdb.now()))

    def tax(self) -> tuple[list[int], str]:
        self.assertTrue(rcat.allocate_receipt(self.conn, self.rid))
        rows = [r[0] for r in self.conn.execute("SELECT tax_cents FROM receipt_items WHERE receipt_id=? ORDER BY line", (self.rid,))]
        chk = json.loads(self.conn.execute("SELECT checks FROM receipts WHERE id=?", (self.rid,)).fetchone()[0])
        return rows, chk["alloc"]["basis"]

    def test_the_store_flags_pick_the_one_agreeing_set(self):
        self.flags(X=1, N=0)
        rows, basis = self.tax()
        self.assertEqual(rows, [0, 140, 0])
        self.assertIn("learned tax letters agree", basis)

    def test_no_or_several_agreeing_sets_keep_the_fallback_and_say_so(self):
        for taxed in ({}, {"X": 1, "N": 1}, {"X": None, "N": 0}):
            self.flags(**taxed)
            rows, basis = self.tax()
            self.assertEqual(sum(rows), 140, taxed)
            self.assertTrue(all(r > 0 for r in rows), taxed)
            self.assertEqual(basis, "tax over every line (which lines are taxed is not known)", taxed)

    def test_agreeing_set(self):
        self.assertEqual(rcat.agreeing_set(["N", "X", "N+X"], {"X": 1, "N": 0}), ["X"])
        self.assertIsNone(rcat.agreeing_set(["X", "T"], {"X": 1, "T": 1}))
        self.assertIsNone(rcat.agreeing_set(["(none)", "Q"], {"X": 1}))


class StoreCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = hubdb.open_hub(Path(self.tmp.name) / "hub.sqlite")
        self.tax = hubdb.load_taxonomy(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def rule(self, scope, store, key, cat):
        self.conn.execute("INSERT INTO item_rules(scope, store, key, category, created_at) VALUES(?,?,?,?,?)", (scope, store, key, cat, hubdb.now()))

    def flag(self, store_key, flag, taxed):
        self.conn.execute("INSERT INTO store_flags(store_key, flag, taxed, evidence_count, updated_at) VALUES(?,?,?,2,?)", (store_key, flag, taxed, hubdb.now()))

    def run_pass(self, defaults=None):
        return rcat.recategorize(self.conn, self.tax, defaults if defaults is not None else {"walmart": ("shopping", 5)})


class Precedence(StoreCase):
    def test_each_level_beats_the_next(self):
        u = upc(1)
        rid = add_receipt(self.conn, "walmart", "9901", [{"desc": "GV WHL MILK", "upc": u, "flag": "X", "cents": 349}])
        self.flag("walmart:9901", "X", 1)
        self.rule("upc", "walmart", u, "fun.games")
        self.rule("store_name", "walmart", "GV WHL MILK", "personal")
        self.rule("name", "", "GV WHL MILK", "travel")
        steps = [("fun.games", "upc", "rule", "DELETE FROM item_rules WHERE scope='upc'"),
                 ("personal", "store_name", "rule", "DELETE FROM item_rules WHERE scope='store_name'"),
                 ("travel", "name", "rule", "DELETE FROM item_rules WHERE scope='name'"),
                 ("groceries", "seed", "plain", "UPDATE receipt_items SET description='ZQX THING', raw_text='ZQX THING'"),
                 ("shopping", "flag", "unconfirmed", "DELETE FROM store_flags"),
                 ("shopping", "store_default", "unconfirmed", None)]
        for cat, src, conf, then in steps:
            self.run_pass()
            self.assertEqual(items(self.conn, rid), [(1, cat, src, conf)], src)
            if then:
                self.conn.execute(then)
        self.run_pass(defaults={})
        self.assertEqual(items(self.conn, rid), [(1, None, None, "unconfirmed")])

    def test_your_rule_beats_a_seed_and_a_flag_lean_and_his_line_edit_beats_every_rule(self):
        u = upc(2)
        rid = add_receipt(self.conn, "walmart", "9901", [{"desc": "GV WHL MILK", "flag": "X", "cents": 349},
                                                        {"desc": "ZQX THING", "upc": u, "flag": "X", "cents": 999}])
        self.flag("walmart:9901", "X", 1)
        self.rule("name", "", "GV WHL MILK", "dining.coffee")
        self.rule("name", "", "ZQX THING", "fun")
        self.run_pass()
        self.assertEqual(items(self.conn, rid), [(1, "dining.coffee", "name", "rule"), (2, "fun", "name", "rule")])
        self.rule("upc", "walmart", u, "tech.gadgets")
        self.conn.execute("UPDATE receipt_items SET category='travel', cat_source='line', confidence='rule' WHERE line=2")
        self.run_pass()
        self.assertEqual(items(self.conn, rid)[1], (2, "travel", "line", "rule"))

    def test_a_taxed_letter_leans_household_where_the_store_default_is_food(self):
        rid = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX THING", "flag": "X", "cents": 999}])
        self.flag("walmart:9901", "X", 1)
        self.run_pass({"walmart": ("groceries", 9)})
        self.assertEqual(items(self.conn, rid), [(1, "household", "flag", "unconfirmed")])

    def test_two_seeds_that_disagree_give_no_hint(self):
        rid = add_receipt(self.conn, "walmart", None, [{"desc": "MILK TOWEL", "cents": 100}])
        self.run_pass({})
        self.assertEqual(items(self.conn, rid), [(1, None, None, "unconfirmed")])

    def test_seeds_resolve_through_the_tree(self):
        self.conn.execute("UPDATE taxonomy SET archived=1, merged_into='personal' WHERE id='household'")
        tax = hubdb.load_taxonomy(self.conn)
        rid = add_receipt(self.conn, "walmart", None, [{"desc": "TIDE PODS 42", "cents": 1297}])
        rcat.recategorize(self.conn, tax, {})
        self.assertEqual(items(self.conn, rid), [(1, "personal", "seed", "plain")])
        self.assertEqual(rcat.resolve(Taxonomy([n for n in TAX.as_list() if n["id"] not in ("groceries",)]), "groceries", "essential"),
                         "essentials")

    def test_only_proven_counting_receipts_are_filed(self):
        nl = add_receipt(self.conn, "walmart", None, [{"desc": "GV WHL MILK", "cents": 349}], status="needs_look")
        dup = add_receipt(self.conn, "walmart", None, [{"desc": "GV WHL MILK", "cents": 349}], status="duplicate")
        self.run_pass()
        self.assertEqual(items(self.conn, nl), [(1, None, None, None)])
        self.assertEqual(items(self.conn, dup), [(1, None, None, None)])

    def test_store_default_matches_the_merchant_key(self):
        d = {"freshmart": ("groceries", 30), "freshmart deli": ("dining", 2), "walmart supercenter": ("shopping", 4)}
        self.assertEqual(rcat.store_default("FRESHMART", d), "groceries")
        self.assertEqual(rcat.store_default("walmart", d), "shopping")
        self.assertIsNone(rcat.store_default("generic", d))
        self.assertIsNone(rcat.store_default("ab", d))


class FlagLearning(StoreCase):
    def test_the_same_letter_reads_differently_at_two_stores(self):
        a = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX THING", "flag": "X", "cents": 999}])
        b = add_receipt(self.conn, "walmart", "9902", [{"desc": "ZQX THING", "flag": "X", "cents": 999}])
        self.flag("walmart:9901", "X", 1)
        self.flag("walmart:9902", "X", 0)
        self.run_pass({"walmart": ("groceries", 9)})
        self.assertEqual(items(self.conn, a), [(1, "household", "flag", "unconfirmed")])
        self.assertEqual(items(self.conn, b), [(1, "groceries", "store_default", "unconfirmed")])
        self.conn.execute("UPDATE store_flags SET taxed=NULL WHERE store_key='walmart:9901'")
        self.run_pass({"walmart": ("groceries", 9)})
        self.assertEqual(items(self.conn, a), [(1, "groceries", "store_default", "unconfirmed")])

    def test_the_food_stamp_mark_counts_only_once_your_fixes_confirm_it_per_store(self):
        fs_a = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX SNACK", "cents": 300}, {"desc": "ZQX SAUCE", "cents": 250},
                                                          {"desc": "ZQX MYSTERY", "cents": 410}], fs=(1, 2, 3))
        fs_b = add_receipt(self.conn, "walmart", "9902", [{"desc": "ZQX MYSTERY", "cents": 410}], fs=(1,))
        self.run_pass()
        self.assertEqual(items(self.conn, fs_a)[2], (3, "shopping", "store_default", "unconfirmed"))
        self.conn.execute("UPDATE receipt_items SET category='groceries', cat_source='line', confidence='rule' WHERE receipt_id=? AND line=1", (fs_a,))
        self.run_pass()
        self.assertEqual(items(self.conn, fs_a)[2][2], "store_default")
        self.conn.execute("UPDATE receipt_items SET category='groceries', cat_source='line', confidence='rule' WHERE receipt_id=? AND line=2", (fs_a,))
        self.run_pass()
        self.assertEqual(items(self.conn, fs_a)[2], (3, "groceries", "flag", "unconfirmed"))
        self.assertEqual(items(self.conn, fs_b), [(1, "shopping", "store_default", "unconfirmed")])
        self.conn.execute("UPDATE receipt_items SET category='household', cat_source='line', confidence='rule' WHERE receipt_id=? AND line=1", (fs_a,))
        self.run_pass()
        self.assertEqual(items(self.conn, fs_a)[2][2], "store_default")


class BankDefaultsAndCli(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.money_db = root / "money.sqlite"
        fixture.build(self.money_db, AS_OF)
        self.money_bytes = self.money_db.read_bytes()
        self.data = root / "hub"
        self.cfg = Config(bank_db=self.money_db, data_dir=self.data, pin=None, no_auth=True,
                          bind="127.0.0.1", port=0, receipts=True, receipts_min_free_mb=1)
        hubdb.open_hub(self.cfg.hub_db).close()
        self.conn = rstore.open_store(self.cfg.hub_db)

    def tearDown(self):
        self.conn.close()
        self.assertEqual(self.money_db.read_bytes(), self.money_bytes, "the categorizer must never touch the bank store")
        self.tmp.cleanup()

    def test_the_store_default_comes_from_the_bank_rows_read_only(self):
        tax = hubdb.load_taxonomy(self.conn)
        d = rcat.bank_defaults(self.money_db, self.conn, tax)
        self.assertEqual(rcat.store_default("FRESHMART", d), "groceries")
        self.assertEqual(rcat.bank_defaults(Path(self.tmp.name) / "nope.sqlite", self.conn, tax), {})
        self.assertEqual(rcat.bank_defaults(None, self.conn, tax), {})

    def test_the_cli_refiles_every_receipt_and_prints_counts_only(self):
        self.conn.close()
        hub = Hub(self.cfg)
        try:
            ids = fixture.seed_receipts(hub, self.money_db, AS_OF, photo=b"\xff\xd8\xff\xe0synthetic")
        finally:
            hub.close()
        self.conn = rstore.open_store(self.cfg.hub_db)
        self.money_bytes = self.money_db.read_bytes()
        rid = ids["matched"]
        self.conn.execute("UPDATE receipt_items SET category=NULL, cat_source=NULL, confidence=NULL, tax_cents=0 WHERE receipt_id=?", (rid,))
        out = io.StringIO()
        env = {"MONEYHUB_DATA_DIR": str(self.data), "MONEYHUB_BANK_DB": str(self.money_db)}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["receipts-categorize"]), 0)
        counts = json.loads(out.getvalue().split(" ", 1)[1])
        self.assertGreaterEqual(counts["proven"], 1)
        self.assertTrue(set(counts) <= {"proven", "allocated", "lines_changed", "receipts_changed", "receipts_unconfirmed"})
        self.assertNotIn("WALMART", out.getvalue().upper().replace("RECEIPTS-CATEGORIZE", ""))
        rows = self.conn.execute("SELECT line_cents, discount_cents, tax_cents, confidence FROM receipt_items WHERE receipt_id=?", (rid,)).fetchall()
        total = self.conn.execute("SELECT total_cents FROM receipts WHERE id=?", (rid,)).fetchone()[0]
        self.assertEqual(sum(a - b + c for a, b, c, _ in rows), total)
        self.assertTrue(all(r[3] is not None for r in rows))



class ReadByOneEngine(StoreCase):
    ONE = {"single_engine": True, "upc_read_once": []}

    def test_an_unconfirmed_upc_matches_no_upc_rule(self):
        u = upc(7)
        self.rule("upc", "walmart", u, "tech.gadgets")
        both = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX GADGET", "upc": u, "cents": 1999}],
                           read={"single_engine": False, "upc_read_once": []})
        one = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX GADGET", "upc": u, "cents": 1999}], read=self.ONE)
        once = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX OTHER", "upc": upc(8), "cents": 5},
                                                          {"desc": "ZQX GADGET", "upc": u, "cents": 1999}],
                           read={"single_engine": False, "upc_read_once": [2]})
        self.run_pass()
        self.assertEqual(items(self.conn, both), [(1, "tech.gadgets", "upc", "rule")])
        self.assertEqual(items(self.conn, one), [(1, "shopping", "store_default", "unconfirmed")])
        self.assertEqual(items(self.conn, once)[1], (2, "shopping", "store_default", "unconfirmed"))
        self.rule("name", "", "ZQX GADGET", "fun")
        self.run_pass()
        self.assertEqual(items(self.conn, one), [(1, "fun", "name", "rule")])
        self.assertEqual(items(self.conn, both), [(1, "tech.gadgets", "upc", "rule")])

    def test_a_seed_on_a_single_engine_receipt_stays_unconfirmed(self):
        both = add_receipt(self.conn, "walmart", "9901", [{"desc": "GV MILK 1GAL", "cents": 389}])
        one = add_receipt(self.conn, "walmart", "9901", [{"desc": "GV MILK 1GAL", "cents": 389}], read=self.ONE)
        self.run_pass()
        self.assertEqual(items(self.conn, both), [(1, "groceries", "seed", "plain")])
        self.assertEqual(items(self.conn, one), [(1, "groceries", "seed", "unconfirmed")])

    def test_a_single_engine_food_stamp_mark_is_no_confirmation_vote(self):
        lines = [{"desc": "ZQX SNACK", "cents": 300}, {"desc": "ZQX SAUCE", "cents": 250}, {"desc": "ZQX MYSTERY", "cents": 410}]
        one = add_receipt(self.conn, "walmart", "9901", lines, fs=(1, 2, 3), read=self.ONE)
        for k in (1, 2):
            self.conn.execute("UPDATE receipt_items SET category='groceries', cat_source='line', confidence='rule' WHERE receipt_id=? AND line=?", (one, k))
        self.run_pass()
        self.assertEqual(items(self.conn, one)[2], (3, "shopping", "store_default", "unconfirmed"))
        both = add_receipt(self.conn, "walmart", "9901", lines, fs=(1, 2, 3))
        for k in (1, 2):
            self.conn.execute("UPDATE receipt_items SET category='groceries', cat_source='line', confidence='rule' WHERE receipt_id=? AND line=?", (both, k))
        self.run_pass()
        self.assertEqual(items(self.conn, both)[2], (3, "groceries", "flag", "unconfirmed"))

    def test_upc_confirmed(self):
        self.assertTrue(rcat.upc_confirmed({}, 1))
        self.assertTrue(rcat.upc_confirmed({"single_engine": False, "upc_read_once": [2]}, 1))
        self.assertFalse(rcat.upc_confirmed({"single_engine": False, "upc_read_once": [2]}, 2))
        self.assertFalse(rcat.upc_confirmed({"single_engine": True}, 1))
        self.assertTrue(rcat.upc_confirmed(None, 1))


class HubCase(unittest.TestCase):
    receipts = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        fixture.build(root / "money.sqlite", AS_OF)
        self.money_db = root / "money.sqlite"
        self.money_bytes = self.money_db.read_bytes()
        cfg = Config(bank_db=self.money_db, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=self.receipts)
        self.h = Hub(cfg)
        self.conn = self.h.hub

    def tearDown(self):
        self.h.close()
        self.assertEqual(self.money_db.read_bytes(), self.money_bytes, "money store changed")
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def receipt(self, *a, **kw) -> int:
        rid = add_receipt(self.conn, *a, **kw)
        rcat.recategorize(self.conn, hubdb.load_taxonomy(self.conn), rcat.defaults_from_txns(self.h.data()["txns"]), [rid])
        self.h._bump()
        return rid

    def teach(self, ident: str, scope: str, category: str, **extra) -> tuple[int, dict]:
        return self.h.handle("POST", "/api/feedback", {}, {"target": "item", "id": ident, "action": "category", "scope": scope,
                                                           "category": category, **extra})


class Teach(HubCase):
    def test_this_line_only(self):
        rid = self.receipt("freshmart", "0412", [{"desc": "ZQX THING", "cents": 999}, {"desc": "ZQX THING", "cents": 999}])
        self.assertEqual(items(self.conn, rid)[0], (1, "groceries", "store_default", "unconfirmed"))
        before = dump(self.conn)
        st, res = self.teach(f"{rid}:1", "this", "fun")
        self.assertEqual(st, 201, res)
        self.assertEqual(items(self.conn, rid), [(1, "fun", "line", "rule"), (2, "groceries", "store_default", "unconfirmed")])
        self.assertIn("applied to 1 line on 1 receipt", res["summary"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM item_rules").fetchone()[0], 0)
        st, undo = self.h.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})
        self.assertEqual(st, 200, undo)
        self.assertEqual(dump(self.conn), before)

    def test_everywhere_learns_the_name_on_every_store_and_undo_is_byte_for_byte(self):
        a = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}, {"desc": "ZQX  thing", "cents": 999}, {"desc": "OTHER", "cents": 5}])
        b = self.receipt("walmart", "9902", [{"desc": "ZQX-THING", "cents": 999}])
        c = self.receipt("freshmart", "0412", [{"desc": "ZQX THING", "cents": 999}])
        before = dump(self.conn)
        st, res = self.teach(f"{a}:1", "everywhere", "tech.gadgets")
        self.assertEqual(st, 201, res)
        self.assertEqual(res["applied"]["lines"], 4)
        self.assertEqual(res["applied"]["receipts"], 3)
        self.assertIn("applied to 4 lines on 3 receipts", res["summary"])
        for rid in (a, b, c):
            self.assertIn((1, "tech.gadgets", "name", "rule"), items(self.conn, rid))
        self.assertEqual(rows(self.conn, "SELECT scope, store, key, category FROM item_rules"), [("name", "", "ZQX THING", "tech.gadgets")])
        st, undo = self.h.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})
        self.assertEqual(st, 200, undo)
        self.assertEqual(dump(self.conn), before)

    def test_store_scope_writes_a_upc_rule_when_the_line_has_one_else_store_and_name(self):
        u = upc(5)
        a = self.receipt("walmart", "9901", [{"desc": "ZQX GADGET", "upc": u, "cents": 1999}, {"desc": "ZQX PLAIN", "cents": 500}])
        b = self.receipt("walmart", "9902", [{"desc": "OTHER NAME", "upc": u, "cents": 1999}, {"desc": "ZQX PLAIN", "cents": 500}])
        c = self.receipt("freshmart", None, [{"desc": "ZQX PLAIN", "cents": 500}])
        st, res = self.teach(f"{a}:1", "store", "tech.gadgets")
        self.assertEqual(st, 201, res)
        self.assertEqual(rows(self.conn, "SELECT scope, store, key FROM item_rules"), [("upc", "walmart", u)])
        self.assertEqual(items(self.conn, b)[0], (1, "tech.gadgets", "upc", "rule"))
        st, res2 = self.teach(f"{a}:2", "store", "household")
        self.assertEqual(st, 201, res2)
        self.assertIn(("store_name", "walmart", "ZQX PLAIN"), rows(self.conn, "SELECT scope, store, key FROM item_rules"))
        self.assertEqual(items(self.conn, b)[1], (2, "household", "store_name", "rule"))
        self.assertNotEqual(items(self.conn, c)[0][2], "store_name")
        self.assertIn("at Walmart", res2["summary"])

    def test_store_scope_on_an_unconfirmed_upc_learns_the_store_and_name_instead(self):
        u = upc(9)
        one = self.receipt("walmart", "9901", [{"desc": "ZQX GADGET", "upc": u, "cents": 1999}], read={"single_engine": True, "upc_read_once": []})
        once = self.receipt("walmart", "9902", [{"desc": "ZQX OTHER", "upc": upc(10), "cents": 5}, {"desc": "ZQX WIDGET", "upc": u, "cents": 1999}],
                            read={"single_engine": False, "upc_read_once": [2]})
        st, res = self.teach(f"{one}:1", "store", "tech.gadgets")
        self.assertEqual(st, 201, res)
        st, res = self.teach(f"{once}:2", "store", "fun")
        self.assertEqual(st, 201, res)
        self.assertEqual(rows(self.conn, "SELECT scope, store, key FROM item_rules ORDER BY id"),
                         [("store_name", "walmart", "ZQX GADGET"), ("store_name", "walmart", "ZQX WIDGET")])
        self.assertEqual(items(self.conn, once)[1], (2, "fun", "store_name", "rule"))

    def test_a_rule_taught_on_an_edited_line_takes_over_and_reteaching_updates_the_rule(self):
        rid = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        self.assertEqual(self.teach(f"{rid}:1", "this", "fun")[0], 201)
        st, res = self.teach(f"{rid}:1", "everywhere", "travel")
        self.assertEqual(st, 201, res)
        self.assertEqual(items(self.conn, rid), [(1, "travel", "name", "rule")])
        before = dump(self.conn)
        st, res2 = self.teach(f"{rid}:1", "everywhere", "personal")
        self.assertEqual(st, 201, res2)
        self.assertEqual(rows(self.conn, "SELECT count(*), max(category) FROM item_rules")[0], (1, "personal"))
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})[0], 409)
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{res2['id']}/undo", {}, {})[0], 200)
        self.assertEqual(dump(self.conn), before)

    def test_undoing_a_rule_refiles_a_receipt_decoded_after_it(self):
        a = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        st, res = self.teach(f"{a}:1", "everywhere", "travel")
        self.assertEqual(st, 201, res)
        later = self.receipt("freshmart", None, [{"desc": "ZQX THING", "cents": 999}])
        self.assertEqual(items(self.conn, later), [(1, "travel", "name", "rule")])
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})[0], 200)
        self.assertEqual(items(self.conn, later), [(1, "groceries", "store_default", "unconfirmed")])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM item_rules").fetchone()[0], 0)

    def test_an_out_of_order_rule_undo_waits_for_the_later_change_on_its_receipt(self):
        a = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        st, ta = self.teach(f"{a}:1", "everywhere", "travel")
        self.assertEqual(st, 201, ta)
        later = self.receipt("freshmart", None, [{"desc": "ZQX THING", "cents": 999}, {"desc": "ZQX OTHER", "cents": 500}])
        self.assertEqual(items(self.conn, later)[0], (1, "travel", "name", "rule"))
        st, tb = self.teach(f"{later}:2", "this", "fun")
        self.assertEqual(st, 201, tb)
        held = dump(self.conn)
        st, res = self.h.handle("POST", f"/api/feedback/{ta['id']}/undo", {}, {})
        self.assertEqual(st, 409, res)
        self.assertEqual(res["error"], "a later change on 1 receipt this rule filed is still in place; undo that change first")
        self.assertEqual(dump(self.conn), held)
        self.assertIsNone(self.conn.execute("SELECT undone_at FROM feedback WHERE id=?", (ta["id"],)).fetchone()[0])
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{tb['id']}/undo", {}, {})[0], 200)
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{ta['id']}/undo", {}, {})[0], 200)
        self.assertEqual(items(self.conn, later), [(1, "groceries", "store_default", "unconfirmed"), (2, "groceries", "store_default", "unconfirmed")])

    def rule_then_answer_on_its_line(self, scope: str, store_no: str | None) -> tuple[int, dict, dict]:
        a = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        st, ta = self.teach(f"{a}:1", "everywhere", "fun")
        self.assertEqual(st, 201, ta)
        later = self.receipt("freshmart", store_no, [{"desc": "ZQX THING", "cents": 999}])
        self.assertEqual(items(self.conn, later), [(1, "fun", "name", "rule")])
        st, tb = self.teach(f"{later}:1", scope, "travel")
        self.assertEqual(st, 201, tb)
        return later, ta, tb

    def undone_cleanly(self, later: int, store_no: str | None) -> None:
        self.assertEqual(rows(self.conn, "SELECT count(*) FROM item_rules"), [(0,)])
        control = self.receipt("freshmart", store_no, [{"desc": "ZQX THING", "cents": 999}])
        self.assertEqual(items(self.conn, later), items(self.conn, control))
        self.assertNotEqual(items(self.conn, later)[0][2], "name")
        self.assertEqual(rcat.plan(self.conn, hubdb.load_taxonomy(self.conn), rcat.defaults_from_txns(self.h.data()["txns"])), {})

    def n7_out_of_order(self, scope: str, store_no: str | None) -> None:
        later, ta, tb = self.rule_then_answer_on_its_line(scope, store_no)
        held = dump(self.conn)
        st, res = self.h.handle("POST", f"/api/feedback/{ta['id']}/undo", {}, {})
        self.assertEqual(st, 409, res)
        self.assertEqual(res["error"], "a later change on 1 receipt this rule filed is still in place; undo that change first")
        self.assertEqual(dump(self.conn), held)
        self.assertIsNone(self.conn.execute("SELECT undone_at FROM feedback WHERE id=?", (ta["id"],)).fetchone()[0])
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{tb['id']}/undo", {}, {})[0], 200)
        self.assertEqual(items(self.conn, later), [(1, "fun", "name", "rule")])
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{ta['id']}/undo", {}, {})[0], 200)
        self.undone_cleanly(later, store_no)

    def test_a_rule_undo_waits_for_a_later_this_answer_on_the_line_it_filed(self):
        self.n7_out_of_order("this", None)

    def test_a_rule_undo_waits_for_a_later_store_rule_on_the_line_it_filed(self):
        self.n7_out_of_order("store", "0412")

    def test_reverse_order_stays_exact(self):
        for scope, store_no in (("this", None), ("store", "0412")):
            with self.subTest(scope=scope):
                later, ta, tb = self.rule_then_answer_on_its_line(scope, store_no)
                for f in (tb, ta):
                    st, res = self.h.handle("POST", f"/api/feedback/{f['id']}/undo", {}, {})
                    self.assertEqual(st, 200, res)
                self.undone_cleanly(later, store_no)

    def test_undoing_a_rule_refiles_only_the_lines_it_filed(self):
        a = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        stale = self.receipt("freshmart", None, [{"desc": "ZQX OTHER", "cents": 700}])
        st, res = self.teach(f"{a}:1", "everywhere", "travel")
        self.assertEqual(st, 201, res)
        later = self.receipt("freshmart", None, [{"desc": "ZQX THING", "cents": 999}, {"desc": "ZQX MORE", "cents": 300}])
        self.conn.execute("UPDATE receipt_items SET category='fun' WHERE receipt_id IN (?, ?) AND cat_source='store_default'", (stale, later))
        self.h._bump()
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})[0], 200)
        self.assertEqual(items(self.conn, stale), [(1, "fun", "store_default", "unconfirmed")])
        self.assertEqual(items(self.conn, later), [(1, "groceries", "store_default", "unconfirmed"),
                                                   (2, "fun", "store_default", "unconfirmed")])

    def test_store_scope_on_a_receipt_without_a_store_applies_under_the_same_key(self):
        a = self.receipt(None, None, [{"desc": "ZQX THING", "cents": 999}])
        b = self.receipt(None, None, [{"desc": "ZQX THING", "cents": 999}])
        c = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        st, res = self.teach(f"{a}:1", "store", "fun")
        self.assertEqual(st, 201, res)
        self.assertEqual(rows(self.conn, "SELECT scope, store, key FROM item_rules"), [("store_name", "generic", "ZQX THING")])
        self.assertEqual(items(self.conn, b), [(1, "fun", "store_name", "rule")])
        self.assertNotEqual(items(self.conn, c)[0][2], "store_name")
        self.assertIn("applied to 2 lines on 2 receipts", res["summary"])
        self.assertIn("at the store", res["summary"])

    def test_teaching_confirms_the_food_stamp_mark_at_that_store(self):
        rid = self.receipt("walmart", "9901", [{"desc": "ZQX SNACK", "cents": 300}, {"desc": "ZQX SAUCE", "cents": 250},
                                               {"desc": "ZQX MYSTERY", "cents": 410}], fs=(1, 2, 3))
        self.teach(f"{rid}:1", "this", "groceries")
        st, res = self.teach(f"{rid}:2", "this", "groceries")
        self.assertEqual(st, 201, res)
        self.assertEqual(items(self.conn, rid)[2], (3, "groceries", "flag", "unconfirmed"))
        self.assertEqual(res["applied"]["lines"], 2)

    def test_a_teach_writes_and_counts_only_the_lines_it_changed(self):
        a = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        old = self.receipt("freshmart", None, [{"desc": "ZQX OTHER", "cents": 700}])
        self.conn.execute("UPDATE receipt_items SET category='travel' WHERE receipt_id=?", (old,))
        self.h._bump()
        before = items(self.conn, old)
        st, res = self.teach(f"{a}:1", "everywhere", "fun")
        self.assertEqual(st, 201, res)
        self.assertEqual((res["applied"]["lines"], res["applied"]["receipts"]), (1, 1))
        self.assertEqual(items(self.conn, old), before)

    def test_refusals(self):
        rid = self.receipt("walmart", "9901", [{"desc": "ZQX THING", "cents": 999}, {"desc": "...", "cents": 5}])
        nl = add_receipt(self.conn, "walmart", None, [{"desc": "ZQX THING", "cents": 999}], status="needs_look")
        cases = [({"id": f"{rid}:9", "scope": "this", "category": "fun"}, 404), ({"id": "x", "scope": "this", "category": "fun"}, 404),
                 ({"id": f"{rid}:1", "scope": "merchant", "category": "fun"}, 400), ({"id": f"{rid}:1", "category": "fun"}, 400),
                 ({"id": f"{rid}:1", "scope": "this", "category": "no.such"}, 400), ({"id": f"{nl}:1", "scope": "this", "category": "fun"}, 409),
                 ({"id": f"{rid}:2", "scope": "everywhere", "category": "fun"}, 400),
                 ({"id": f"{rid}:1", "scope": "this", "category": "fun", "check_key": "receipt:999"}, 400),
                 ({"id": f"{rid}:1", "scope": "this", "category": "fun", "check_key": "merchant:freshmart"}, 400)]
        for body, want in cases:
            st, res = self.h.handle("POST", "/api/feedback", {}, {"target": "item", "action": "category", **body})
            self.assertEqual(st, want, (body, res))
        st, _ = self.h.handle("POST", "/api/feedback", {}, {"target": "item", "id": f"{rid}:1", "action": "confirm", "scope": "this"})
        self.assertEqual(st, 400)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM feedback").fetchone()[0], 0)
        st, res = self.teach(f"{rid}:1", "this", "fun")
        st, res = self.teach(f"{rid}:1", "this", "fun")
        self.assertEqual((st, res["summary"]), (201, "Already filed as Fun"))


class Merge(HubCase):
    def test_a_merge_repoints_rules_and_lines_and_check_7_stays_green(self):
        st, node = self.h.handle("POST", "/api/taxonomy", {}, {"label": "Snacks", "parent_id": "groceries"})
        self.assertEqual(st, 201, node)
        rid = self.receipt("walmart", "9901", [{"desc": "ZQX CHIPS", "cents": 299}, {"desc": "ZQX CHIPS", "cents": 299}])
        st, res = self.teach(f"{rid}:1", "everywhere", node["id"])
        self.assertEqual(st, 201, res)
        self.assertTrue(self.h.data()["reconcile"]["ok"])
        st, _ = self.h.handle("PATCH", f"/api/taxonomy/{node['id']}", {}, {"merge_into": "groceries"})
        self.assertEqual(st, 200)
        self.assertEqual(rows(self.conn, "SELECT category FROM item_rules"), [("groceries",)])
        self.assertEqual(items(self.conn, rid), [(1, "groceries", "name", "rule"), (2, "groceries", "name", "rule")])
        self.assertEqual(rcat.plan(self.conn, hubdb.load_taxonomy(self.conn), {}), {})
        recon = self.h.data()["reconcile"]
        self.assertTrue(recon["ok"], [c for c in recon["checks"] if not c["ok"]])
        self.assertTrue(next(c for c in recon["checks"] if c["id"] == "taxonomy")["ok"])
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})[0], 409)


class CheckThese(HubCase):
    def cards(self) -> list[dict]:
        return [i for i in self.h.handle("GET", "/api/checks", {}, None)[1]["items"] if i["kind"] == "receipt"]

    def test_one_card_per_receipt_with_its_open_lines_and_best_guess(self):
        a = self.receipt("freshmart", "0412", [{"desc": "GV WHL MILK", "cents": 349}, {"desc": "ZQX ONE", "cents": 1000},
                                               {"desc": "ZQX TWO", "cents": 250}])
        b = self.receipt("walmart", "9901", [{"desc": "ZQX THREE", "cents": 500}])
        self.receipt("walmart", "9901", [{"desc": "GV WHL MILK", "cents": 349}])
        add_receipt(self.conn, "walmart", None, [{"desc": "ZQX FOUR", "cents": 999}], status="duplicate")
        self.h._bump()
        cards = {c["receipt_id"]: c for c in self.cards()}
        self.assertEqual(set(cards), {a, b})
        ca = cards[a]
        self.assertEqual([x["id"] for x in ca["lines"]], [f"{a}:2", f"{a}:3"])
        self.assertEqual(ca["key"], f"receipt:{a}")
        self.assertEqual(ca["guess"]["category"], "groceries")
        self.assertEqual(ca["guess"]["source"], "store_default")
        self.assertEqual(ca["impact_cents"], 1250)
        self.assertEqual(ca["merchant"], "Freshmart")
        self.assertTrue(all(k in ca for k in ("question", "options", "impact_basis", "count")))
        self.assertIsNone(cards[b]["guess"])
        home = self.h.handle("GET", "/api/home", {}, None)[1]
        self.assertGreaterEqual(home["checks_count"], 2)
        for line in ca["lines"]:
            st, res = self.teach(line["id"], "this", "groceries", check_key=f"receipt:{a}")
            self.assertEqual(st, 201, res)
        self.assertEqual({c["receipt_id"] for c in self.cards()}, {b})
        st, res = self.h.handle("POST", f"/api/checks/receipt:{b}", {}, {"action": "later"})
        self.assertEqual(st, 200, res)
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.h.handle("POST", f"/api/checks/receipt:{b}", {}, {"action": "category"})[0], 400)


class FlagOff(HubCase):
    receipts = False

    def test_no_cards_and_no_teaching_while_receipts_are_off(self):
        rid = add_receipt(self.conn, "walmart", "9901", [{"desc": "ZQX THING", "cents": 999}])
        rcat.recategorize(self.conn, hubdb.load_taxonomy(self.conn), {}, [rid])
        self.h._bump()
        self.assertFalse([i for i in self.h.handle("GET", "/api/checks", {}, None)[1]["items"] if i["kind"] == "receipt"])
        self.assertEqual(self.teach(f"{rid}:1", "this", "fun")[0], 404)
        self.assertEqual(self.h.handle("POST", f"/api/checks/receipt:{rid}", {}, {"action": "later"})[0], 404)


if __name__ == "__main__":
    unittest.main()


class N7NoOverBlock(HubCase):
    T = "ZQX THING"

    def undo(self, fid):
        return self.h.handle("POST", f"/api/feedback/{fid}/undo", {}, {})

    def rule_a(self):
        a = self.receipt("walmart", "9901", [{"desc": self.T, "cents": 999}])
        st, ta = self.teach(f"{a}:1", "everywhere", "fun")
        self.assertEqual(st, 201, ta)
        return a, ta

    def ok_end(self):
        self.assertEqual(rows(self.conn, "SELECT count(*) FROM item_rules"), [(0,)])
        self.assertEqual(rcat.plan(self.conn, hubdb.load_taxonomy(self.conn), rcat.defaults_from_txns(self.h.data()["txns"])), {})
        for r in self.conn.execute("SELECT receipt_id, line, cat_source FROM receipt_items"):
            self.assertNotIn(r["cat_source"], ("name", "store_name"), tuple(r))

    def test_later_edit_beside_your_own_same_name_line_does_not_hold_the_rule(self):
        r = self.receipt("freshmart", None, [{"desc": self.T, "cents": 999}, {"desc": "ZQX ELSE", "cents": 100}])
        st, t0 = self.teach(f"{r}:1", "this", "personal")
        a, ta = self.rule_a()
        st, tb = self.teach(f"{r}:2", "this", "travel")
        self.assertEqual(st, 201)
        st, u = self.undo(ta["id"])
        self.assertEqual(st, 200, u)
        for f in (tb, t0):
            self.assertEqual(self.undo(f["id"])[0], 200)
        self.ok_end()

    def test_a_line_another_rule_filed_does_not_hold_the_rule(self):
        a, ta = self.rule_a()
        z = self.receipt("walmart", "9903", [{"desc": "ZQX ZED", "cents": 50}])
        st, tz = self.teach(f"{z}:1", "everywhere", "personal")
        r = self.receipt("freshmart", None, [{"desc": "ZQX ZED", "cents": 50}, {"desc": "ZQX ELSE", "cents": 100}])
        self.assertEqual(items(self.conn, r)[0][2], "name")
        st, tb = self.teach(f"{r}:2", "this", "travel")
        self.assertEqual(st, 201)
        st, u = self.undo(ta["id"])
        self.assertEqual(st, 200, u)
        for f in (tb, tz):
            self.assertEqual(self.undo(f["id"])[0], 200)
        self.ok_end()
