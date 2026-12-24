"""What a person's answers, splits and category moves do to the totals. The same checks run on the Python reference
and, with MONEYHUB_TEST_NATIVE_BIN set, on the Rust program."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from moneyhub_oss.agents import scopes
from moneyhub_oss.agents.query import Query
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.sources.store import Store
from moneyhub_oss.views import queries

NATIVE = os.environ.get("MONEYHUB_TEST_NATIVE_BIN")
TODAY = "2030-06-15"
CODES = {"dining": ("FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT"), "groceries": ("FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"),
         "coffee": ("FOOD_AND_DRINK", "FOOD_AND_DRINK_COFFEE"), "shop": ("GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES"),
         "rent": ("RENT_AND_UTILITIES", "RENT_AND_UTILITIES_RENT"), "pay": ("INCOME", "INCOME_WAGES"), None: (None, None),
         "in": ("TRANSFER_IN", "TRANSFER_IN_ACCOUNT_TRANSFER"), "out": ("TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER")}


class App:
    """One checking account at a made-up bank, opened by the program under test."""

    def __init__(self, root: Path, binary: str | None = NATIVE):
        self.root, self.binary, self.hub, self.proc, self.n = root, binary, None, None, 0
        store = Store(root, "bank.sqlite")
        store.upsert_item("i1", "sandbox", "x", None, "Bank One", None, None, None)
        store.upsert_accounts("i1", [{"account_id": "chk", "name": "Checking", "type": "depository", "subtype": "checking",
                                      "balances": {"current": 3000, "available": 3000, "iso_currency_code": "USD"}}], TODAY + "T12:00:00+00:00")
        store.close()

    def bank(self, sql: str, args=()) -> None:
        self.stop()
        with sqlite3.connect(self.root / "bank.sqlite") as db:
            db.execute(sql, args)
        db.close()

    def charge(self, day: str, cents: int, name: str, kind: str | None = None, tid: str | None = None, pending: int = 0, hold: str | None = None) -> str:
        """`cents` as the person sees it: below zero is money out."""
        self.n += 1
        tid = tid or f"t{self.n}"
        self.bank("INSERT INTO transactions(transaction_id, account_id, item_id, date, amount_cents, currency, name, merchant_name, pending, "
                  "pending_transaction_id, category_primary, category_detailed, updated_at) VALUES(?,'chk','i1',?,?,'USD',?,?,?,?,?,?,?)",
                  (tid, day, -cents, name, name, pending, hold, *CODES[kind], day + "T12:00:00Z"))
        return tid

    def start(self) -> None:
        if not self.binary:
            self.hub = Hub(Config(bank_db=self.root / "bank.sqlite", data_dir=self.root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0))
            return
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env.update(MONEYHUB_DATA_DIR=str(self.root / "hub"), MONEYHUB_BANK_DB=str(self.root / "bank.sqlite"), MONEYHUB_NO_AUTH="1",
                   MONEYHUB_TODAY=TODAY, MONEYHUB_NOTIFIER="none", MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1] / "moneyhub_oss/static"))
        self.proc = subprocess.Popen([self.binary, "serve", "--bind", "127.0.0.1", "--port", str(port)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                self.http("GET", "/api/accounts", None)
                return
            except OSError:
                time.sleep(.1)
        raise AssertionError("the program did not start")

    def stop(self) -> None:
        if self.hub:
            self.hub.close()
        if self.proc:
            self.proc.terminate()
            self.proc.wait(10)
        self.hub = self.proc = None

    def http(self, method: str, path: str, body: dict | None, token: str | None = None) -> tuple[int, object]:
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"Content-Type": "application/json", "Origin": self.base,
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def api(self, method: str, path: str, body: dict | None = None, want: int = 200, token: str | None = None):
        if not (self.hub or self.proc):
            self.start()
        if self.proc:
            code, got = self.http(method, path, body, token)
        else:
            at, _, q = path.partition("?")
            code, got = self.hub.handle(method, urllib.parse.unquote(at), dict(urllib.parse.parse_qsl(q)), body)
        if code // 100 != want // 100:
            raise AssertionError(f"{method} {path}: {code} {got}")
        return got

    def answer(self, tid: str, category: str, **more) -> dict:
        return self.api("POST", "/api/feedback", {"target": "txn", "id": tid, "action": "category", "category": category, **more})

    def rows(self) -> dict[str, str]:
        return {t["id"]: t["category"] for t in self.api("GET", "/api/transactions")["items"]}

    def month(self) -> tuple[int, int]:
        """Spending and income this month, in cents. Home and Spending must agree."""
        now = self.api("GET", "/api/spend")["table"][-1]
        home = self.api("GET", "/api/home")["month"]["spent_cents"]
        assert home == now["spend_cents"], (home, now)
        return now["spend_cents"], now["income_cents"]


class SpendingCase(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {"MONEYHUB_TODAY": TODAY})
        patch.start()
        self.addCleanup(patch.stop)
        self.app = self.fresh()

    def fresh(self) -> App:
        tmp = tempfile.TemporaryDirectory(prefix="spending-")
        self.addCleanup(tmp.cleanup)
        app = App(Path(tmp.name))
        self.addCleanup(app.stop)
        return app


class AnswersKeepTheirDirection(SpendingCase):
    def test_money_received_never_lowers_spending_when_a_payment_is_refiled(self):
        app = self.app
        paid = app.charge("2030-06-02", -5000, "Venmo", "out")
        got = app.charge("2030-06-03", 60000, "Venmo", "in")
        app.charge("2030-06-04", -3000, "Dinner Place", "dining")
        self.assertEqual(app.month(), (3000, 0))
        r = app.answer(paid, "dining")
        self.assertEqual(app.month(), (8000, 0))
        self.assertEqual((app.rows()[paid], r["applied"]["transactions"], r["applied"]["cents"]), ("dining", 1, 5000))
        self.assertTrue(r["summary"].startswith("Applied to 1 past charge ($50.00)"), r["summary"])
        # The person can still file the money that came in, on its own.
        app.answer(got, "income.other")
        self.assertEqual(app.month(), (8000, 60000))

    def test_a_shop_that_also_pays_you_keeps_both_figures(self):
        app = self.app
        sold = app.charge("2030-06-02", -4000, "Corner Books", "shop")
        wages = app.charge("2030-06-03", 90000, "Corner Books", "pay")
        app.answer(sold, "fun")
        self.assertEqual(app.month(), (4000, 90000))
        app.answer(sold, "personal.gifts", scope="this")
        # The merchant page asks about the shop as a whole. "Wages" is about the money that comes in.
        app.api("PATCH", "/api/merchants/corner%20books", {"category": app.rows()[wages]})
        self.assertEqual(app.month(), (4000, 90000))

    def test_a_refund_follows_its_purchase(self):
        app = self.app
        for kind in (None, "shop"):
            bought = app.charge("2030-06-02", -5000, f"Shopx {kind}", kind)
            back = app.charge("2030-06-05", 2000, f"Shopx {kind}", kind)
            r = app.answer(bought, "fun")
            self.assertEqual((app.rows()[back], r["applied"]["transactions"], app.month()[0]), ("fun", 2, 3000), kind)
            app.bank("DELETE FROM transactions")

    def test_an_answer_about_a_payer_that_only_pays_you_is_kept(self):
        app = self.app
        app.charge("2030-06-04", -10000, "Clinic", "shop")
        app.charge("2030-06-05", 6000, "Health Fund", "pay")
        app.api("POST", "/api/feedback", {"target": "merchant", "id": "health fund", "action": "category", "category": "fun"})
        self.assertEqual(app.month(), (4000, 0))


class ChargesThatPost(SpendingCase):
    """The bank drops the pending row and posts the same charge under a new id."""

    def held(self, amount=-10000, keep=False) -> str:
        app = self.app
        app.charge("2030-06-13", -10000, "Target", "shop", tid="hold", pending=1)
        app.api("POST", "/api/feedback", {"target": "txn", "id": "hold", "action": "split", "parts": self.PARTS})
        app.api("POST", "/api/feedback", {"target": "folder", "action": "create", "name": "Trip"})
        app.api("POST", "/api/feedback", {"target": "folder", "action": "add", "slug": "trip", "kind": "txn", "ref": "hold"})
        if not keep:
            app.bank("DELETE FROM transactions WHERE transaction_id='hold'")
        return app.charge("2030-06-14", amount, "Target", "shop", tid="post", hold="hold")

    PARTS = [{"category": "groceries", "amount_cents": 6000}, {"category": "dining", "amount_cents": 4000}]

    def folder(self) -> int:
        return next(f for f in self.app.api("GET", "/api/folders")["folders"] if f["slug"] == "trip")["month_spend_cents"]

    def feedback(self, **body) -> dict:
        return self.app.api("POST", "/api/feedback", body)

    def test_a_split_and_a_folder_stay_with_the_charge(self):
        app = self.app
        self.held()
        self.assertEqual(app.rows(), {"post~1": "groceries", "post~2": "dining"})
        self.assertEqual((self.folder(), app.month()[0]), (10000, 10000))
        self.assertEqual(app.api("GET", "/api/transactions/post")["split"]["total_cents"], -10000)
        undone = self.feedback(target="txn", id="post", action="unsplit")
        self.assertEqual(list(app.rows()), ["post"])
        app.api("POST", f"/api/feedback/{undone['id']}/undo")
        self.assertEqual(app.rows(), {"post~1": "groceries", "post~2": "dining"})
        self.feedback(target="folder", action="remove", slug="trip", kind="txn", ref="post")
        self.assertEqual(self.folder(), 0)

    def test_what_is_done_on_the_posted_charge_wins(self):
        app = self.app
        self.held()
        self.feedback(target="txn", id="post", action="split", parts=[{**p, "category": "fun"} for p in self.PARTS])
        self.assertEqual(app.rows(), {"post~1": "fun", "post~2": "fun"})
        self.feedback(target="folder", action="add", slug="trip", kind="txn", ref="post", mode="out")
        self.assertEqual(self.folder(), 0)

    def test_an_answer_on_the_posted_charge_wins_over_an_old_split(self):
        """0.1.1 dropped the split when the charge posted, so people sorted the posted charge again."""
        self.held()
        with contextlib.closing(sqlite3.connect(self.app.root / "hub" / "hub.sqlite")) as db, db:
            db.execute("INSERT INTO txn_overrides(transaction_id,category,updated_at) VALUES('post','household','2030-06-14T12:00:00Z')")
        self.assertEqual(self.app.rows(), {"post": "household"})

    def test_a_split_that_no_longer_adds_up_is_left_off(self):
        self.held(-11500)
        self.assertEqual(list(self.app.rows()), ["post"])
        self.assertEqual((self.folder(), self.app.month()[0]), (11500, 11500))


class SplitsWithARefundPart(SpendingCase):
    """A charge of $100.00: groceries $120.00 less a $20.00 coupon."""
    PARTS = [{"category": "groceries", "amount_cents": 12000}, {"category": "dining", "amount_cents": -2000}]

    def split(self, tid: str, parts: list[dict], want: int = 200) -> dict:
        return self.app.api("POST", "/api/feedback", {"target": "txn", "id": tid, "action": "split", "parts": parts}, want=want)

    def test_every_total_counts_the_refund_part(self):
        app = self.app
        app.charge("2030-05-10", -9000, "Corner Mart", "groceries")
        app.charge("2030-06-09", -5000, "Dinner Place", "dining")
        tid = app.charge("2030-06-10", -10000, "Corner Mart", "groceries", tid="mart")
        app.charge("2030-06-12", -3000, "Corner Mart", "groceries")
        for category in ("groceries", "dining"):
            app.api("PUT", "/api/plan", {"category": category, "amount_cents": 50000})
        self.split(tid, self.PARTS)
        self.assertEqual({t["id"]: t["amount_cents"] for t in app.api("GET", "/api/transactions?q=Corner")["items"] if t["id"].startswith("mart")},
                         {"mart~1": -12000, "mart~2": 2000})
        self.assertEqual(app.month(), (18000, 0))
        self.assertEqual({r["category"]: r["spent_cents"] for r in app.api("GET", "/api/plan")["rows"]}, {"groceries": 15000, "dining": 3000})
        for category, cents in (("groceries", 15000), ("dining", 3000)):
            self.assertEqual(app.api("GET", f"/api/category/{category}")["monthly"][-1]["cents"], cents)
        period = app.api("GET", "/api/periods?kind=month")
        self.assertEqual((period["spend_cents"], [(f["count"], f["total_cents"]) for f in period["frequent"]]), (18000, [(2, 13000)]))
        self.assertEqual(app.api("GET", "/api/merchant/corner%20mart")["stats"]["all_time_cents"], 22000)
        split = app.api("GET", "/api/transactions/mart")["split"]
        self.assertEqual((split["total_cents"], sum(p["amount_cents"] for p in split["parts"])), (-10000, -10000))
        checks = app.api("GET", "/api/spend")["reconcile"]["checks"]
        self.assertTrue(next(c for c in checks if c["id"] == "splits")["ok"])

    @unittest.skipUnless(NATIVE, "needs the shipped program")
    def test_the_csv_and_the_assistant_count_the_refund_part(self):
        app = self.app
        self.split(app.charge("2030-06-10", -10000, "Corner Mart", "groceries", tid="mart"), self.PARTS)
        with urllib.request.urlopen(app.base + "/api/transactions.csv") as r:
            table = list(csv.DictReader(io.StringIO(r.read().decode("utf-8-sig"))))
        self.assertEqual({t["id"]: int(t["amount_cents"]) for t in table}, {"mart~1": -12000, "mart~2": 2000})
        token = app.api("POST", "/api/agents/tokens", {"label": "t", "scopes": [
            {"data_type": "transactions", "mode": "read", "redaction": "full"}]})["token"]
        said = app.api("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": "spending_summary", "arguments": {}}}, token=token)
        said = json.loads(said["result"]["content"][0]["text"])["result"]
        self.assertEqual((said["total_cents"], [c["amount_cents"] for c in said["by_category"]]), (10000, [12000, -2000]))

    def test_the_parts_still_add_up_exactly_and_none_is_zero(self):
        app = self.app
        tid = app.charge("2030-06-10", -10000, "Corner Mart", "groceries")
        for amounts in ((12000, -1999), (12000, 2000), (-12000, 2000), (10000, 0)):
            self.split(tid, [{"category": c, "amount_cents": a} for c, a in zip(("groceries", "dining"), amounts)], want=400)
        self.assertEqual(app.rows(), {tid: "groceries"})

    def test_a_refund_can_hold_a_charge(self):
        app = self.app
        app.charge("2030-06-01", -20000, "Corner Mart", "groceries")
        self.split(app.charge("2030-06-10", 5000, "Corner Mart", "groceries"),
                   [{"category": "groceries", "amount_cents": 6000}, {"category": "fees", "amount_cents": -1000}])
        self.assertEqual(app.month(), (15000, 0))


class PlansAndGroups(SpendingCase):
    def plan(self, category: str, month: str, cents: int, rollover: int = 1) -> None:
        self.app.api("PUT", "/api/plan", {"category": category, "month_from": month, "amount_cents": cents, "rollover": rollover})

    def planned(self, month: str) -> dict[str, tuple[int, bool]]:
        return {r["category"]: (r["planned_cents"], r["rollover"]) for r in self.app.api("GET", f"/api/plan?month={month}")["rows"]}

    def test_merging_two_categories_adds_their_plans(self):
        app = self.app
        app.charge("2030-06-02", -5000, "Diner", "dining")
        self.plan("groceries", "2030-01", 50000)
        self.plan("dining", "2030-03", 10000)
        app.api("DELETE", "/api/plan/groceries?month=2030-05")
        self.plan("groceries", "2030-06", 60000, 0)
        self.plan("dining.coffee", "2030-06", 2000)
        app.api("PATCH", "/api/taxonomy/dining", {"merge_into": "groceries"})
        want = {"02": 50000, "03": 60000, "04": 60000, "05": 10000, "06": 72000, "09": 72000}
        self.assertEqual({m: self.planned("2030-" + m) for m in want}, {m: {"groceries": (c, m < "06")} for m, c in want.items()})

    def test_merging_keeps_a_plan_that_was_stopped_stopped(self):
        app = self.app
        app.charge("2030-06-02", -5000, "Diner", "dining")
        self.plan("groceries", "2030-01", 50000)
        self.plan("dining", "2030-01", 10000)
        for category in ("dining", "groceries"):
            app.api("DELETE", f"/api/plan/{category}?month=2030-04")
        app.api("PATCH", "/api/taxonomy/dining", {"merge_into": "groceries"})
        self.assertEqual((self.planned("2030-03"), self.planned("2030-04")), ({"groceries": (60000, True)}, {}))

    def suggested(self) -> dict[str, int]:
        return {r["category"]: r["amount_cents"] for r in self.app.api("GET", "/api/plan")["suggested"]}

    def test_a_first_plan_counts_only_the_months_there_are(self):
        app = self.app
        app.charge("2030-05-02", -120000, "Landlord", "rent")
        app.charge("2030-05-20", -30000, "Grocer", "groceries")
        self.assertEqual(self.suggested(), {"rent": 120000, "groceries": 30000})
        # Ninety days of history: March starts late, so April and May set the plan.
        app.charge("2030-03-17", -9000, "Grocer", "groceries")
        app.charge("2030-04-02", -120000, "Landlord", "rent")
        self.assertEqual(self.suggested(), {"rent": 120000, "groceries": 15000})
        app.charge("2030-03-02", -120000, "Landlord", "rent")
        app.charge("2029-08-02", -5000, "Grocer", "groceries")
        self.assertEqual(self.suggested(), {"rent": 120000, "groceries": 13000})
        app.api("POST", "/api/plan/suggest", {})
        self.assertEqual({c: v[0] for c, v in self.planned("2030-06").items()}, {"rent": 120000, "groceries": 13000})

    def test_a_group_moved_under_transfers_leaves_every_total(self):
        app = self.app
        app.charge("2030-06-02", -5000, "Diner", "dining")
        app.charge("2030-06-03", -2000, "Kiosk", None)
        self.assertEqual(app.month()[0], 7000)
        self.assertEqual(app.api("PATCH", "/api/taxonomy/discretionary", {"label": "Extras", "parent_id": "transfer"})["role"], None)
        self.assertEqual((app.month()[0], app.api("GET", "/api/plan")["spent_all_cents"], app.api("GET", "/api/transactions")["spend_cents"]), (2000, 2000, 2000))

    def test_a_subcategory_whose_months_cancel_out_still_shows(self):
        app = self.app
        app.charge("2030-06-02", -5000, "Diner", "dining")
        app.charge("2030-06-04", -700, "Cafe", "coffee")
        app.charge("2030-05-04", 700, "Cafe", "coffee")
        got = app.api("GET", "/api/category/dining?month=2030-06")
        self.assertEqual({k["id"]: k["month_cents"] for k in got["kids"]}, {"dining.restaurants": 5000, "dining.coffee": 700})

    def card(self, **query) -> dict:
        """One card of a custom page, asked the way the program asks it."""
        app, query = self.app, {"source": "spending", **query}
        if not app.binary:
            app.api("GET", "/api/home")
            return queries.run(Query(app.hub, scopes.Grant.of(scopes.Scope("transactions", "read"))), query)
        page = {"id": "p", "title": "P", "cards": [{"id": "c", "title": "C", "widget": "stat", "query": query}]}
        kinds = [("transactions", "read", "full"), ("views", "write", "full")]
        token = app.api("POST", "/api/agents/tokens", {"label": "t", "scopes": [dict(zip(("data_type", "mode", "redaction"), k)) for k in kinds]})["token"]
        app.api("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "set_view", "arguments": {"id": "money", "layout": {"version": 1, "pages": [page]}}}}, token=token)
        return app.api("GET", "/api/views/money/data")["pages"][0]["cards"][0]["data"]

    def test_a_spending_card_on_a_subcategory_shows_its_spending(self):
        app = self.app
        app.charge("2030-06-02", -5000, "Diner", "dining")
        app.charge("2030-06-04", -700, "Cafe", "coffee")
        app.charge("2030-06-05", 200, "Cafe", "coffee")
        month = {"from": "2030-06-01", "to": "2030-06-30"}
        self.assertEqual([self.card(filter={"category": c, **month})["value"] for c in ("dining.coffee", "dining", "groceries")], [500, 5500, 0])
        self.assertEqual(self.card(filter={"category": "dining.coffee"}, metric="count")["value"], 2)

    def test_a_subcategory_card_uses_the_persons_category(self):
        app = self.app
        diner = app.charge("2030-06-02", -5000, "Diner", "dining")
        app.charge("2030-06-04", -700, "Cafe", "coffee")
        app.answer(diner, "groceries", scope="this")
        month = {"from": "2030-06-01", "to": "2030-06-30"}
        self.assertEqual([self.card(filter={"category": c, **month})["value"] for c in ("dining", "groceries")], [700, 5000])


if __name__ == "__main__":
    unittest.main()
