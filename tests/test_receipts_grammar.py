from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from moneyhub_oss.config import Config
from moneyhub_oss.intake import parsers
from moneyhub_oss.intake.receipt_text import ReceiptTextParser
from moneyhub_oss.receipts import grammar, parse

PACKS = Path(__file__).resolve().parent / "data" / "receipt-packs"

CLASSIC = ["Sample Mart", "Example Plaza", "100 Sample Rd", "Springfield, ST 00000", "Your Cashier: X",
           "TEST COLA 12PK 12.00 T", "Price Cut -2.00 T", "TEST SNACKS 4.50 F", "You Saved 1.00",
           "TEST BANANAS", "2.00 lb @ 0.75/ lb 1.50 F", "TEST NAPKINS 8.00 T", "CPN Testbrand -1.00 F",
           "Order Total 23.00", "Sales Tax 1.35", "Grand Total 24.35", "Credit Payment 24.35", "Change 0.00",
           "Savings Recap", "Maker Coupon 1.00", "Sale Price Savings 3.00", "Sample Mart Club Savings", "4.00",
           "Thank you for shopping at store 0123"]


class PackCase(unittest.TestCase):
    def setUp(self):
        old = grammar.PACK_DIR
        grammar.PACK_DIR = PACKS
        grammar.load_pack.cache_clear()

        def restore():
            grammar.PACK_DIR = old
            grammar.load_pack.cache_clear()
        self.addCleanup(restore)
        self.pack = grammar.load_pack("sample-mart")


class Packs(unittest.TestCase):
    def test_no_pack_ships_so_every_store_reads_generic(self):
        self.assertEqual(grammar.packs(), ())
        self.assertEqual(grammar.template_of(CLASSIC), "generic")


class Features(PackCase):
    def test_flag_token_after_and_before_the_amount_case_kept(self):
        for line, head, flag in (("TEST ITEM 4.19 t F", "TEST ITEM", "t F"), ("TEST ITEM 2.89 T", "TEST ITEM", "T"),
                                 ("Test Item FT 5.99", "TEST ITEM", "FT"), ("Test Item F 0.00", "TEST ITEM", "F")):
            ln = grammar.features(line, self.pack)
            self.assertEqual((ln.head, ln.flag), (head, flag), line)

    def test_signs(self):
        for line in ("Promotion -1.00", "Promotion 1.00-", "Promotion (1.00)", "Promotion 1.00 CR", "Promotion -$1.00"):
            ln = grammar.features(line, {})
            self.assertEqual((ln.amount, ln.neg), (100, True), line)

    def test_one_decimal_rate_and_its_amount(self):
        r = grammar.parse_v2("e", ["Sample Mart", "TEST A FT 8.98", "Subtotal 8.98", "Sales Tax 7.5% - T 0.67", "Total 9.65"])
        self.assertEqual(list(r.taxes.values()), [("7.5", 67, None)])

    def test_line_types(self):
        r = grammar.parse_v2("e", CLASSIC)
        want = ["other"] * 5 + ["item", "discount", "item", "promo", "item", "weight", "item", "discount", "subtotal", "tax",
                                "total", "payment", "payment", "promo", "promo", "promo", "promo", "promo", "other"]
        self.assertEqual(r.types, want)
        self.assertEqual(r.template, "sample-mart")

    def test_assembly(self):
        r = grammar.parse_v2("e", CLASSIC)
        got = [(it.desc, it.price, it.disc, it.flag) for it in r.items]
        self.assertEqual(got, [("TEST COLA 12PK", 1200, 200, "T"), ("TEST SNACKS", 450, 0, "F"), ("TEST BANANAS", 150, 0, "F"),
                               ("TEST NAPKINS", 800, 0, "T")])
        self.assertEqual((r.rdisc, r.notes_cents, r.ident.get("store_number")), (100, 100, "0123"))

    def test_you_saved_never_changes_money(self):
        r = grammar.parse_v2("e", CLASSIC)
        self.assertEqual(sum(it.price - it.disc for it in r.items) - r.rdisc, r.subtotal)

    def test_a_crop_without_header_still_finds_the_pack(self):
        self.assertEqual(grammar.packs(), ("sample-mart",))
        self.assertEqual(grammar.template_of(CLASSIC[5:]), "sample-mart")
        self.assertEqual(grammar.template_of(["CORNER SHOP", "MILK 2.00", "TOTAL 2.00"]), "generic")

    def test_pack_checks(self):
        self.assertEqual(grammar.pack_checks(grammar.parse_v2("e", CLASSIC), "sample-mart"), [])
        bad = [ln.replace("Maker Coupon 1.00", "Maker Coupon 2.00") for ln in CLASSIC]
        bad[bad.index("4.00")] = "5.00"
        self.assertEqual(grammar.pack_checks(grammar.parse_v2("e", bad), "sample-mart"), ["maker coupons"])

    def test_walmart_target_costco_keep_v1(self):
        for head in ("WALMART", "TARGET", "COSTCO WHOLESALE"):
            r = grammar.parse_v2("e", [head, "MILK 2.00", "SUBTOTAL 2.00", "TOTAL 2.00"])
            self.assertEqual((r.grammar, r.template), ("v1", parse.detect_template([head])), head)


class IntakeSetting(PackCase):
    def test_off_by_default_and_v1_unchanged(self):
        text = "\n".join(["CORNER SHOP", "MILK 2.00", "BREAD 3.00", "SUBTOTAL 5.00", "TAX 0.35", "TOTAL 5.35"])
        self.assertEqual(Config(data_dir=Path(tempfile.gettempdir()), no_auth=True).receipt_grammar, "v1")
        a = ReceiptTextParser().parse_text(text)
        b = ReceiptTextParser(grammar="v1").parse_text(text)
        c = ReceiptTextParser(grammar="v3").parse_text(text)
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertNotIn("grammar", a)
        self.assertEqual(a["total_cents"], 535)
        with self.assertRaises(parsers.ParserError):
            ReceiptTextParser().parse_text("\n".join(CLASSIC))

    def test_v2_reads_the_pack_and_reports_its_checks(self):
        doc = ReceiptTextParser(grammar="v2").parse_text("\n".join(CLASSIC))
        self.assertEqual((doc["grammar"], doc["pack"], doc["total_cents"], doc["tax_cents"]), ("v2", "sample-mart", 2435, 135))
        self.assertEqual([i["description"] for i in doc["items"]], ["TEST COLA 12PK", "TEST SNACKS", "TEST BANANAS", "TEST NAPKINS"])
        self.assertEqual((doc["receipt_discount_cents"], doc["pack_checks_failed"]), (100, []))

    def test_the_registry_passes_the_setting(self):
        reg = parsers.registry_for(receipt_grammar="v2")
        self.assertEqual(reg._parsers["receipt_text"].grammar, "v2")
        self.assertEqual(parsers.registry_for()._parsers["receipt_text"].grammar, "v1")

    def test_env(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"MONEYHUB_RECEIPT_GRAMMAR": "v2"}):
            self.assertEqual(Config(data_dir=Path(tempfile.gettempdir()), no_auth=True).receipt_grammar, "v2")
        with mock.patch.dict(os.environ, {"MONEYHUB_RECEIPT_GRAMMAR": "yes"}):
            self.assertEqual(Config(data_dir=Path(tempfile.gettempdir()), no_auth=True).receipt_grammar, "v1")


if __name__ == "__main__":
    unittest.main()
