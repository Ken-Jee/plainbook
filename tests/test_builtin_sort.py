from __future__ import annotations

import json
import unittest
from pathlib import Path

from moneyhub_oss import engine
from moneyhub_oss.taxonomy import DEFAULT_NODES, Taxonomy

TAX = Taxonomy.default()


def raw(name, cents=-1200, primary="OTHER", detailed="OTHER_OTHER", merchant_name=None, tid="t1"):
    return {"transaction_id": tid, "account_id": "a", "date": "2030-06-01", "amount_cents": cents, "name": name,
            "merchant_name": merchant_name, "pending": 0, "category_primary": primary, "category_detailed": detailed}


def sort(row, merchants=None, overrides=None, rules=None, tax=TAX):
    return engine.apply_overlays([row], merchants or {}, overrides or {}, rules or [], tax)[0]


class Cleanup(unittest.TestCase):
    def test_known_merchants_get_their_name(self):
        for name, want in [("Pos Debit- 1234 1234 Earnin Xy", "Earnin"), ("Pos Debit 1234 Amazon Mktplace Pm Amzn.com/bill", "Amazon"),
                           ("Pos Debit- 1234 1234 Amazon Reta* 9zz9z Www.amazon.co", "Amazon"), ("Pos Debit 1234 Dd *doordash Mcdon", "DoorDash"),
                           ("Pos Debit 1234 Github, Inc. +18005550100", "GitHub"), ("Pos Debit 1234 Uber * Eats Pending", "Uber Eats"),
                           ("Pos Debit- 1234 1234 Openai *chatgpt Su Openai.com", "OpenAI"), ("MCDONALD'S F1234", "McDonald's")]:
            self.assertEqual(engine.clean_merchant(name, None), want, name)

    def test_strips_phone_pending_web_and_state(self):
        self.assertEqual(engine.clean_merchant("Pos Debit 1234 Zqx Widgets +18005550100 Pending", None), "Zqx Widgets")
        self.assertEqual(engine.clean_merchant("Pos Debit- 1234 1234 Zqxshop.com Zqxshop DE", None), "Zqxshop Zqxshop")
        self.assertEqual(engine.clean_merchant("SQ *ZQX TEA HOUSE OAKLAND CA", None), "Zqx Tea House Oakland")
        self.assertEqual(engine.clean_merchant("Zqx Dine In", None), "Zqx Dine in")

    def test_bank_merchant_name_and_its_key_are_unchanged(self):
        self.assertEqual(engine.clean_merchant("AMAZON MKTPL*AB12", "Amazon.com"), "Amazon.com")
        self.assertEqual(engine.merchant_key("AMAZON MKTPL*AB12", "Amazon.com"), "amazon com")

    def test_variants_group_under_one_key(self):
        keys = {engine.merchant_key(n, None) for n in ["Pos Debit- 1234 1234 Earnin Ab", "Pos Debit- 1234 1234 Earnin Cd", "EARNIN ACTIVEHOURS"]}
        self.assertEqual(keys, {"earnin"})


class Patterns(unittest.TestCase):
    def test_brand_hits(self):
        for name, want in [("Pos Debit 1234 Wawa 5145", "transport.gas"), ("NETFLIX.COM 866-579-7172 CA", "subscriptions.media.streaming"),
                           ("Pos Debit- 1234 1234 Vultr By Constant Vultr.com", "subscriptions.tech.cloud"), ("SPOTIFY USA", "subscriptions.media.music"),
                           ("CVS/PHARMACY #01234", "health.pharmacy"), ("KROGER #512", "groceries"), ("DELTA AIR 0062312345678", "travel"),
                           ("PLANET FITNESS CLUB FEES", "subscriptions.other"), ("COMCAST CABLE COMM", "utilities.internet"), ("GEICO *AUTO", "insurance.car")]:
            self.assertEqual(engine.builtin_category(name, None, False, TAX), want, name)

    def test_longest_phrase_wins_then_file_order(self):
        self.assertEqual(engine.builtin_category("UBER *EATS", None, False, TAX), "dining.delivery")
        self.assertEqual(engine.builtin_category("UBER *TRIP", None, False, TAX), "transport.rideshare")
        self.assertEqual(engine.builtin_category("PIZZA HUT 0042", None, False, TAX), "dining.fast_food")
        self.assertEqual(engine.builtin_category("LOWES FOODS #12", None, False, TAX), "groceries")
        self.assertEqual(engine.builtin_category("LOWES #1234", None, False, TAX), "shopping.home")
        self.assertEqual(engine.builtin_category("ZELLE TO ZQX PIZZA", None, False, TAX), "transfer.p2p")
        self.assertEqual(engine.builtin_category("PAYPAL *NETFLIX", None, False, TAX), "subscriptions.media.streaming")

    def test_heuristics(self):
        for name, want in [("Zelle Debit", "transfer.p2p"), ("VENMO PAYMENT 1023", "transfer.p2p"), ("Cash App*Zqx Q", "transfer.p2p"),
                           ("APPLE CASH SENT MONEY", "transfer.p2p"), ("Pos Debit- 1234 1234 Earnin Ie", "transfer.advance"),
                           ("BRIGIT 8005550100", "transfer.advance"), ("Pos Debit 1234 Coinbase", "transfer"), ("Zqx's Chinese Cu", "dining.restaurants"),
                           ("Zqx Cookies-o", "dining.restaurants"), ("ZQX COFFEE ROASTERS", "dining.coffee"), ("ZQX TAQUERIA", "dining.restaurants")]:
            self.assertEqual(engine.builtin_category(name, None, False, TAX), want, name)

    def test_money_in_only_sorts_into_transfers(self):
        self.assertIsNone(engine.builtin_category("STARBUCKS REFUND", None, True, TAX))
        self.assertIsNone(engine.builtin_category("UBER PAYOUT", None, True, TAX))
        self.assertEqual(engine.builtin_category("ZELLE CREDIT", None, True, TAX), "transfer.p2p")
        self.assertEqual(engine.builtin_category("EARNIN ADVANCE", None, True, TAX), "transfer.advance")

    def test_whole_words_only_and_unknown_stays_unsorted(self):
        for name in ["ZQX HOLDINGS LLC", "EARNINGS TRANSFER ZQX", "SHELLFISH ZQX", "TARGETED ZQX", "Acme Corp", ""]:
            self.assertIsNone(engine.builtin_category(name, None, False, TAX), name)
        self.assertEqual(sort(raw("ZQX HOLDINGS LLC"))["category"], "other")

    def test_follows_a_changed_taxonomy(self):
        nodes = [{"id": i, "parent_id": p, "label": l, "role": r, "sort": k, "archived": i == "transfer.p2p"} for k, (i, p, l, r) in enumerate(DEFAULT_NODES)]
        self.assertEqual(engine.builtin_category("Zelle Debit", None, False, Taxonomy(nodes)), "transfer")
        trimmed = Taxonomy([n for n in nodes if not n["id"].startswith("dining")])
        self.assertIsNone(engine.builtin_category("STARBUCKS", None, False, trimmed))


class Precedence(unittest.TestCase):
    def test_builtin_fills_only_what_the_bank_left_unsorted(self):
        t = sort(raw("Pos Debit 1234 Amazon Mktplace Pm Amzn.com/bill"))
        self.assertEqual((t["category"], t["category_source"], t["confirmed"], t["merchant"], t["merchant_key"]),
                         ("shopping.online", "builtin", False, "Amazon", "amazon"))
        t = sort(raw("AMAZON MKTPL*AB12", primary="FOOD_AND_DRINK", detailed="FOOD_AND_DRINK_GROCERIES"))
        self.assertEqual((t["category"], t["category_source"]), ("groceries", "plaid"))
        self.assertEqual(sort(raw("STARBUCKS", primary=None, detailed=None))["category_source"], "builtin")

    def test_a_known_merchant_beats_the_banks_catch_all_code(self):
        vague = dict(primary="GENERAL_SERVICES", detailed="GENERAL_SERVICES_OTHER_GENERAL_SERVICES")
        t = sort(raw("GITHUB, INC.", merchant_name="GitHub", **vague))
        self.assertEqual((t["category"], t["category_source"]), ("subscriptions.tech.software", "builtin"))
        self.assertEqual(sort(raw("GITHUB, INC.", merchant_name="GitHub", cents=1200, **vague))["category_source"], "plaid")
        self.assertEqual(sort(raw("SOME LOCAL SHOP", **vague))["category_source"], "plaid")

    def test_your_choices_and_the_classifier_win(self):
        row = raw("Pos Debit 1234 Amazon Mktplace")
        self.assertEqual(sort(row, overrides={"t1": {"category": "fun"}})["category_source"], "edit")
        self.assertEqual(sort(row, rules=[{"pattern": "amazon", "field": "any", "category": "tech.gadgets"}])["category"], "tech.gadgets")
        self.assertEqual(sort(row, merchants={"amazon": {"category": "household"}})["category"], "household")
        model = sort(row, merchants={"amazon": {"category": "household", "source": "model", "confidence": 0.9, "confirmed": 0}})
        self.assertEqual((model["category"], model["category_source"]), ("household", "model"))
        self.assertEqual(sort(dict(row, entry_category="fun"))["category_source"], "entry")


class PatternFile(unittest.TestCase):
    def test_every_phrase_is_normalised_unique_and_points_at_a_real_category(self):
        data = json.loads((Path(engine.__file__).with_name("builtin_sort.json")).read_text())
        seen = set()
        for g in data["groups"]:
            self.assertIn(g["category"], TAX.nodes)
            self.assertNotEqual(TAX.role(g["category"]), "unsorted")
            for name, phrases in [*g.get("merchants", {}).items(), (None, g.get("keywords", []))]:
                self.assertTrue(phrases or name is None, name)
                for p in phrases:
                    self.assertEqual(p, " ".join(engine.sort_words(p)))
                    self.assertNotIn(p, seen)
                    seen.add(p)
        self.assertGreater(len(seen), 500)


if __name__ == "__main__":
    unittest.main()
