from __future__ import annotations

import csv
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, fixture, hubdb
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.intake import pipeline
from moneyhub_oss.intake.orders import load
from moneyhub_oss.intake.orders.amazon import LAYOUT, AmazonParser
from moneyhub_oss.receipts import match
from moneyhub_oss.sources import file_source
from tests.test_api import AS_OF

ITEMS = [("Bananas", "2", "1.00", "2.00"), ("HDMI Cable", "1", "15.00", "15.00")]


def csv_bytes(rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(LAYOUT)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def blank(path: Path, tid: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("UPDATE transactions SET currency=NULL WHERE transaction_id=?", (tid,))
    conn.commit()
    conn.close()


def order_rows(*, order_id: str = "SYN-2001", day: str = "2030-06-10", merchant: str = "Example Shop",
               total: str = "18.00", tax: str = "1.00", shipping: str = "0.00", items=ITEMS,
               currency: str = "USD") -> list[list[str]]:
    return [[order_id, day, merchant, title, qty, unit, line, total, tax, shipping, currency]
            for title, qty, unit, line in items]


class LoadCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp.name, "MONEYHUB_TODAY": AS_OF.isoformat()})
        self.env.start()
        for name in (file_source.FILE_NAME, file_source.FORMAT_NAME, file_source.MAP_NAME,
                     file_source.ACCOUNT_NAME, file_source.INSTITUTION_NAME, "MONEYHUB_PLUGINS",
                     "MONEYHUB_RECEIPTS", "MONEYHUB_DATA_DIR", "MONEYHUB_BANK_DB"):
            os.environ.pop(name, None)
        self.money_db = self.root / "money.sqlite"
        fixture.build(self.money_db, AS_OF)
        self.cfg = Config(bank_db=self.money_db, data_dir=self.root / "hub", pin=None, no_auth=True,
                          port=0, receipts=True)
        self.h = Hub(self.cfg)
        self.conn = self.h.hub

    def tearDown(self):
        self.h.close()
        self.env.stop()
        self.tmp.cleanup()

    def result(self, rows=None):
        path = self.root / "orders.csv"
        path.write_bytes(csv_bytes(rows or order_rows()))
        return AmazonParser().parse(path)

    def receipts(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM receipts ORDER BY id")]

    def items(self, rid: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM receipt_items WHERE receipt_id=? ORDER BY line", (rid,))]

    def charge(self, tid: str, cents: int, day: str = "2030-06-10", merchant: str = "Example Shop") -> str:
        fixture.add_charge(self.money_db, tid, date.fromisoformat(day), cents / 100, merchant.upper(), merchant,
                           "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES")
        return tid

    def links(self, rid: int) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT transaction_id, state, category FROM receipt_links WHERE receipt_id=? ORDER BY transaction_id", (rid,))]

    def status(self, rid: int) -> str:
        return self.conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0]

    def splits(self, tid: str) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT part, category, amount_cents, source, receipt_id FROM txn_splits WHERE transaction_id=? ORDER BY part",
            (tid,))]


class Loaded(LoadCase):
    def test_an_order_is_one_receipt_with_a_line_per_item_and_its_source_tag(self):
        added = load.load_orders(self.h, self.result(), "a" * 64)
        self.assertEqual(added, 1)
        got = self.receipts()
        self.assertEqual(len(got), 1)
        r = got[0]
        self.assertEqual((r["status"], r["source"], r["store"], r["purchased_at"], r["subtotal_cents"],
                          r["tax_cents"], r["total_cents"], r["item_count"], r["engine"]),
                         ("decoded", "order", "Example Shop", "2030-06-10", 1700, 100, 1800, 2, "order"))
        self.assertEqual([(x["description"], x["qty"], x["line_cents"]) for x in self.items(r["id"])],
                         [("Bananas", 2, 200), ("HDMI Cable", 1, 1500)])
        self.assertEqual(json.loads(r["checks"])["intake"], {"source": "order:amazon", "sha": "a" * 64,
                                                            "currency": "USD"})
        self.assertTrue(r["identity_key"])

    def test_shipping_is_a_line_so_the_lines_add_up_to_the_order_total(self):
        load.load_orders(self.h, self.result(order_rows(shipping="2.00", total="20.00")), "b" * 64)
        r = self.receipts()[0]
        self.assertEqual(sum(x["line_cents"] for x in self.items(r["id"])), 1900)
        self.assertEqual((r["subtotal_cents"], r["tax_cents"], r["total_cents"]), (1900, 100, 2000))

    def test_loading_the_same_export_twice_adds_nothing(self):
        result = self.result()
        self.assertEqual(load.load_orders(self.h, result, "c" * 64), 1)
        rid = self.receipts()[0]["id"]
        before = self.items(rid)
        self.assertEqual(load.load_orders(self.h, result, "c" * 64), 0)
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(self.items(rid), before)


class Matching(LoadCase):
    def result(self, rows=None):
        return super().result(rows or order_rows(total="17.00", tax="0.00"))

    def test_an_order_matches_its_bank_row_by_total_date_and_store(self):
        self.charge("t-shop", 1700)
        self.charge("t-short", 1699)
        self.charge("t-cafe", 1700, merchant="Corner Cafe")
        self.assertEqual(load.load_orders(self.h, self.result(), "d" * 64), 1)
        rid = self.receipts()[0]["id"]
        self.assertEqual((self.status(rid), self.links(rid)), ("linked", [("t-shop", "linked", None)]))
        self.assertEqual(json.loads(hubdb.get_setting(self.conn, match.STORE_MAP)),
                         {"exampleshop": ["example shop"]})

    def test_a_wrong_total_a_wrong_store_or_a_late_bank_row_does_not_match(self):
        self.charge("t-short", 1699)
        self.charge("t-late", 1700, day="2030-06-17")
        self.charge("t-cafe", 1700, merchant="Corner Cafe")
        load.load_orders(self.h, self.result(), "e" * 64)
        rid = self.receipts()[0]["id"]
        self.assertEqual((self.status(rid), self.links(rid)), ("decoded", []))

    def test_an_order_in_a_different_currency_does_not_match_the_bank_row(self):
        self.charge("t-shop", 1800)
        load.load_orders(self.h, self.result(order_rows(currency="EUR")), "h" * 64)
        rid = self.receipts()[0]["id"]
        self.assertEqual((self.status(rid), self.links(rid)), ("decoded", []))

    def test_a_null_currency_bank_row_is_usd_so_an_eur_order_does_not_match_it(self):
        self.charge("t-shop", 1800)
        blank(self.money_db, "t-shop")
        load.load_orders(self.h, self.result(order_rows(currency="EUR")), "i" * 64)
        rid = self.receipts()[0]["id"]
        self.assertEqual((self.status(rid), self.links(rid)), ("decoded", []))

    def test_a_null_currency_bank_row_matches_a_usd_order(self):
        self.charge("t-shop", 1800)
        blank(self.money_db, "t-shop")
        load.load_orders(self.h, self.result(order_rows()), "j" * 64)
        rid = self.receipts()[0]["id"]
        self.assertEqual((self.status(rid), self.links(rid)), ("linked", [("t-shop", "linked", None)]))

    def test_a_remembered_rejection_survives_loading_and_matching_again(self):
        self.charge("t-shop", 1700)
        result = self.result()
        load.load_orders(self.h, result, "f" * 64)
        rid = self.receipts()[0]["id"]
        self.assertEqual(self.status(rid), "linked")
        st, res = self.h.handle("POST", "/api/feedback", {}, {"target": "receipt", "id": str(rid), "action": "unlink"})
        self.assertEqual(st, 201, res)
        self.assertEqual(load.load_orders(self.h, result, "f" * 64), 0)
        self.assertEqual((self.status(rid), self.links(rid), self.splits("t-shop")),
                         ("decoded", [("t-shop", "rejected", None)], []))


class Splits(LoadCase):
    def test_a_matched_multi_item_order_splits_the_bank_row_by_item_category(self):
        self.charge("t-shop", 1800)
        load.load_orders(self.h, self.result(), "g" * 64)
        rid = self.receipts()[0]["id"]
        self.assertEqual((self.status(rid), self.links(rid)), ("linked", [("t-shop", "linked", None)]))
        sp = self.splits("t-shop")
        self.assertEqual({x[1] for x in sp}, {"groceries", "shopping"})
        self.assertEqual(sum(x[2] for x in sp), 1800)
        self.assertTrue(all(x[3] == "receipt" and x[4] == rid for x in sp))
        self.assertEqual(sum(x["line_cents"] + x["tax_cents"] for x in self.items(rid)), 1800)


class Ingest(LoadCase):
    def path(self) -> Path:
        path = self.root / "amazon.csv"
        path.write_bytes(csv_bytes(order_rows()))
        return path

    def test_ingest_loads_an_order_file_and_records_the_count(self):
        path = self.path()
        first = pipeline.ingest(self.h, path)
        self.assertEqual((first["status"], first["loaded"], first["rows"]), ("loaded", 1, 1))
        self.assertEqual((first["added"], first["transactions"], first["duplicate"]), (0, 0, False))
        self.assertEqual(len(self.receipts()), 1)
        entry = dict(self.conn.execute("SELECT * FROM intake_files").fetchone())
        self.assertEqual((entry["status"], entry["parser"], entry["rows"]), ("loaded", "amazon_orders", 1))
        second = pipeline.ingest(self.h, path)
        self.assertEqual((second["status"], second["loaded"], second["duplicate"]), ("loaded", 0, True))
        self.assertEqual(len(self.receipts()), 1)

    def test_the_intake_command_loads_an_order_file(self):
        path = self.path()
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.money_db)}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["intake", str(path)]), 0)
        self.assertIn("loaded=1", out.getvalue())
        self.assertEqual(len(self.receipts()), 1)

    def test_the_intake_command_marks_the_order_parser_as_a_synthetic_layout(self):
        path = self.path()
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.money_db)}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["intake", str(path)]), 0)
        self.assertIn("parser=amazon_orders (synthetic layout)", out.getvalue())
