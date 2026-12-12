from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, engine, fixture, folders, hubdb
from moneyhub_oss.api import ApiError, Hub
from moneyhub_oss.config import Config

AS_OF = date(2030, 6, 15)


class FolderCase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.money = cls.root / "money.sqlite"
        fixture.build(cls.money, AS_OF)
        cls.money_bytes = cls.money.read_bytes()
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def setUp(self):
        type(self).n += 1
        self.data_dir = self.root / f"hub{self.n}"
        self.hub = Hub(Config(bank_db=self.money, data_dir=self.data_dir, pin=None, no_auth=True,
                              bind="127.0.0.1", port=0))
        fixture.seed_hub(self.hub, (AS_OF - timedelta(days=1)).isoformat())

    def tearDown(self):
        self.hub.close()
        self.assertEqual(self.money.read_bytes(), self.money_bytes, "the bank store never changes through folders")

    def call(self, method, path, body=None, q=None):
        return self.hub.handle(method, path, q or {}, body)

    def ok(self, method, path, body=None, q=None):
        st, res = self.call(method, path, body, q)
        self.assertLess(st, 300, res)
        return res

    def fb(self, **body):
        return self.ok("POST", "/api/feedback", {"target": "folder", **body})

    def row(self, pred):
        return next(t for t in self.hub.data()["txns"] if pred(t))

    def page(self, slug, month=None):
        return self.ok("GET", f"/api/folders/{slug}", q={"month": month} if month else {})

    def recon(self):
        return {c["id"]: c for c in self.hub.data()["reconcile"]["checks"]}

    def assert_folders_green(self):
        r = self.recon()
        for k in ("folder_categories", "folder_totals", "folder_category_match", "folder_once"):
            self.assertTrue(r[k]["ok"], (k, r[k]["detail"]))

    def build_ai(self):
        hw = self.row(lambda t: t["merchant_key"] == "voltforge")
        refund = self.row(lambda t: t["merchant_key"] == "notewise" and t["amount_cents"] > 0)
        self.fb(action="add", slug="ai", kind="merchant", ref="notewise")
        self.fb(action="add", slug="ai", kind="merchant", ref="promptly")
        self.fb(action="add", slug="ai", kind="txn", ref=hw["transaction_id"])
        self.fb(action="add", slug="ai", kind="txn", ref=refund["transaction_id"], mode="out")
        return hw, refund


class Membership(FolderCase):
    def test_starters_are_seeded_once_from_the_tree(self):
        res = self.ok("GET", "/api/folders")
        self.assertEqual([(f["slug"], f["name"]) for f in res["folders"]], [("ai", "AI"), ("house", "House")])
        house = self.page("house")
        self.assertEqual(sorted(m["ref"] for m in house["members"]), ["household", "rent", "shopping.home", "utilities"])
        self.assertTrue(all(m["kind"] == "category" for m in house["members"]))
        ai = self.page("ai")
        self.assertEqual([s["ref"] for s in ai["suggestions"]], ["notewise"])
        self.assertEqual(ai["members"][0]["ref"], "subscriptions.tech.ai")
        self.fb(action="archive", slug="ai")
        self.hub.close()
        self.hub = Hub(self.hub.cfg)
        self.assertEqual([f["slug"] for f in self.ok("GET", "/api/folders")["folders"]], ["house"])
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM folders").fetchone()[0], 2)

    def test_acceptance_1_ai_counts_each_charge_once_and_matches_a_hand_sum(self):
        hw, refund = self.build_ai()
        june = self.page("ai")
        self.assertEqual(june["spend_cents"], 2000 + 2000)
        may = self.page("ai", "2030-05")
        self.assertEqual(may["spend_cents"], 2000 + 2000 + 34900)
        ids = {c["id"] for c in may["charges"]}
        self.assertIn(hw["transaction_id"], ids)
        self.assertNotIn(refund["transaction_id"], ids)
        self.assertEqual(len(ids), may["charges_total"])
        fd = self.hub.data()["folders"]
        ai = next(f for f in fd["folders"] if f["slug"] == "ai")
        self.assertEqual(len(fd["membership"][ai["id"]]), len(set(fd["membership"][ai["id"]])))
        by_kind = {(m["kind"], m["mode"]): m for m in may["members"]}
        self.assertEqual(by_kind[("txn", "out")]["matches"], 1)
        self.assertIn("left out", by_kind[("txn", "out")]["detail"])
        self.assertEqual(may["folder"]["members_summary"], {"categories": 1, "merchants": 2, "series": 0, "bills": 0, "rules": 0, "added": 1, "left_out": 1})
        self.assertEqual(may["suggestions"], [])
        self.assertEqual(may["delta_cents"], may["spend_cents"] - may["typical_cents"])
        self.assertEqual([m["month"] for m in may["months"]][-1], "2030-06")
        self.assertEqual(len(may["months"]), 12)
        self.assertEqual(may["months"][-2]["cents"], may["spend_cents"])
        self.assertEqual(may["top_merchants"][0]["label"], "VoltForge")
        self.assert_folders_green()

    def test_series_bill_and_rule_members(self):
        d = self.hub.data()
        s = next(r for r in d["recurring"] if r["merchant_key"] == "streamflix")
        self.fb(action="create", name="Media")
        self.fb(action="add", slug="media", kind="series", ref=s["series_key"])
        fd = self.hub.data()["folders"]
        fid = next(f["id"] for f in fd["folders"] if f["slug"] == "media")
        streamflix = {t["transaction_id"] for t in self.hub.data()["txns"] if t["merchant_key"] == "streamflix"}
        self.assertEqual(set(fd["membership"][fid]), streamflix)
        bills = self.hub.data()["bills"]["bills"]
        matched = next(b for b in bills if b.get("matched") and b.get("merchant_key") == "fiberline")
        unmatched = next(b for b in bills if not b.get("matched"))
        self.fb(action="create", name="Bills")
        self.fb(action="add", slug="bills", kind="bill", ref=str(matched["id"]))
        res = self.fb(action="add", slug="bills", kind="bill", ref=str(unmatched["id"]))
        self.assertIn("no charges yet", res["summary"])
        page = self.page("bills")
        views = {m["ref"]: m for m in page["members"]}
        self.assertIn("brings nothing", views[str(unmatched["id"])]["detail"])
        self.assertEqual(views[str(unmatched["id"])]["matches"], 0)
        self.assertEqual(views[str(matched["id"])]["matches"], sum(1 for t in self.hub.data()["txns"] if t["merchant_key"] == "fiberline"))
        rule = self.ok("POST", "/api/rules", {"pattern": "promptly"})
        self.fb(action="create", name="Writing")
        self.fb(action="add", slug="writing", kind="rule", ref=str(rule["id"]))
        page = self.page("writing")
        self.assertEqual(page["members"][0]["matches"], 3)
        self.assertEqual(page["spend_cents"], 2000)
        self.assertEqual(page["not_counted"], {"count": 1, "cents": 3500, "kinds": {"income": 1}})
        self.assert_folders_green()

    def test_bad_writes_are_refused(self):
        bad = [({"action": "add", "slug": "ai", "kind": "merchant", "ref": "no such shop"}, 404),
               ({"action": "add", "slug": "ai", "kind": "category", "ref": "nope"}, 400),
               ({"action": "add", "slug": "ai", "kind": "merchant", "ref": "notewise", "mode": "out"}, 400),
               ({"action": "add", "slug": "ai", "kind": "tag", "ref": "x"}, 400),
               ({"action": "add", "slug": "ai", "kind": "category", "ref": "subscriptions.tech.ai"}, 409),
               ({"action": "remove", "slug": "ai", "kind": "merchant", "ref": "notewise"}, 404),
               ({"action": "add", "slug": "nope", "kind": "merchant", "ref": "notewise"}, 404),
               ({"action": "create", "name": "ai"}, 409),
               ({"action": "create", "name": "!!"}, 400),
               ({"action": "create", "name": "x" * 41}, 400),
               ({"action": "create"}, 400),
               ({"action": "rename", "slug": "ai", "name": "House"}, 409),
               ({"action": "reorder", "slugs": ["ai", "ai"]}, 400),
               ({"action": "reorder", "slugs": ["ai", "zzz"]}, 404),
               ({"action": "add", "slug": "ai", "kind": "merchant", "ref": "notewise", "category": "fun"}, 400),
               ({"action": "explode", "slug": "ai"}, 400)]
        for body, status in bad:
            st, res = self.call("POST", "/api/feedback", {"target": "folder", **body})
            self.assertEqual(st, status, (body, res))
        st, res = self.call("POST", "/api/feedback", {"target": "txn", "id": "x", "action": "confirm", "slug": "ai"})
        self.assertEqual(st, 400, res)
        self.fb(action="archive", slug="ai")
        self.assertEqual(self.call("POST", "/api/feedback", {"target": "folder", "action": "add", "slug": "ai", "kind": "merchant", "ref": "notewise"})[0], 409)
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM feedback").fetchone()[0], 1)


class Splits(FolderCase):
    def test_acceptance_2_a_split_charge_counts_only_its_matching_part(self):
        club = self.row(lambda t: t["merchant_key"] == "costbox" and t["amount_cents"] == -12000)
        tid = club["transaction_id"]
        self.ok("POST", "/api/feedback", {"target": "txn", "id": tid, "action": "split",
                                           "parts": [{"category": "groceries", "amount_cents": 8000}, {"category": "household", "amount_cents": 4000}]})
        house = self.page("house")
        parts = [c for c in house["charges"] if c["split_of"] == tid]
        self.assertEqual([(c["id"], c["amount_cents"], c["category"]) for c in parts], [(f"{tid}~2", -4000, "household")])
        ts = self.hub.data()["ts"]
        self.assertEqual(house["spend_cents"], sum(ts["by_month"]["2030-06"].get(n, 0) for n in ("rent", "utilities", "household", "shopping.home")))
        self.fb(action="create", name="Club")
        self.fb(action="add", slug="club", kind="merchant", ref="costbox")
        self.fb(action="create", name="One")
        self.fb(action="add", slug="one", kind="txn", ref=tid)
        self.fb(action="create", name="Part")
        self.fb(action="add", slug="part", kind="txn", ref=f"{tid}~1")
        fd = self.hub.data()["folders"]
        ids = {f["slug"]: set(fd["membership"][f["id"]]) for f in fd["folders"]}
        self.assertTrue({f"{tid}~1", f"{tid}~2"} <= ids["club"])
        self.assertEqual(ids["one"], {f"{tid}~1", f"{tid}~2"})
        self.assertEqual(ids["part"], {f"{tid}~1"})
        self.assertEqual(self.page("one")["spend_cents"], 12000)
        self.assertEqual(self.page("part")["spend_cents"], 8000)
        self.assert_folders_green()


class RollupAndInvariants(FolderCase):
    def test_acceptance_3_one_category_folders_equal_the_rollup_every_month(self):
        self.fb(action="create", name="Food out")
        self.fb(action="add", slug="food-out", kind="category", ref="dining")
        d = self.hub.data()
        fd, ts = d["folders"], d["ts"]
        for slug, node in (("ai", "subscriptions.tech.ai"), ("food-out", "dining")):
            fid = next(f["id"] for f in fd["folders"] if f["slug"] == slug)
            by_month = fd["figures"][fid]["by_month"]
            for m in ts["months"]:
                self.assertEqual(by_month.get(m, 0), ts["by_month"][m].get(node, 0), (slug, m))
            self.assertEqual(foldersmod_typical(by_month, ts), ts["nodes"][node]["typical_cents"])
        self.assertEqual(self.recon()["folder_category_match"]["detail"], "2 one-category folders, 0 months not equal to the category's roll-up")
        self.fb(action="create", name="Coffee")
        self.fb(action="add", slug="coffee", kind="category", ref="dining.coffee")
        self.ok("PATCH", "/api/taxonomy/dining.coffee", {"merge_into": "dining.restaurants"})
        d = self.hub.data()
        fid = next(f["id"] for f in d["folders"]["folders"] if f["slug"] == "coffee")
        for m in d["ts"]["months"]:
            self.assertEqual(d["folders"]["figures"][fid]["by_month"].get(m, 0), d["ts"]["by_month"][m].get("dining.restaurants", 0))
        self.assertIn("merged from Coffee", self.page("coffee")["members"][0]["detail"])
        self.assert_folders_green()
        self.assertTrue(d["reconcile"]["ok"])
        self.ok("PATCH", "/api/taxonomy/subscriptions.tech.ai", {"archived": True})
        r = self.recon()
        self.assertFalse(r["folder_categories"]["ok"])
        self.assertIn("1 on a missing or retired category", r["folder_categories"]["detail"])
        self.assertIn("retired", self.page("ai")["members"][0]["detail"])
        self.fb(action="archive", slug="ai")
        self.assertTrue(self.recon()["folder_categories"]["ok"])

    def test_every_f_invariant_has_a_mutant_only_it_catches(self):
        self.build_ai()
        self.fb(action="create", name="Food out")
        self.fb(action="add", slug="food-out", kind="category", ref="dining")
        self.fb(action="create", name="Pay")
        self.fb(action="add", slug="pay", kind="merchant", ref="acme logistics payroll")
        self.assertTrue(self.hub.data()["reconcile"]["ok"])

        def failed_with(**patches):
            saved = {k: getattr(folders, k) for k in patches}
            try:
                for k, fn in patches.items():
                    setattr(folders, k, fn(saved[k]))
                self.hub._bump()
                return [c["id"] for c in self.hub.data()["reconcile"]["checks"] if not c["ok"]]
            finally:
                for k, fn in saved.items():
                    setattr(folders, k, fn)
                self.hub._bump()

        def all_rows(orig):
            def f(membership, rows):
                out = {}
                for fid, ids in membership.items():
                    bm = {}
                    for tid in dict.fromkeys(ids):
                        bm[rows[tid]["date"][:7]] = bm.get(rows[tid]["date"][:7], 0) - rows[tid]["amount_cents"]
                    out[fid] = {"by_month": bm, "count_by_month": {}}
                return out
            return f
        self.assertEqual(failed_with(figures=all_rows), ["folder_totals"])
        self.assertEqual(failed_with(category_nodes=lambda orig: (lambda tax, node: {node})), ["folder_category_match"])
        self.assertEqual(failed_with(build_index=lambda orig: (lambda *a: ({k: v + v[:1] for k, v in orig(*a)[0].items()}, orig(*a)[1]))),
                         ["folder_once"])
        self.ok("PATCH", "/api/taxonomy/fun.games", {"archived": True})
        self.fb(action="add", slug="pay", kind="category", ref="fun.events")
        self.hub.hub.execute("UPDATE folder_members SET ref='fun.games' WHERE ref='fun.events'")
        self.hub._bump()
        self.assertEqual([c["id"] for c in self.hub.data()["reconcile"]["checks"] if not c["ok"]], ["folder_categories"])


def foldersmod_typical(by_month, ts):
    return folders.typical(by_month, ts["typical_from"])


class Overlap(FolderCase):
    def test_acceptance_4_a_charge_in_two_folders_and_no_sum_anywhere(self):
        before_spend = self.ok("GET", "/api/spend")
        before_home = self.ok("GET", "/api/home")["month"]
        self.build_ai()
        notewise = self.row(lambda t: t["merchant_key"] == "notewise" and t["date"][:7] == "2030-06")
        rule = self.ok("POST", "/api/rules", {"pattern": "promptly"})
        work = self.fb(action="create", name="Work")
        self.assertEqual(work["folder"]["slug"], "work")
        self.fb(action="add", slug="work", kind="rule", ref=str(rule["id"]))
        self.fb(action="add", slug="work", kind="txn", ref=notewise["transaction_id"])
        ai, wk = self.page("ai"), self.page("work")
        self.assertIn(notewise["transaction_id"], {c["id"] for c in ai["charges"]})
        self.assertIn(notewise["transaction_id"], {c["id"] for c in wk["charges"]})
        self.assertEqual(wk["spend_cents"], 2000 + 2000)
        self.assertEqual(wk["not_counted"]["count"], 1)
        self.assertGreaterEqual(ai["in_other_folders"], 2)
        self.assertGreaterEqual(wk["in_other_folders"], 2)
        after_spend = self.ok("GET", "/api/spend")
        self.assertEqual(after_spend["totals"], before_spend["totals"])
        self.assertEqual(after_spend["table"], before_spend["table"])
        self.assertEqual(self.ok("GET", "/api/home")["month"], before_home)
        lst = self.ok("GET", "/api/folders")
        self.assertEqual(set(lst), {"folders", "as_of", "month", "basis"})

        def keys(o):
            if isinstance(o, dict):
                return set(o) | {k for v in o.values() for k in keys(v)}
            if isinstance(o, list):
                return {k for v in o for k in keys(v)}
            return set()
        for payload in (lst, ai, wk):
            self.assertFalse({k for k in keys(payload) if "total" in k and k != "charges_total"}, "no folder payload carries a sum")
        self.assertEqual(sum(f["month_spend_cents"] for f in lst["folders"] if f["slug"] in ("ai", "work")), 8000)
        tx = self.ok("GET", "/api/transactions", q={"folder": "work", "limit": "500"})
        fd = self.hub.data()["folders"]
        wid = next(f["id"] for f in fd["folders"] if f["slug"] == "work")
        self.assertEqual({t["id"] for t in tx["items"]}, set(fd["membership"][wid]))
        self.assertEqual(self.ok("GET", "/api/transactions", q={"folder": "work", "month": "2030-06"})["spend_cents"], wk["spend_cents"])
        self.assertEqual(self.call("GET", "/api/transactions", q={"folder": "nope"})[0], 404)
        self.assertEqual(self.call("GET", "/api/folders/nope")[0], 404)
        self.assertEqual(self.call("GET", "/api/folders/ai", q={"month": "1999-01"})[0], 404)
        self.assertEqual(self.call("GET", "/api/folders/ai", q={"month": "June"})[0], 400)
        self.assertTrue(self.hub.data()["reconcile"]["ok"])


class Undo(FolderCase):
    def snap(self):
        return (hubdb.rows(self.hub.hub, "SELECT * FROM folders ORDER BY id"), hubdb.rows(self.hub.hub, "SELECT * FROM folder_members ORDER BY folder_id, kind, ref"))

    def undo(self, fid):
        return self.ok("POST", f"/api/feedback/{fid}/undo", {})

    def test_acceptance_5_add_archive_rename_create_reorder_undo_exactly(self):
        s0 = self.snap()
        page0 = self.page("ai")
        add = self.fb(action="add", slug="ai", kind="merchant", ref="promptly")
        self.assertEqual(add["applied"]["transactions"], 2)
        self.assertEqual(add["summary"], "Added Promptly to AI: 2 charges ($40.00)")
        self.assertNotEqual(self.snap(), s0)
        self.assertEqual(self.undo(add["id"])["undone"], True)
        self.assertEqual(self.snap(), s0)
        self.assertEqual(self.page("ai"), page0)
        arch = self.fb(action="archive", slug="ai")
        self.assertEqual([f["slug"] for f in self.ok("GET", "/api/folders")["folders"]], ["house"])
        self.assertEqual([f["slug"] for f in self.ok("GET", "/api/folders", q={"archived": "1"})["folders"]], ["ai", "house"])
        self.undo(arch["id"])
        self.assertEqual(self.snap(), s0)
        self.assertEqual([f["slug"] for f in self.ok("GET", "/api/folders")["folders"]], ["ai", "house"])
        ren = self.fb(action="rename", slug="ai", name="Robots")
        self.assertEqual(self.page("ai")["folder"]["name"], "Robots")
        self.undo(ren["id"])
        new = self.fb(action="create", name="Café & Co.")
        self.assertEqual(new["folder"]["slug"], "cafe-co")
        empty = self.page("cafe-co")
        self.assertEqual((empty["empty"], empty["typical_cents"], empty["delta_cents"], empty["folder"]["typical_cents"]), ("no-members", None, None, None))
        self.undo(new["id"])
        self.assertEqual(self.call("GET", "/api/folders/cafe-co")[0], 404)
        order = self.fb(action="reorder", slugs=["house"])
        self.assertEqual([f["slug"] for f in self.ok("GET", "/api/folders")["folders"]], ["house", "ai"])
        self.undo(order["id"])
        self.assertEqual(self.snap(), s0)
        a = self.fb(action="add", slug="ai", kind="merchant", ref="promptly")
        b = self.fb(action="add", slug="ai", kind="merchant", ref="voltforge")
        self.assertEqual(self.call("POST", f"/api/feedback/{a['id']}/undo", {})[0], 409)
        self.undo(b["id"])
        self.undo(a["id"])
        self.assertEqual(self.snap(), s0)
        changes = self.ok("GET", "/api/feedback")["items"]
        self.assertEqual(changes[0]["target"], "folder")
        self.assertEqual(changes[0]["label"], "AI")
        self.assertTrue(all(c["undone_at"] for c in changes if c["target"] == "folder"))
        refund = self.row(lambda t: t["merchant_key"] == "notewise" and t["amount_cents"] > 0)
        out = self.fb(action="add", slug="ai", kind="txn", ref=refund["transaction_id"], mode="out")
        self.assertEqual(out["summary"], "Left out of AI: Notewise, 1 charge ($5.00)")
        self.fb(action="add", slug="ai", kind="txn", ref=refund["transaction_id"], mode="in")
        self.assertEqual(hubdb.rows(self.hub.hub, "SELECT mode FROM folder_members WHERE kind='txn'"), [{"mode": "in"}])
        rm = self.fb(action="remove", slug="ai", kind="txn", ref=refund["transaction_id"])
        self.assertEqual(hubdb.rows(self.hub.hub, "SELECT * FROM folder_members WHERE kind='txn'"), [])
        self.undo(rm["id"])
        self.assertEqual(hubdb.rows(self.hub.hub, "SELECT mode FROM folder_members WHERE kind='txn'"), [{"mode": "in"}])


class Cli(FolderCase):
    def run_cli(self, *args):
        out = io.StringIO()
        env = {"MONEYHUB_BANK_DB": str(self.money), "MONEYHUB_DATA_DIR": str(self.data_dir), }
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            rc = cli.main(list(args))
        text = out.getvalue()
        try:
            return rc, json.loads(text)
        except ValueError:
            return rc, text

    def test_periods_on_fixed_dates(self):
        p = folders.parse_period
        self.assertEqual(p("last-quarter", date(2030, 6, 15)), (date(2030, 1, 1), date(2030, 3, 31)))
        self.assertEqual(p("last-quarter", date(2030, 1, 10)), (date(2029, 10, 1), date(2029, 12, 31)))
        self.assertEqual(p("last-quarter", date(2030, 4, 1)), (date(2030, 1, 1), date(2030, 3, 31)))
        self.assertEqual(p("last-quarter", date(2030, 3, 31)), (date(2029, 10, 1), date(2029, 12, 31)))
        self.assertEqual(p("this-quarter", date(2030, 6, 15)), (date(2030, 4, 1), date(2030, 6, 15)))
        self.assertEqual(p("this-month", date(2030, 6, 15)), (date(2030, 6, 1), date(2030, 6, 15)))
        self.assertEqual(p("last-month", date(2030, 1, 15)), (date(2029, 12, 1), date(2029, 12, 31)))
        self.assertEqual(p("ytd", date(2030, 6, 15)), (date(2030, 1, 1), date(2030, 6, 15)))
        self.assertEqual(p("last-year", date(2030, 6, 15)), (date(2029, 1, 1), date(2029, 12, 31)))
        self.assertEqual(p("last-90d", date(2030, 6, 15)), (date(2030, 3, 18), date(2030, 6, 15)))
        self.assertEqual(p("last-1d", date(2030, 6, 15)), (date(2030, 6, 15), date(2030, 6, 15)))
        self.assertEqual(p("2028-02", date(2030, 6, 15)), (date(2028, 2, 1), date(2028, 2, 29)))
        self.assertEqual(p("2030-Q4", date(2030, 6, 15)), (date(2030, 10, 1), date(2030, 12, 31)))
        self.assertEqual(p("2030-01-05:2030-02-10", date(2030, 6, 15)), (date(2030, 1, 5), date(2030, 2, 10)))
        for bad in ("", "lastquarter", "last-0d", "2030-13", "2030-Q5", "2030-02-30:2030-03-01", "2030-03-01:2030-02-01", "next-month", "q1"):
            with self.assertRaises(ValueError, msg=bad):
                p(bad, date(2030, 6, 15))

    def test_cli_figures_equal_the_api_and_names_are_never_guessed(self):
        self.build_ai()
        rc, r = self.run_cli("spend", "--folder", "ai", "--period", "2030-05", "--json")
        self.assertEqual(rc, 0, r)
        api = self.page("ai", "2030-05")
        self.assertEqual((r["spend_cents"], r["count"]), (api["spend_cents"], api["months"][-2]["count"]))
        self.assertEqual(r["by_month"], [{"month": "2030-05", "cents": api["spend_cents"], "count": api["months"][-2]["count"]}])
        self.assertEqual(set(r["transaction_ids"]), {c["id"] for c in api["charges"] if c["spend"]})
        self.assertTrue(r["reconcile_ok"])
        self.assertEqual(r["scope"], {"kind": "folder", "slug": "ai", "name": "AI"})
        self.assertGreater(r["recurring_monthly_cents"], 0)
        for key in ("from", "to", "by_merchant", "not_counted", "basis", "as_of"):
            self.assertIn(key, r)
        rc, r = self.run_cli("spend", "--folder", "AI", "--period", "last-quarter", "--json")
        self.assertEqual((rc, r["from"], r["to"]), (0, "2030-01-01", "2030-03-31"))
        self.assertEqual(r["spend_cents"], sum(self.page("ai", m)["spend_cents"] for m in ("2030-01", "2030-02", "2030-03")))
        rc, r = self.run_cli("spend", "--category", "utilities", "--period", "2030-05", "--json")
        self.assertEqual((rc, r["spend_cents"]), (0, self.hub.data()["ts"]["by_month"]["2030-05"]["utilities"]))
        rc, r = self.run_cli("spend", "--all", "--period", "2030-05", "--json")
        table = {row["month"]: row for row in self.ok("GET", "/api/spend")["table"]}
        self.assertEqual((rc, r["spend_cents"]), (0, table["2030-05"]["spend_cents"]))
        rc, r = self.run_cli("spend", "--all", "--period", "next-week", "--json")
        self.assertEqual(rc, 2)
        self.assertIn("last-quarter", r["grammar"])
        self.fb(action="create", name="Home office")
        self.fb(action="create", name="Home repairs")
        rc, r = self.run_cli("spend", "--folder", "home", "--period", "ytd", "--json")
        self.assertEqual(rc, 3)
        self.assertEqual(sorted(c["slug"] for c in r["candidates"]), ["home-office", "home-repairs"])
        rc, r = self.run_cli("spend", "--folder", "hous", "--period", "ytd", "--json")
        self.assertEqual((rc, [c["slug"] for c in r["candidates"]]), (3, ["house"]))
        rc, r = self.run_cli("spend", "--folder", "HOME OFFICE!", "--period", "ytd", "--json")
        self.assertEqual((rc, r["scope"]["slug"]), (0, "home-office"))
        rc, r = self.run_cli("spend", "--category", "groceries", "--period", "this-month", "--json")
        self.assertEqual((rc, r["scope"]["id"]), (0, "groceries"))
        rc, r = self.run_cli("spend", "--category", "fast", "--period", "this-month", "--json")
        self.assertEqual((rc, [c["id"] for c in r["candidates"]]), (3, ["dining.fast_food"]))
        rc, r = self.run_cli("folders", "--json")
        self.assertEqual((rc, r["folders"]), (0, self.ok("GET", "/api/folders")["folders"]))


class Household(FolderCase):
    def test_acceptance_8_a_private_folder_is_invisible_to_the_other_person(self):
        stamp = hubdb.now()
        self.hub.hub.execute("INSERT INTO people(id, label, created_at) VALUES(2, 'Person 2', ?)", (stamp,))
        for slug, name, vis in (("gifts", "Gifts", "private"), ("shared", "Shared", "household")):
            fid = self.hub.hub.execute("INSERT INTO folders(owner_id, visibility, slug, name, sort, created_at, updated_at) VALUES(2,?,?,?,9,?,?)",
                                       (vis, slug, name, stamp, stamp)).lastrowid
            self.hub.hub.execute("INSERT INTO folder_members(folder_id, kind, ref, created_at) VALUES(?, 'category', 'groceries', ?)", (fid, stamp))
        self.hub._bump()
        me = [f["slug"] for f in self.ok("GET", "/api/folders")["folders"]]
        self.assertEqual(me, ["ai", "house", "shared"])
        for path, q in (("/api/folders/gifts", {}), ("/api/transactions", {"folder": "gifts"})):
            self.assertEqual(self.call("GET", path, q=q)[0], 404)
        self.assertEqual(self.call("POST", "/api/feedback", {"target": "folder", "action": "add", "slug": "gifts", "kind": "merchant", "ref": "notewise"})[0], 404)
        self.assertEqual(self.page("shared")["folder"]["owner_id"], 2)
        self.assertEqual([f["slug"] for f in self.hub.folders_list({}, viewer=2)["folders"]], ["gifts", "shared"])
        for slug in ("ai", "house"):
            with self.assertRaises(ApiError) as e:
                self.hub.folder_page(slug, {}, viewer=2)
            self.assertEqual(e.exception.status, 404)
            with self.assertRaises(ApiError):
                self.hub.feedback_folder({"target": "folder", "action": "archive", "slug": slug}, viewer=2)
        self.assertEqual(self.hub.folder_page("gifts", {}, viewer=2)["folder"]["name"], "Gifts")
        fid = self.hub.hub.execute("INSERT INTO folders(owner_id, visibility, slug, name, created_at, updated_at) VALUES(2,'private','ai','AI',?,?)",
                                   (stamp, stamp)).lastrowid
        self.hub._bump()
        self.assertEqual(self.page("ai")["folder"]["owner_id"], 1)
        self.assertEqual(self.hub.folder_page("ai", {}, viewer=2)["folder"]["id"], fid)
        self.assertTrue(self.hub.data()["reconcile"]["ok"])


class Migration8(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        fixture.build(self.root / "money.sqlite", AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()

    def tearDown(self):
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def v7_store(self) -> Path:
        db = self.root / "live" / "hub.sqlite"
        with mock.patch.object(hubdb, "MIGRATIONS", hubdb.MIGRATIONS[:7]):
            conn = hubdb.open_hub(db)
        stamp = hubdb.now()
        conn.execute("INSERT INTO merchants(merchant_key, label, category, updated_at) VALUES('notewise', 'Notewise', 'subscriptions.tech.ai', ?)", (stamp,))
        conn.execute("INSERT INTO bills(label, due_day, amount_cents, source, created_at, updated_at) VALUES('Notewise', 2, 2000, 'list', ?, ?)", (stamp, stamp))
        conn.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, before, summary) VALUES(?, 'merchant', 'notewise', 'category', '{}', ?, 'x')",
                     (stamp, json.dumps({"entries": [{"table": "merchants", "key": "notewise", "rows": []}]})))
        conn.close()
        return db

    @staticmethod
    def dump(db: Path, skip=("people", "folders", "folder_members", "schema_migrations", "settings", "entries", "login_attempts",
                             "agent_tokens", "agent_audit", "views", "view_revisions", "intake_files", "series_rules", "pay_series")) -> dict:
        c = sqlite3.connect(db)
        try:
            names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            cols = lambda n: "id, label, due_day, amount_cents, variable, series_key, category, paid_from, source, note, active, created_at, updated_at, statement_key" if n == "bills" else "*"
            return {n: c.execute(f"SELECT {cols(n)} FROM {n} ORDER BY rowid").fetchall() for n in names if n not in skip}
        finally:
            c.close()

    def test_9_applies_to_a_copy_of_a_v7_store_and_old_code_ignores_it(self):
        live = self.v7_store()
        copy = self.root / "copy" / "hub.sqlite"
        copy.parent.mkdir(mode=0o700)
        shutil.copy2(live, copy)
        live_bytes = live.read_bytes()
        before = self.dump(copy)
        self.assertEqual(hubdb.migrate_only(copy), list(range(1, hubdb.HEAD + 1)))
        expected = {**before, "budget_stops": []}
        self.assertEqual(self.dump(copy), expected)
        c = sqlite3.connect(copy)
        self.assertEqual(c.execute("SELECT id, label FROM people").fetchall(), [(1, "Me")])
        self.assertEqual(c.execute("SELECT count(*) FROM folders").fetchone()[0], 0)
        cols = [r[1] for r in c.execute("PRAGMA table_info(folders)")]
        self.assertEqual(cols, ["id", "owner_id", "visibility", "slug", "name", "color", "sort", "archived_at", "created_at", "updated_at"])
        c.close()
        hub = Hub(Config(bank_db=self.root / "money.sqlite", data_dir=copy.parent, pin=None, no_auth=True, port=0))
        try:
            self.assertEqual([f["slug"] for f in hub.folders_list({})["folders"]], ["ai", "house"])
            self.assertTrue(hub.data()["reconcile"]["ok"])
            self.assertEqual(self.dump(copy, skip=("people", "folders", "folder_members", "schema_migrations", "settings", "entries", "taxonomy", "login_attempts",
                                                   "agent_tokens", "agent_audit", "views", "view_revisions", "intake_files", "series_rules", "pay_series")),
                             {k: v for k, v in expected.items() if k != "taxonomy"})
        finally:
            hub.close()
        self.assertEqual(hubdb.migrate_only(copy), list(range(1, hubdb.HEAD + 1)))
        self.assertEqual(live.read_bytes(), live_bytes)
        with mock.patch.object(hubdb, "MIGRATIONS", hubdb.MIGRATIONS[:7]):
            conn = hubdb.open_hub(copy)
        try:
            self.assertEqual([r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")], list(range(1, hubdb.HEAD + 1)))
            self.assertEqual(conn.execute("SELECT label FROM merchants").fetchone()[0], "Notewise")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
