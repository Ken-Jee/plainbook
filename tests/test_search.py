"""Activity search: every word matches somewhere in the charge, and the list, totals and pages agree."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from urllib.parse import quote

from moneyhub_oss.search import Search, plain
from tests.test_api import ServerCase

CASES = json.loads((Path(__file__).parent / "data" / "search-cases.json").read_text())


class Words(unittest.TestCase):
    def test_every_word_matches_somewhere_in_the_charge(self):
        for text, want in CASES["searches"]:
            find = Search(text)
            found = [k for k, c in CASES["charges"].items()
                     if find.hit(c["date"], c["amount_cents"], plain(f"{c['merchant']} {c['name'] or ''} {c['merchant_name'] or ''} {c['path']} {c['note'] or ''} "
                                                               f"{' '.join(c['tags'])}\n{c['account']}"))]
            with self.subTest(text):
                self.assertEqual(found, want)


    def test_a_word_typed_many_times_is_looked_for_once(self):
        self.assertEqual(len(Search("e " * 20_000 + "may").words), 2)


class Lists(ServerCase):
    def search(self, text: str, **more) -> dict:
        st, d, _ = self.req("GET", f"/api/transactions?q={quote(text)}" + "".join(f"&{k}={v}" for k, v in more.items()))
        self.assertEqual(st, 200, text)
        return d

    def test_shop_month_amount_and_account_together(self):
        one = next(t for t in self.search("streamflix")["items"] if t["date"].startswith("2030-05"))
        dollars, account = abs(one["amount_cents"]) // 100, one["account"]
        for text in ("streamflix may 2030", "2030 may streamflix", f"${dollars} streamflix may 2030", f"{account} {dollars} may 2030 streamflix"):
            self.assertEqual([t["id"] for t in self.search(text)["items"]], [one["id"]], text)

    def test_pages_add_up_to_the_whole_search(self):
        whole = self.search("may checking", limit=500)
        self.assertGreater(whole["total"], 10)
        self.assertEqual(whole["total"], len(whole["items"]))
        self.assertTrue(all(t["date"][5:7] == "05" for t in whole["items"]))
        paged, offset = [], 0
        while offset is not None:
            page = self.search("may checking", limit=7, offset=offset)
            self.assertEqual((page["total"], page["sum_cents"], page["spend_cents"]), (whole["total"], whole["sum_cents"], whole["spend_cents"]))
            paged += page["items"]
            offset = page["next_offset"]
        self.assertEqual([t["id"] for t in paged], [t["id"] for t in whole["items"]])
        self.assertEqual(sum(t["amount_cents"] for t in paged), whole["sum_cents"])


if __name__ == "__main__":
    unittest.main()
