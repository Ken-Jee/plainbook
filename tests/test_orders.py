from __future__ import annotations

import csv
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moneyhub_oss import fixture
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.intake import parsers, pipeline
from moneyhub_oss.intake.orders.amazon import LAYOUT as AMAZON_LAYOUT, AmazonParser
from moneyhub_oss.intake.orders.apple import LAYOUT as APPLE_LAYOUT, AppleParser
from moneyhub_oss.intake.orders.ebay import LAYOUT as EBAY_LAYOUT, EbayParser
from moneyhub_oss.intake.orders.walmart import LAYOUT as WALMART_LAYOUT, WalmartParser
from moneyhub_oss.intake.parsers import ParserError
from moneyhub_oss.sources import file_source, store as bankstore

ROWS = [
    ["SYN-1001", "2030-02-01", "Example Shop", "Example Widget", "2", "10.00", "20.00",
     "27.00", "3.00", "2.00", "USD"],
    ["SYN-1001", "2030-02-01", "Example Shop", "Sample Cable", "1", "2.00", "2.00",
     "27.00", "3.00", "2.00", "USD"],
]


def csv_bytes(layout, rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(layout)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def write(directory: Path, layout, rows, name: str = "orders.csv") -> Path:
    path = Path(directory) / name
    path.write_bytes(csv_bytes(layout, rows))
    return path


class OrderCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def sample(self, layout, name: str = "orders.csv", rows=None) -> Path:
        return write(self.root, layout, ROWS if rows is None else rows, name)

    def refused(self, parser, path: Path, words: str):
        with self.assertRaises(ParserError) as cm:
            parser.parse(path)
        self.assertIn(words, str(cm.exception))


class AmazonCase(OrderCase):
    def setUp(self):
        super().setUp()
        self.parser = AmazonParser()
        self.path = self.sample(AMAZON_LAYOUT)

    def test_detect_matches_only_the_exact_layout(self):
        self.assertEqual(self.parser.detect(self.path), 0.9)
        other = write(self.root, ("Order ID", "Total"), [], "other.csv")
        self.assertEqual(self.parser.detect(other), 0.0)

    def test_parse_returns_one_order_with_items_and_cents(self):
        result = self.parser.parse(self.path)
        self.assertEqual((result.kind, result.schema_version), ("order", 1))
        self.assertEqual(len(result.rows), 1)
        order = result.rows[0]
        self.assertEqual((order["source"], order["order_id"], order["date"], order["merchant"],
                          order["total_cents"], order["tax_cents"], order["shipping_cents"],
                          order["currency"]),
                         ("amazon", "SYN-1001", "2030-02-01", "Example Shop", 2700, 300, 200, "USD"))
        self.assertEqual(order["items"], [
            {"title": "Example Widget", "qty": 2, "unit_cents": 1000, "total_cents": 2000},
            {"title": "Sample Cable", "qty": 1, "unit_cents": 200, "total_cents": 200},
        ])

    def test_a_missing_column_is_refused(self):
        broken = list(AMAZON_LAYOUT)
        broken[8] = "Sales Tax"
        path = write(self.root, broken, ROWS, "broken.csv")
        self.refused(self.parser, path, "headers")

    def test_a_non_numeric_amount_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][5] = "NaN"
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "nan.csv", rows), "plain amount")

    def test_an_overflowing_amount_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][7] = "999999999999999999999999"
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "big.csv", rows), "too large")

    def test_a_bad_date_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][1] = "2030-02-30"
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "date.csv", rows), "not a real date")

    def test_more_than_fifty_thousand_rows_are_refused(self):
        rows = [ROWS[0] for _ in range(50_001)]
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "many.csv", rows), "more than 50000")

    def test_a_file_over_the_intake_cap_is_refused(self):
        parser = AmazonParser(max_bytes=self.path.stat().st_size - 1)
        self.refused(parser, self.path, "larger than the intake limit")

    def test_a_missing_file_is_refused_cleanly(self):
        self.refused(self.parser, self.root / "missing.csv", "cannot read")

    def test_an_enormous_quantity_is_refused_without_a_value_error(self):
        rows = [list(ROWS[0])]
        rows[0][4] = "9" * 5000
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "huge-qty.csv", rows), "out of range")

    def test_an_enormous_exponent_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][7] = "1E+999999"
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "huge-exp.csv", rows), "plain amount")

    def test_an_exponent_amount_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][7] = "1e5"
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "exp.csv", rows), "plain amount")

    def test_a_title_with_a_control_character_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][3] = "Widget\x00sneaky"
        self.refused(self.parser, self.sample(AMAZON_LAYOUT, "nul.csv", rows), "control characters")

    def test_a_zero_or_negative_order_total_is_refused(self):
        for bad in ("0.00", "-5.00"):
            rows = [list(ROWS[0])]
            rows[0][7] = bad
            self.refused(self.parser, self.sample(AMAZON_LAYOUT, f"total-{bad}.csv", rows),
                         "greater than zero")

    def test_another_layout_is_not_detected(self):
        other = write(self.root, ("Order Number", "Purchase Date", "Vendor"), [], "apple.csv")
        self.assertEqual(self.parser.detect(other), 0.0)


class AppleCase(OrderCase):
    def setUp(self):
        super().setUp()
        self.parser = AppleParser()
        self.path = self.sample(APPLE_LAYOUT)

    def test_detect_matches_only_the_exact_layout(self):
        self.assertEqual(self.parser.detect(self.path), 0.9)
        self.assertEqual(self.parser.detect(self.sample(AMAZON_LAYOUT, "amazon.csv")), 0.0)

    def test_parse_returns_one_order_with_items_and_cents(self):
        result = self.parser.parse(self.path)
        self.assertEqual((result.kind, result.schema_version), ("order", 1))
        self.assertEqual(len(result.rows), 1)
        order = result.rows[0]
        self.assertEqual((order["source"], order["order_id"], order["date"], order["merchant"],
                          order["total_cents"], order["tax_cents"], order["shipping_cents"],
                          order["currency"]),
                         ("apple", "SYN-1001", "2030-02-01", "Example Shop", 2700, 300, 200, "USD"))
        self.assertEqual(order["items"], [
            {"title": "Example Widget", "qty": 2, "unit_cents": 1000, "total_cents": 2000},
            {"title": "Sample Cable", "qty": 1, "unit_cents": 200, "total_cents": 200},
        ])

    def test_a_dollar_sign_and_commas_are_read_as_cents(self):
        rows = [list(ROWS[0]), list(ROWS[1])]
        rows[0][5] = "$1,000.00"
        rows[0][6] = "$2,000.00"
        rows[0][7] = rows[1][7] = "$2,700.00"
        path = self.sample(APPLE_LAYOUT, "money.csv", rows)
        order = self.parser.parse(path).rows[0]
        self.assertEqual((order["total_cents"], order["items"][0]["total_cents"]), (270000, 200000))


class EbayCase(OrderCase):
    def setUp(self):
        super().setUp()
        self.parser = EbayParser()
        self.path = self.sample(EBAY_LAYOUT)

    def test_detect_matches_only_the_exact_layout(self):
        self.assertEqual(self.parser.detect(self.path), 0.9)
        self.assertEqual(self.parser.detect(self.sample(APPLE_LAYOUT, "apple.csv")), 0.0)

    def test_parse_returns_one_order_with_items_and_cents(self):
        result = self.parser.parse(self.path)
        self.assertEqual((result.kind, result.schema_version), ("order", 1))
        self.assertEqual(len(result.rows), 1)
        order = result.rows[0]
        self.assertEqual((order["source"], order["order_id"], order["date"], order["merchant"],
                          order["total_cents"], order["tax_cents"], order["shipping_cents"],
                          order["currency"]),
                         ("ebay", "SYN-1001", "2030-02-01", "Example Shop", 2700, 300, 200, "USD"))
        self.assertEqual(order["items"], [
            {"title": "Example Widget", "qty": 2, "unit_cents": 1000, "total_cents": 2000},
            {"title": "Sample Cable", "qty": 1, "unit_cents": 200, "total_cents": 200},
        ])

    def test_items_group_into_separate_orders(self):
        rows = list(ROWS) + [["SYN-1002", "2030-02-02", "Sample Store", "Demo Book", "1",
                              "7.50", "7.50", "7.50", "0.00", "0.00", "USD"]]
        got = self.parser.parse(self.sample(EBAY_LAYOUT, "two.csv", rows)).rows
        self.assertEqual([(o["order_id"], o["total_cents"], len(o["items"])) for o in got],
                         [("SYN-1001", 2700, 2), ("SYN-1002", 750, 1)])

    def test_rows_that_disagree_on_the_order_total_are_refused(self):
        rows = list(ROWS)
        rows[1] = list(rows[1])
        rows[1][7] = "28.00"
        self.refused(self.parser, self.sample(EBAY_LAYOUT, "mixed.csv", rows), "disagree")


class WalmartCase(OrderCase):
    def setUp(self):
        super().setUp()
        self.parser = WalmartParser()
        self.path = self.sample(WALMART_LAYOUT)

    def test_detect_matches_only_the_exact_layout(self):
        self.assertEqual(self.parser.detect(self.path), 0.9)
        self.assertEqual(self.parser.detect(self.sample(EBAY_LAYOUT, "ebay.csv")), 0.0)

    def test_parse_returns_one_order_with_items_and_cents(self):
        result = self.parser.parse(self.path)
        self.assertEqual((result.kind, result.schema_version), ("order", 1))
        self.assertEqual(len(result.rows), 1)
        order = result.rows[0]
        self.assertEqual((order["source"], order["order_id"], order["date"], order["merchant"],
                          order["total_cents"], order["tax_cents"], order["shipping_cents"],
                          order["currency"]),
                         ("walmart", "SYN-1001", "2030-02-01", "Example Shop", 2700, 300, 200, "USD"))
        self.assertEqual(order["items"], [
            {"title": "Example Widget", "qty": 2, "unit_cents": 1000, "total_cents": 2000},
            {"title": "Sample Cable", "qty": 1, "unit_cents": 200, "total_cents": 200},
        ])

    def test_a_quantity_that_is_not_a_whole_number_is_refused(self):
        rows = [list(ROWS[0])]
        rows[0][4] = "two"
        self.refused(self.parser, self.sample(WALMART_LAYOUT, "qty.csv", rows), "quantity")


class RegistryCase(unittest.TestCase):
    def test_the_bundled_registry_lists_the_four_order_parsers(self):
        names = parsers.registry_for().names()
        for name in ("amazon_orders", "apple_orders", "ebay_orders", "walmart_orders"):
            self.assertIn(name, names)
        for name in ("csv_bank", "ofx", "qfx"):
            self.assertIn(name, names)

    def test_each_order_parser_is_marked_synthetic(self):
        for parser in (AmazonParser(), AppleParser(), EbayParser(), WalmartParser()):
            self.assertTrue(getattr(parser, "synthetic", False), parser.name)
        self.assertFalse(getattr(parsers.CsvBankParser(), "synthetic", False))

    def test_each_layout_selects_only_its_own_parser(self):
        cases = (("amazon", AMAZON_LAYOUT, "amazon_orders"), ("apple", APPLE_LAYOUT, "apple_orders"),
                 ("ebay", EBAY_LAYOUT, "ebay_orders"), ("walmart", WALMART_LAYOUT, "walmart_orders"))
        with tempfile.TemporaryDirectory() as d:
            registry = parsers.registry_for()
            for tag, layout, name in cases:
                path = write(Path(d), layout, ROWS, f"{tag}.csv")
                self.assertEqual(registry.best(path).name, name)
                others = [p for p in (AmazonParser(), AppleParser(), EbayParser(), WalmartParser())
                          if p.name != name]
                for other in others:
                    self.assertEqual(other.detect(path), 0.0, f"{other.name} matched {tag}")


class IngestOrderCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        self.env.start()
        for name in (file_source.FILE_NAME, file_source.FORMAT_NAME, file_source.MAP_NAME,
                     file_source.ACCOUNT_NAME, file_source.INSTITUTION_NAME, "MONEYHUB_PLUGINS"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def hub_for(self, tag: str):
        cfg = Config(bank_db=self.root / tag / bankstore.DB_NAME, data_dir=self.root / tag,
                     pin=None, no_auth=True, port=0)
        cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fixture.build(cfg.bank_db)
        return cfg, Hub(cfg)

    def test_an_order_file_is_recorded_as_loaded_and_not_loaded_as_transactions(self):
        cfg, hub = self.hub_for("orders")
        path = write(self.root, AMAZON_LAYOUT, ROWS, "amazon.csv")
        try:
            first = pipeline.ingest(hub, path)
            second = pipeline.ingest(hub, path)
        finally:
            hub.close()
        self.assertEqual((first["status"], first["rows"], first["added"], first["transactions"],
                          first["loaded"], first["duplicate"]), ("loaded", 1, 0, 0, 1, False))
        self.assertEqual((second["status"], second["rows"], second["loaded"], second["duplicate"]),
                         ("loaded", 1, 0, True))
        conn = sqlite3.connect(cfg.hub_db)
        conn.row_factory = sqlite3.Row
        try:
            got = [dict(r) for r in conn.execute("SELECT * FROM intake_files").fetchall()]
        finally:
            conn.close()
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["status"], got[0]["parser"], got[0]["rows"]), ("loaded", "amazon_orders", 1))
        store = bankstore.Store(cfg.bank_db.parent, name=cfg.bank_db.name)
        try:
            count = store.db.execute(
                "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'").fetchone()[0]
        finally:
            store.close()
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
