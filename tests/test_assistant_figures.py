"""The assistant, `plainbook short` and custom page cards show the app's own figures, month by month.
Runs against the Python reference, or the real program when MONEYHUB_TEST_NATIVE_BIN is set."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from calendar import monthrange
from pathlib import Path

from moneyhub_oss import fixture
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from tests.native_browser_fixture import ensure_native, request, stop_native

ROOT = Path(__file__).resolve().parents[1]
AS_OF = "2030-06-15"
STAMP = AS_OF + "T06:31:00+00:00"
ACCOUNTS = [("chk", "depository", "checking", "USD"), ("sav", "depository", "savings", "USD"), ("card", "credit", "credit card", "USD"),
            ("euro", "depository", "checking", "EUR"), ("blank", "depository", "checking", None)]
SHOP = ("GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_DEPARTMENT_STORES")
FOOD = ("FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES")
CARD_PAYMENT = ("LOAN_PAYMENTS", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT")
# Every month with data also has: groceries $50, Streamflix $15.49, rent $1,000 and $2,000 of pay.
BASE = {"essentials": 5000, "subscriptions": 1549, "bills": 100000}
PAY = 200000

# (what happens, month, bank rows (id, account, day, cents out, name, bank category), the person's edits, change in spending, change in income)
CASES = [
    ("card payment", "2029-07", [("pay-out", "chk", 25, 90000, "VISA PAYMENT", CARD_PAYMENT), ("pay-in", "card", 25, -90000, "PAYMENT THANK YOU", CARD_PAYMENT)], [], {}, 0),
    ("savings move", "2029-08", [("to-sav", "chk", 26, 20000, "TO SAVINGS", ("TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER")),
                                 ("from-chk", "sav", 26, -20000, "FROM CHECKING", ("TRANSFER_IN", "TRANSFER_IN_ACCOUNT_TRANSFER"))], [], {}, 0),
    ("a refund larger than the spending", "2029-09", [("shop", "card", 3, 4000, "DEPT STORE", SHOP), ("refund", "card", 9, -11000, "DEPT STORE", SHOP)], [], {"discretionary": -7000}, 0),
    ("split charge", "2029-10", [("split", "card", 4, 10000, "BIG STORE", SHOP)],
     [("feedback", {"target": "txn", "id": "split", "action": "split", "parts": [{"category": "groceries", "amount_cents": 6000}, {"category": "transfer.own", "amount_cents": 4000}]})], {"essentials": 6000}, 0),
    ("ignored charge", "2029-11", [("ignored", "card", 4, 30000, "WORK TRIP", SHOP)], [("feedback", {"target": "txn", "id": "ignored", "action": "ignore", "scope": "this"})], {}, 0),
    ("re-filed charge", "2029-12", [("refiled", "card", 4, 8000, "CORNER SHOP", SHOP)],
     [("feedback", {"target": "txn", "id": "refiled", "action": "category", "category": "groceries", "scope": "this"})], {"essentials": 8000}, 0),
    ("hold and its posted row", "2030-01", [("hold", "card", 4, 7000, "FUEL STOP", ("TRANSPORTATION", "TRANSPORTATION_GAS")),
                                            ("posted", "card", 5, 7000, "FUEL STOP", ("TRANSPORTATION", "TRANSPORTATION_GAS"))], [], {"essentials": 7000}, 0),
    ("euro account", "2030-02", [("euro-1", "euro", 4, 9900, "BÄCKEREI", FOOD)], [], {}, 0),
    ("charge without a currency", "2030-03", [("blank-1", "blank", 4, 8800, "MYSTERY SHOP", SHOP)], [], {}, 0),
    ("cash entry", "2030-05", [], [("entries", {"text": "spent $25 groceries 5/20/2030"})], {"essentials": 2500}, 0),
    ("pay taken back", "2030-06", [("clawback", "chk", 10, 5000, "ACME PAYROLL CORRECTION", ("INCOME", "INCOME_WAGES"))], [], {}, -5000),
]
EMPTY = "2030-04"  # a month without data
# Money dated after today: listed, in no total, and the next streaming charge still belongs to its subscription.
LATER = [("later", "card", "2030-06-20", 7700, "DEPT STORE", SHOP), ("later-pay", "chk", "2030-06-22", -30000, "ACME PAYROLL", ("INCOME", "INCOME_WAGES")),
         ("later-flix", "card", "2030-07-05", 1549, "STREAMFLIX.COM", ("ENTERTAINMENT", "ENTERTAINMENT_TV_AND_MOVIES"))]


def usual(month):
    rows = [("food", "card", 2, 5000, "GREEN GROCER", FOOD), ("flix", "card", 5, 1549, "STREAMFLIX.COM", ("ENTERTAINMENT", "ENTERTAINMENT_TV_AND_MOVIES")),
            ("rent", "chk", 1, 100000, "RIVERBEND APTS", ("RENT_AND_UTILITIES", "RENT_AND_UTILITIES_RENT")), ("wage", "chk", 8, -PAY, "ACME PAYROLL", ("INCOME", "INCOME_WAGES"))]
    return [(f"{i}-{month}", *rest) for i, *rest in rows]


class AssistantFigures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF
        with sqlite3.connect(root / "bank.sqlite") as db:
            db.executescript(fixture.SCHEMA)
            db.execute("INSERT INTO items(item_id,env,token_item,institution_name,last_sync_at,last_sync_ok) VALUES('it','sandbox','x','Example Bank',?,1)", (STAMP,))
            for aid, kind, sub, cur in ACCOUNTS:
                db.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at) VALUES(?,'it',?,?,?,?)", (aid, aid, kind, sub, STAMP))
                db.execute("INSERT INTO balances(account_id,fetched_at,current_cents,available_cents,currency) VALUES(?,?,100000,100000,?)", (aid, STAMP, cur))
            currency = {a[0]: a[3] for a in ACCOUNTS}
            dated = [(tid, aid, f"{month}-{day:02d}", *rest) for _, month, rows, *_ in CASES for tid, aid, day, *rest in [*usual(month), *rows]]
            for tid, aid, day, cents, name, (primary, detailed) in dated + LATER:
                db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,pending,pending_transaction_id,category_primary,"
                           "category_detailed,updated_at) VALUES(?,?,'it',?,?,?,?,?,?,?,?,?)",
                           (tid, aid, day, cents, currency[aid], name, tid == "hold", "hold" if tid == "posted" else None, primary, detailed, STAMP))
        db.close()
        cfg = Config(bank_db=root / "bank.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0)
        cls.srv = make_server(cfg)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.native = os.environ.get("MONEYHUB_TEST_NATIVE_BIN")
        cls._native_cfg, cls._native_today, cls._native_process = cfg, AS_OF, None
        if cls.native:
            cls.srv.server_close()
            ensure_native(cls)
        else:
            threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        for _, _, _, edits, *_ in CASES:
            for path, body in edits:
                cls.api("POST", "/api/" + path, body)
        cls.api("POST", "/api/bills", {"label": "Photo Vault", "amount_cents": 2999, "kind": "subscription", "cadence": "monthly", "next_date": "2030-07-03"})
        cls.api("POST", "/api/bills", {"label": "Lawn Care", "amount_cents": 4000, "kind": "bill", "cadence": "monthly", "next_date": "2030-06-20"})
        scopes = [{"data_type": k, "mode": "read", "redaction": "full"} for k in ("transactions", "bills")] + [{"data_type": "views", "mode": m} for m in ("read", "write")]
        cls.token = cls.api("POST", "/api/agents/tokens", {"label": "Made-up", "scopes": scopes})["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.native:
            stop_native(cls)
        else:
            cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        cls.tmp.cleanup()
        os.environ.pop("MONEYHUB_TODAY", None)

    @classmethod
    def api(cls, method, path, body=None):
        status, out = request(cls, method, path, body)
        assert status < 400, (method, path, status, out)
        return out

    def ask(self, name, token=None, **args):
        req = urllib.request.Request(f"{self.base}/api/agent/v1/call/{name}", method="POST", data=json.dumps(args).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + (token or self.token)})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            self.fail(f"{name}: {e.code} {e.read().decode()}")

    def short(self, *args):
        cfg = self._native_cfg
        env = {**os.environ, "MONEYHUB_BANK_DB": str(cfg.bank_db), "MONEYHUB_DATA_DIR": str(cfg.data_dir), "MONEYHUB_TODAY": AS_OF}
        out = subprocess.run([*([self.native] if self.native else [sys.executable, "-m", "moneyhub_oss"]), "short", *args, "--json"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, f"short {args}: {out.stderr}")
        return json.loads(out.stdout)

    def same(self, said, app, **why):
        """One spending answer against the app's Spending page for the same days."""
        with self.subTest(**why):
            self.assertEqual((said["total_cents"], said["income_cents"]), (app["spend_cents"], app["income_cents"]))
            self.assertEqual({c["category"]: c["amount_cents"] for c in said["by_category"]}, {b["id"]: b["cents"] for b in app["buckets"]})
            self.assertEqual(said["transaction_count"], app["row_count"])

    def test_each_month_is_what_the_spending_page_shows(self):
        for what, month, _, _, spend, income in CASES:
            want = {k: v for k, v in {**BASE, **{k: BASE.get(k, 0) + v for k, v in spend.items()}}.items() if v}
            app = self.api("GET", f"/api/periods?kind=month&at={month}-01")
            with self.subTest(case=what, place="app"):
                self.assertEqual({b["id"]: b["cents"] for b in app["buckets"]}, want)
                self.assertEqual((app["spend_cents"], app["income_cents"]), (sum(want.values()), PAY + income))
            self.same(self.ask("spending_summary", period=month), app, case=what, place="assistant")
            self.same(self.short("spent", month), app, case=what, place="short spent")
            self.same(self.short("cats", month), app, case=what, place="short cats")

    def test_this_month_this_week_and_the_year_so_far(self):
        for kind, period, word in (("month", "this_month", "month"), ("week", None, "week"), ("year", "this_year", "this_year")):
            app = self.api("GET", f"/api/periods?kind={kind}")
            if period:
                self.same(self.ask("spending_summary", period=period), app, place="assistant", period=kind)
            self.same(self.short("spent", word), app, place="short spent", period=kind)

    def test_a_month_without_data_is_zero(self):
        app = self.api("GET", f"/api/periods?kind=month&at={EMPTY}-01")
        self.assertEqual(app["spend_cents"], 0)
        for month in (EMPTY, "2020-01"):
            said = self.ask("spending_summary", period=month)
            self.assertEqual((said["total_cents"], said["income_cents"], said["by_category"], said["observed_from"]), (0, 0, [], None))

    def test_page_cards_use_the_persons_categories(self):
        pages, cases = [], CASES[:10]  # as many as one layout holds
        for n, (_, month, *_) in enumerate(cases):
            span = {"from": month + "-01", "to": f"{month}-{monthrange(int(month[:4]), int(month[5:]))[1]}"}
            queries = {"all": {"source": "spending", "filter": span}, "food": {"source": "transactions", "filter": {**span, "category": "groceries"}},
                       "groups": {"source": "transactions", "filter": span, "group": "category"}}
            pages.append({"id": f"p{n}", "title": month, "cards": [{"id": f"{k}{n}", "title": k, "widget": "table", "query": q} for k, q in queries.items()]})
        self.ask("set_view", id="figures", layout={"version": 1, "pages": pages})
        shown = self.ask("render_view_data", id="figures")["pages"]
        self.assertEqual(shown, self.api("GET", "/api/views/figures/data")["pages"], "a person and an assistant see the same cards")
        for (what, month, *_), page in zip(cases, shown):
            with self.subTest(case=what):
                every, food, groups = (c["data"] for c in page["cards"])
                self.assertEqual(every.get("value"), self.api("GET", f"/api/periods?kind=month&at={month}-01")["spend_cents"], every)
                by_category = {}
                for r in self.api("GET", f"/api/transactions?month={month}&limit=500")["items"]:
                    if r["role"] != "superseded":
                        by_category[r["category"]] = by_category.get(r["category"], 0) + r["amount_cents"]
                self.assertEqual({g["key"]: g["value"] for g in groups["groups"]}, by_category)
                app = self.api("GET", f"/api/transactions?month={month}&category=groceries&limit=500")
                self.assertEqual((food.get("value"), food.get("count")), (app["sum_cents"], app["total"]), food)
                self.assertEqual([r["id"] for r in food["rows"]], [r["id"] for r in app["items"]])

    def test_the_charge_list_matches_activity_and_keeps_other_currencies(self):
        app = {r["id"]: r for r in self.api("GET", "/api/transactions?limit=500")["items"]}
        said = {r["id"]: r for r in self.ask("search_transactions", limit=500)["items"]}
        self.assertEqual(set(said) - set(app), {"euro-1", "blank-1"}, "an assistant still finds charges the totals leave out")
        self.assertEqual({i: (said[i]["category"], said[i]["role"], said[i]["spend"], said[i]["amount_cents"]) for i in app},
                         {i: (r["category"], r["role"], r["spend"], r["amount_cents"]) for i, r in app.items()})
        self.assertEqual([r["id"] for r in self.ask("search_transactions", query="bäckerei")["items"]], ["euro-1"])

    def test_the_summary_says_how_many_accounts_it_leaves_out(self):
        self.assertEqual(self.ask("spending_summary", period="2030-02")["accounts_left_out"], 2)
        for accounts, left_out in ((["euro"], 1), (["chk", "euro"], 1), (["chk"], 0)):
            token = self.api("POST", "/api/agents/tokens", {"label": "+".join(accounts), "scopes": [
                {"data_type": "transactions", "mode": "read", "redaction": "full", "accounts": accounts}]})["token"]
            said = self.ask("spending_summary", token, period="2030-02")
            self.assertEqual((said["accounts_left_out"], said["total_cents"]), (left_out, 100000 if "chk" in accounts else 0), accounts)

    def test_a_change_between_two_questions_shows_in_the_second(self):
        def total():
            return self.ask("spending_summary", period="2029-01")["total_cents"]

        def bank(sql, *args):
            with sqlite3.connect(self._native_cfg.bank_db) as db:
                db.execute(sql, args)
            db.close()
        self.assertEqual((total(), total()), (0, 0))
        bank("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,pending,category_primary,category_detailed,updated_at) "
             "VALUES('new','card','it','2029-01-04',7700,'USD','DEPT STORE',0,?,?,?)", *SHOP, STAMP)
        try:
            self.assertEqual((total(), total()), (7700, 7700), "a bank sync")
            self.api("POST", "/api/feedback", {"target": "txn", "id": "new", "action": "ignore", "scope": "this"})
            self.assertEqual((total(), total()), (0, 0), "the person's change")
        finally:
            bank("DELETE FROM transactions WHERE transaction_id='new'")

    def test_money_dated_after_today_is_listed_but_in_no_total(self):
        rows = {r["id"]: r for r in self.ask("search_transactions", **{"from": "2030-06-16"})["items"]}
        self.assertEqual({i: (r["role"], r["spend"]) for i, r in rows.items()}, {i: ("upcoming", False) for i, *_ in LATER})
        cards = [{"id": k, "title": k, "widget": "table", "query": {"source": k, "filter": {"from": "2030-06-01", "to": to}}}
                 for k, to in (("transactions", "2030-07-31"), ("spending", "2030-06-30"))]
        self.ask("set_view", id="later", layout={"version": 1, "pages": [{"id": "p", "title": "Later", "cards": cards}]})
        listed, spent = (c["data"] for c in self.ask("render_view_data", id="later")["pages"][0]["cards"])
        app = self.api("GET", "/api/periods?kind=month")
        self.assertEqual((listed["value"], spent["value"]), (app["income_cents"] - app["spend_cents"], app["spend_cents"]))
        self.assertFalse({r["id"] for r in listed["rows"]} & {i for i, *_ in LATER}, "a card lists what its total counts")
        self.assertEqual(self.ask("spending_summary", period="2030-07")["total_cents"], 0)

    def test_bills_and_subscriptions_are_the_bills_page(self):
        app = self.api("GET", "/api/recurring")["summary"]
        self.assertEqual((app["subs_count"], app["subs_yearly_cents"]), (2, 12 * (1549 + 2999)), "one from the bank, one added by hand")
        for place, said in (("assistant", self.ask("list_subscriptions")), ("short subs", self.short("subs"))):
            with self.subTest(place=place):
                self.assertEqual((said["count"], said["yearly_cents"], said["monthly_cents"]), (app["subs_count"], app["subs_yearly_cents"], app["subs_monthly_cents"]))
                self.assertEqual(len({frozenset(s) for s in said["subscriptions"]}), 1, "every subscription has the same fields")
        flix = [s for s in self.ask("list_subscriptions")["subscriptions"] if s["untrusted"].get("merchant_key")]
        self.assertEqual([s["next_expected"] for s in flix], ["2030-07-05"], "a charge the bank dates ahead has not paid it yet")
        self.assertEqual((self.ask("list_bills")["count"], self.ask("list_bills")["monthly_cents"]), (app["bills_total"]["count"], app["bills_total"]["monthly_cents"]))
        self.assertIn("Lawn Care", [b["untrusted"].get("label") for b in self.short("due", "30")["bills"]])


if __name__ == "__main__":
    unittest.main()
