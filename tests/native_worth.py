"""Net worth, safe to spend, alerts and sync status of the shipped program, on small made-up banks.

  tests/native_worth.py PROGRAM [--browser]     (its notifier-pure is expected beside it)
"""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

TODAY = "2030-06-15"
NOON = TODAY + "T12:00:00Z"
SCHEMA = (Path(__file__).resolve().parents[1] / "rust/crates/hub-store/src/bank-schema.sql").read_text()


class App:
    """One made-up bank file and a server on it. Balances are cents as the bank sent them; charges are positive."""
    def __init__(self, binary, today=TODAY):
        self.binary, self.today, self.n = Path(binary).resolve(), today, 0
        self.tmp = tempfile.TemporaryDirectory(prefix="native-worth-")
        root = Path(self.tmp.name)
        self.hub = root / "hub/hub.sqlite"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("MONEYHUB_", "PLAINBOOK_"))}
        self.env.update(MONEYHUB_DATA_DIR=str(root / "hub"), MONEYHUB_BANK_DB=str(root / "bank.sqlite"), MONEYHUB_NO_AUTH="1",
                        MONEYHUB_TODAY=today, MONEYHUB_NOTIFIER="webhook", MONEYHUB_NOTIFY_WEBHOOK_URL="https://fake.example/hook",
                        MONEYHUB_AGENT_RATE="10000", MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1] / "moneyhub_oss/static"))
        fd = os.open(self.env["MONEYHUB_BANK_DB"], os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with sqlite3.connect(self.env["MONEYHUB_BANK_DB"]) as db:
            db.executescript(SCHEMA)
            for table, column in (("accounts", "mask"), ("transactions", "logo_url"), ("transactions", "website"), ("balances", "observed_at")):
                if column not in [r[1] for r in db.execute(f"PRAGMA table_info({table})")]:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")

    def sql(self, query, args=()):
        with sqlite3.connect(self.env["MONEYHUB_BANK_DB"]) as db:
            return db.execute(query, args).fetchall()

    def item(self, item, env="simplefin", ok=1, at=None, error=None, name=None):
        at = at or self.today + "T12:00:00Z"
        self.sql("INSERT INTO items(item_id,env,token_item,institution_name,last_sync_at,last_sync_ok,last_error_code) VALUES(?,?,'x',?,?,?,?)",
                 (item, env, name or item, at, ok, error))
        if ok:
            self.sql("INSERT INTO sync_runs(item_id,started_at,finished_at,ok) VALUES(?,?,?,1)", (item, at, at))

    def account(self, account, kind, subtype, cents=None, item="bank", available="same", at=None, limit=None):
        self.sql("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at) VALUES(?,?,?,?,?,?)",
                 (account, item, account, kind, subtype, self.today + "T12:00:00Z"))
        if cents is not None:
            self.balance(account, cents, available, at, limit)

    def balance(self, account, cents, available="same", at=None, limit=None):
        self.sql("INSERT OR REPLACE INTO balances(account_id,fetched_at,current_cents,available_cents,limit_cents,currency) VALUES(?,?,?,?,?,'USD')",
                 (account, at or self.today + "T12:00:00Z", cents, cents if available == "same" else available, limit))

    def charge(self, account, day, cents, name, primary=None):
        self.n += 1
        self.sql("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,merchant_name,pending,category_primary,updated_at) "
                 "SELECT ?,account_id,item_id,?,?,'USD',?,?,0,?,? FROM accounts WHERE account_id=?",
                 (f"t{self.n}", day, cents, name, name, primary, day + "T12:00:00Z", account))
        return f"t{self.n}"

    def api(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"Content-Type": "application/json", "Origin": self.base})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise AssertionError(f"{method} {path}: {error.code} {error.read()[:200]}")

    def get(self, path):
        return self.api("GET", path)

    def kind(self, account, kind, subtype):
        self.api("PUT", "/api/account-classifications/" + account, {"type": kind, "subtype": subtype})

    def alerts(self):
        """Money alerts the notifier would queue now, at 18:00 UTC of the made-up day."""
        seconds = 1907776800
        reply = json.loads(subprocess.check_output([str(self.binary.with_name("notifier-pure"))], env=self.env, text=True,
                                                   input=json.dumps({"operation": "queue-only", "seconds": seconds, "offset": 0, "status": 200}) + "\n"))
        assert "error" not in reply, reply
        with sqlite3.connect(self.hub) as db:
            return sorted(k for (k,) in db.execute("SELECT kind FROM push_events WHERE key LIKE 'threshold::%'"))

    def __enter__(self):
        self.log = open(Path(self.tmp.name) / "server.log", "w")
        self.proc = subprocess.Popen([str(self.binary), "serve", "--bind", "127.0.0.1", "--port", str(self.port)],
                                     env=self.env, stdout=self.log, stderr=self.log)
        for _ in range(100):
            try:
                self.get("/api/accounts")
                return self
            except OSError:
                time.sleep(.1)
        raise AssertionError("server startup: " + Path(self.log.name).read_text())

    def __exit__(self, *_):
        self.proc.terminate()
        self.proc.wait(timeout=10)
        self.log.close()
        self.tmp.cleanup()


def eq(got, want, what):
    assert got == want, f"{what}: {got!r}, want {want!r}"


MIXED = (("checking", "depository", "checking", 300000), ("savings", "depository", "savings", 500000),
         ("card", "credit", "credit card", -120000), ("loan", "loan", "auto", -900000))


def owed_money_is_never_an_asset(binary):
    for env in ("simplefin", "file"):
        for sign in (1, -1):  # a bank that sends debt as negative, and one that sends it as positive
            app = App(binary)
            app.item("bank", env)
            for account, kind, _, cents in MIXED:
                app.account(account, None, None, cents if kind == "depository" else cents * sign)
            app.balance("card", -100000 * sign, at="2030-06-01T12:00:00Z")
            app.charge("card", "2030-06-10", 20000, "Grocer")
            app.charge("loan", "2030-06-10", -30000, "Payment received")
            with app:
                app.api("PUT", "/api/push/prefs", {"high_credit": True, "accounts": {"card": {"high_credit_cents": 100000}}})
                for account, kind, subtype, _ in MIXED:
                    app.kind(account, kind, subtype)
                page = app.get("/api/accounts")
                worth = page["net_worth"]
                eq((worth["total_cents"], worth["assets_cents"], worth["liabilities_cents"]), (-220000, 800000, 1020000), f"{env} net worth")
                assert worth["complete"], worth
                rows = {a["account_id"]: a for a in page["accounts"]}
                eq([rows[k]["current_cents"] for k in ("card", "loan")], [120000, 900000], f"{env} owed")
                eq([rows[k]["history"][-10]["cents"] for k in ("card", "loan")], [100000, 930000], f"{env} owed before the charge and the payment")
                eq(app.get("/api/home")["net_worth"]["total_cents"], -220000, f"{env} Home")
                eq(app.alerts(), ["high_credit"], f"{env} card alert")
    app = App(binary)  # Plaid defines its sign: a negative card is money the bank owes you
    app.item("bank", "production")
    app.account("checking", "depository", "checking", 300000)
    app.account("card", "credit", "credit card", -2000)
    app.account("loan", "loan", "auto", 900000)
    app.charge("loan", "2030-06-10", -30000, "Payment received")
    with app:
        page = app.get("/api/accounts")
        eq(page["net_worth"]["total_cents"], 300000 + 2000 - 900000, "Plaid net worth")
        eq({a["account_id"]: a["history"][0]["cents"] for a in page["accounts"]}["loan"], 870000, "Plaid loan line")


def values_that_move_without_a_transaction_are_no_mismatch(binary):
    def check(app):
        app.get("/api/home")
        return app.get("/api/meta")["checks_ok"]
    app = App(binary)
    app.item("bank", "production")
    app.account("checking", "depository", "checking", 100000)
    app.account("brokerage", "investment", "brokerage", 5050000)
    app.account("mortgage", "loan", "mortgage", 900000)
    app.balance("brokerage", 5100000, at="2030-06-01T12:00:00Z")
    app.balance("mortgage", 930000, at="2030-06-01T12:00:00Z")
    app.charge("mortgage", "2030-06-10", -45000, "Payment")
    with app:
        eq(check(app), True, "a brokerage and a mortgage")
        app.balance("checking", 50000, at="2030-06-01T12:00:00Z")
        eq(check(app), False, "checking that does not add up")
    app = App(binary)
    app.item("bank")
    app.account("card", None, None, -120000)
    app.balance("card", -100000, at="2030-06-01T12:00:00Z")
    app.charge("card", "2030-06-10", 20000, "Grocer")
    with app:
        app.kind("card", "credit", "credit card")
        eq(check(app), True, "a SimpleFIN card and its history")
        app.balance("card", -90000, at="2030-06-01T12:00:00Z")
        eq(check(app), False, "a SimpleFIN card that does not add up")


def each_alert_looks_only_at_its_own_accounts(binary):
    alerts = ["budget", "budget", "low_balance", "safe"]
    def fired(change):
        app = App(binary)
        app.item("bank", "production")
        app.account("checking", "depository", "checking", 1500)
        app.charge("checking", "2030-06-10", 20000, "Diner", "FOOD_AND_DRINK")
        change(app)
        with app:
            app.api("PUT", "/api/push/prefs", {"bill": False, "recap": False, "unusual": False, "low_balance": True, "safe": True, "safe_cents": 10000,
                                               "budget": True, "accounts": {"checking": {"low_balance_cents": 5000}}})
            category = app.get("/api/transactions?limit=1")["items"][0]["category"]
            app.api("PUT", "/api/plan", {"category": category, "month_from": "2030-06", "amount_cents": 10000})
            return app.alerts()
    def euros(app):
        app.account("euro", "depository", "savings", 1000)
        app.sql("UPDATE balances SET currency='EUR' WHERE account_id='euro'")
    old = "2030-02-01T12:00:00Z"
    for what, change, want in (
        ("every figure given", lambda app: None, alerts),
        ("no available figure", lambda app: app.sql("UPDATE balances SET available_cents=NULL"), alerts),
        ("a closed card", lambda app: app.account("closed", "credit", "credit card", 0, at=old), alerts),
        ("a closed checking account", lambda app: app.account("closed", "depository", "checking", 0, at=old), alerts),
        ("a euro savings account", euros, alerts),
        ("an old checking balance", lambda app: app.account("other", "depository", "checking", 100, at=old), ["budget", "budget", "low_balance"]),
        ("an account of unknown type", lambda app: app.account("other", None, None, 100), ["low_balance"]),
        ("a failed sync, the balance still fresh", lambda app: app.sql("UPDATE items SET last_sync_ok=0"), ["low_balance"]),
        ("only old balances", lambda app: app.sql("UPDATE balances SET fetched_at=?", (old,)), []),
    ):
        eq(fired(change), want, "alerts with " + what)


def two_banks(binary):
    app = App(binary)
    app.item("one", "production", name="Bank One")
    app.item("two", "production", ok=0, at="2030-05-10T12:00:00Z", error="ITEM_LOGIN_REQUIRED", name="Bank Two")
    app.account("checking", "depository", "checking", 100000, item="one")
    app.account("savings", "depository", "savings", 100000, item="two", at="2030-05-10T12:00:00Z")
    return app


def a_failing_bank_behind_a_later_one_is_named(binary):
    with two_banks(binary) as app:
        meta = app.get("/api/meta")
        eq((meta["sync_ok"], meta.get("failing_banks")), (True, ["Bank Two"]), "last sync fine, and failing banks")


def the_suggested_emergency_fund_is_the_largest_savings_account(binary):
    app = App(binary)
    app.item("bank")
    app.account("a closed one", "depository", "savings", 0)
    app.account("b no balance", "depository", "savings")
    app.account("rainy day", "depository", "savings", 500000)
    with app:
        fund = app.get("/api/goals")[0]
        eq((fund["account_id"], fund["current_cents"]), ("rainy day", 500000), "suggested fund")


def snapshot(app, day, total, accounts=(), excluded=()):
    worth = {"total_cents": total, "excluded_account_ids": list(excluded), "exclusions": [{"account_id": a, "reasons": ["balance_unavailable"]} for a in excluded]}
    value = {"net_worth": worth, "assets": [], "debts": [], "accounts": [{"account_id": a, "name": a, "type": k, "current_cents": c} for a, k, c in accounts]}
    with sqlite3.connect(app.hub) as db:
        db.execute("INSERT INTO valuation_snapshots(recorded_at,date,valuation) VALUES(?,?,?)", (day + "T12:00:00Z", day, json.dumps(value)))


def worth_card(app, page, period="1m"):
    page.goto(app.base + "/#/networth?period=" + period)
    page.reload(wait_until="networkidle")
    return page.locator(".nw-hero").inner_text()


def home_shows_which_bank_fails(binary, page):
    with two_banks(binary) as app:
        page.goto(app.base + "/#/home", wait_until="networkidle")
        pill = page.locator("#asof").evaluate("e => e.outerHTML")
        text = page.locator('[data-k="sync"]').inner_text()
        assert "Up to date" not in pill and "Bank Two needs attention" in text, f"sync line {text!r}, pill {pill!r}"


def paused_alerts_are_named_only_when_they_are(binary, page):
    app = App(binary)
    app.item("bank", "production")
    app.account("checking", "depository", "checking", 1500, available=None)
    app.account("closed", "credit", "credit card", 0, at="2030-02-01T12:00:00Z")
    def sheet():
        page.goto(app.base + "/#/home")
        page.reload(wait_until="networkidle")
        page.locator('[data-sheet="settings"]').first.click()
        page.locator('[data-sheet="alerts"]').click()
        page.locator('[data-alert-kind="safe"]').wait_for(state="attached")
        return page.locator("#sheet-root").inner_text()
    with app:
        app.api("PUT", "/api/push/prefs", {"low_balance": True, "safe": True, "budget": True, "accounts": {"checking": {"low_balance_cents": 5000}}})
        assert "Alerts paused" not in sheet(), "alerts that work are called paused"
        app.sql("UPDATE accounts SET type=NULL WHERE account_id='closed'")
        text = sheet()
        assert "Alerts paused" in text and "Plan limits, Safe to spend" in text and "Low balance, Plan" not in text, text[:300]


def home_lists_the_balances_of_the_last_sync(binary, page):
    with two_banks(binary) as app:
        page.goto(app.base + "/#/home", wait_until="networkidle")
        app.balance("checking", 77700, at=TODAY + "T13:00:00Z")
        page.evaluate("location.hash = '#/transactions'")
        page.wait_for_load_state("networkidle")
        page.evaluate("location.hash = '#/home'")
        page.locator('[data-k="balance"]', has_text="777").wait_for(timeout=15000)
        cash = page.locator('[data-k="net-cash"]').inner_text()
        assert "777" in cash, f"tile 777, net cash {cash!r}"


def net_worth_ranges_reach_the_month_end(binary, page):
    app = App(binary, "2030-12-31")
    app.item("bank", "production")
    app.account("checking", "depository", "checking", 1000000)
    with app:
        for month, day, total in ((9, 30, 700000), (10, 31, 800000), (11, 30, 900000)):
            snapshot(app, f"2030-{month:02}-{day}", total)
        got = {period: worth_card(app, page, period) for period in ("1m", "3m")}
        assert "since Nov 30" in got["1m"] and "since Sep 30" in got["3m"], f"net worth on Dec 31: {got}"


def net_worth_compares_only_the_same_accounts(binary, page):
    app = App(binary)
    app.item("bank")
    app.account("checking", "depository", "checking", 300000)
    app.account("brokerage", "investment", "brokerage", 2500000)
    app.account("card", "credit", "credit card", -120000)
    with app:
        snapshot(app, "2030-06-01", 300000 - 120000, excluded=["brokerage"])
        snapshot(app, "2030-06-02", 300000 + 2500000 + 120000, accounts=[("card", "credit", -120000)])
        text = worth_card(app, page)
        assert "since" not in text and "not compared" in text, f"saved totals that cannot be compared: {text!r}"
        snapshot(app, "2030-06-05", 2600000)
        text = worth_card(app, page)
        assert "$800" in text and "since Jun 5" in text, f"the first one that can be: {text!r}"
    with App(binary) as app:
        app.item("bank")
        app.account("checking", "depository", "checking", 300000)
        app.account("new", None, None, 5000)
        snapshot(app, "2030-06-01", 200000, accounts=[("checking", "depository", 200000)])
        text = worth_card(app, page)
        assert "$1,000" in text and "since Jun 1" in text and "not compared" not in text, f"an account that came later was not left out: {text!r}"


SCREENS = [home_shows_which_bank_fails, paused_alerts_are_named_only_when_they_are, home_lists_the_balances_of_the_last_sync,
           net_worth_ranges_reach_the_month_end, net_worth_compares_only_the_same_accounts]
CASES = [owed_money_is_never_an_asset, values_that_move_without_a_transaction_are_no_mismatch,
         each_alert_looks_only_at_its_own_accounts, a_failing_bank_behind_a_later_one_is_named,
         the_suggested_emergency_fund_is_the_largest_savings_account]


def on_screen(case):
    """The case in a browser of its own, also failing on a script error."""
    def run(binary):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser, errors = p.chromium.launch(), []
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            try:
                case(binary, page)
            finally:
                browser.close()
            assert not errors, errors
    run.__name__ = case.__name__
    return run


def main(binary, browser=False):
    failed = 0
    for case in CASES + [on_screen(c) for c in SCREENS] * browser:
        try:
            case(binary)
            print("ok  ", case.__name__, flush=True)
        except Exception as error:
            failed += 1
            print("FAIL", case.__name__, "-", repr(error)[:400], flush=True)
    return failed


if __name__ == "__main__":
    sys.exit(1 if main(sys.argv[1], "--browser" in sys.argv) else 0)
