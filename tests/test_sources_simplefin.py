
import base64
import http.server
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from moneyhub_oss import api, hubdb, secretstore, syncer
from moneyhub_oss.config import Config
from moneyhub_oss.sources import crypto, net, simplefin, store as bankstore

KEY = crypto.TokenCipher.generate_key()
USER, PASSWORD = "demo", "synthetic-bridge-password"
DEMO_TOKEN = ("aHR0cHM6Ly9icmlkZ2Uuc2ltcGxlZmluLm9yZy9zaW1wbGVmaW4vY2xhaW0vZGVtbw==")
DAY = int(datetime(2025, 9, 1, tzinfo=timezone.utc).timestamp())
NOTICE = "Requested date range exceeds recommended range of 45 days. In the future, this may be capped."
AGAIN = "The next sync tries again. Everything else is saved."
CONNECTIONS = [{
    "conn_id": "conn_1", "name": "Demo Bank", "org_id": "org_1", "org_name": "Demo Bank",
    "org_url": "https://demo.invalid/",
    "accounts": [{"id": "acct_1", "name": "Checking", "currency": "USD", "balance": "1200.00",
                  "available-balance": "1100.00", "balance-date": DAY,
                  "transactions": [
                      {"id": "t1", "posted": DAY, "amount": "-25.40", "description": "Bean Cafe",
                       "transacted_at": DAY, "pending": False},
                      {"id": "t2", "posted": 0, "amount": "1500.00", "description": "Payroll",
                       "transacted_at": DAY, "pending": True}]}]}]


class FakeBridge:
    def __init__(self):
        self.claims = 0
        self.access = None
        self.gets = []
        self.errlist = []
        self.fail_get = False
        self.connections = CONNECTIONS
        self.paths = ("/bridge/demo/accounts",)
        self.missing = 0  # how many bytes of an answer never come

    def start(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                raw = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw) + fake.missing))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if self.path != "/simplefin/claim/demo":
                    return self._send(404, "{}")
                fake.claims += 1
                port = self.server.server_address[1]
                fake.access = f"http://{USER}:{PASSWORD}@127.0.0.1:{port}/bridge/demo"
                self._send(200, fake.access + "\n", "text/plain")

            def do_GET(self):
                fake.gets.append(self.path)
                if fake.fail_get:
                    return self._send(500, "{}")
                want = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
                if self.headers.get("Authorization") != want:
                    return self._send(401, "{}")
                if not self.path.startswith(fake.paths):
                    return self._send(404, "{}")
                self._send(*fake.answer(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)))

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def answer(self, query):
        return 200, json.dumps({"errlist": self.errlist, "connections": self.connections})

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class RuleBridge(FakeBridge):
    """A bridge that keeps the published rules: dates in Unix seconds, the end not included, 90 days at most.
    Over 45 days it adds a notice, or refuses when `refuses` is set; people have reported both."""

    def __init__(self):
        super().__init__()
        self.accounts, self.quiet, self.asked, self.fail_after, self.version_one = {}, set(), [], None, False
        self.leaves_out_empty, self.names, self.old_errors, self.bank = False, {}, [], "Bank {}".format
        self.refuses, self.advice, self.cut_after = False, None, None

    def access_url(self, path):
        self.paths = ("/bridge/demo/accounts", f"/{path}/accounts")
        return f"{self.url.replace('//', f'//{USER}:{PASSWORD}@')}/{path}"

    def answer(self, query):
        first, last = query.get("start-date", [""])[0], query.get("end-date", [""])[0]
        self.asked.append((first, last))
        self.missing = 100 if self.cut_after is not None and len(self.asked) > self.cut_after else 0
        if self.fail_after is not None and len(self.asked) > self.fail_after:
            return 500, "{}"
        if not first.isdigit() or not last.isdigit() or not 0 < int(last) - int(first) <= 90 * 86400:
            return 400, json.dumps({"errlist": [{"code": "gen.api", "msg": "bad dates"}], "accounts": []})
        long = int(last) - int(first) > 45 * 86400
        if long and self.refuses:
            return 200, json.dumps({"errlist": [{"code": "gen.api", "msg": NOTICE}], "errors": [NOTICE], "accounts": []})
        advice = self.advice or ([{"code": "gen.api", "msg": NOTICE}] if long else [])
        accounts = []
        for (conn, ident), txns in self.accounts.items():
            account = {"id": ident, "conn_id": conn, "name": self.names.get(ident, ident), "currency": "USD", "balance": self.balance,
                       "balance-date": self.balance_date}
            found = [t for t in txns if int(first) <= (t["posted"] or t.get("transacted_at") or time.time()) < int(last)]
            if ident not in self.quiet and (found or not self.leaves_out_empty):
                account["transactions"] = found
            accounts.append(account)
        conns = [{"conn_id": c, "name": self.bank(c)} for c in sorted({c for c, _ in self.accounts})]
        errlist, old = [*advice, *self.errlist], [*(e["msg"] for e in advice), *self.old_errors]
        errors = {"errors": [e["msg"] for e in errlist]} if self.version_one else {"errlist": errlist, "errors": old}
        return 200, json.dumps({**errors, "connections": conns, "accounts": accounts})

    def days(self):
        """The dates each request asked for since the last call, newest first."""
        asked, self.asked = self.asked, []
        return [tuple(datetime.fromtimestamp(int(v), timezone.utc).date() for v in pair) for pair in asked]


class SimpleFinCase(unittest.TestCase):
    Bridge = FakeBridge

    def setUp(self):
        self.bridge = self.Bridge().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = Config(bank_db=self.root / "bank" / bankstore.DB_NAME, data_dir=self.root / "data",
                          pin=None, no_auth=True)
        self.token = base64.urlsafe_b64encode(f"{self.bridge.url}/simplefin/claim/demo".encode()).decode().rstrip("=")
        self.env = mock.patch.dict(os.environ, {crypto.KEY_NAME: KEY, net.LOOPBACK_TEST_FLAG: "1",
                                                simplefin.SETUP_NAME: self.token,
                                                "HOME": self.tmp.name})
        self.env.start()
        os.environ.pop(simplefin.ACCESS_NAME, None)

    def tearDown(self):
        self.env.stop()
        self.bridge.stop()
        self.tmp.cleanup()

    def rows(self, sql, args=()):
        st = bankstore.Store(self.root / "bank", name=bankstore.DB_NAME)
        try:
            return st.db.execute(sql, args).fetchall()
        finally:
            st.close()

    def sync(self):
        return simplefin.SimpleFinSource().sync(self.cfg)

    def another_day(self):
        self.rows("DELETE FROM simplefin_requests")

    def later(self, hours):
        """Time goes by for the request counter."""
        self.rows("UPDATE simplefin_requests SET at=at-?", (int(hours * 3600),))


class ClaimOnce(SimpleFinCase):
    def test_the_demo_token_decodes_to_the_bridge_claim_url(self):
        self.assertEqual(simplefin.decode_token(DEMO_TOKEN),
                         "https://bridge.simplefin.org/simplefin/claim/demo")

    def test_a_setup_token_is_claimed_and_the_access_url_is_encrypted(self):
        out = self.sync()
        self.assertEqual(out, {"added": 2, "modified": 0, "removed": 0})
        self.assertEqual(self.bridge.claims, 1)
        row = self.rows("SELECT item_id, env, token_item, institution_name, last_sync_ok, cursor FROM items")[0]
        self.assertEqual((row[1], row[3], row[4]), ("simplefin", "Demo Bank", 1))
        self.assertEqual(row[0], simplefin.item_id_for(self.bridge.access))
        self.assertTrue(row[2].startswith(crypto.PREFIX))
        self.assertEqual(crypto.TokenCipher(KEY).decrypt(row[2]), self.bridge.access)
        self.assertNotIn(PASSWORD, (self.root / "bank" / bankstore.DB_NAME).read_text(errors="replace"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM accounts")[0][0], 1)
        bal = self.rows("SELECT current_cents, available_cents, currency FROM balances")[0]
        self.assertEqual(bal, (120000, 110000, "USD"))

    def test_amounts_are_flipped_to_outflow_and_pending_is_flagged(self):
        self.sync()
        got = {r[0].split(":")[1]: r for r in self.rows(
            "SELECT transaction_id, amount_cents, pending, date, name, currency FROM transactions")}
        self.assertEqual(got["t1"][1:], (2540, 0, date(2025, 9, 1).isoformat(), "Bean Cafe", "USD"))
        self.assertEqual(got["t2"][1:3], (-150000, 1))

    def test_the_second_run_uses_the_stored_url_and_an_old_hold_does_not_widen_it_for_ever(self):
        self.assertEqual(self.sync()["added"], 2)
        os.environ.pop(simplefin.SETUP_NAME, None)
        self.assertEqual(self.sync(), {"added": 0, "modified": 0, "removed": 0})
        self.assertEqual(self.bridge.claims, 1)
        # The bank still lists a hold from 2025. It asks for a second 44 days, 88 in all, and no further.
        for _ in range(4):
            self.another_day()
            self.sync()
        before = len(self.bridge.gets)
        self.assertEqual(self.sync(), {"added": 0, "modified": 0, "removed": 0})
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=87)
        self.assertEqual(len(self.bridge.gets) - before, 2)
        self.assertIn(f"start-date={int(start.timestamp())}&", self.bridge.gets[-1])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 2)

    def test_the_url_never_reaches_a_run_or_the_bridge_error(self):
        self.sync()
        run = self.rows("SELECT error_code, added FROM sync_runs")[0]
        self.assertEqual(run, (None, 2))
        self.assertNotIn(PASSWORD, json.dumps([tuple(r) for r in self.rows("SELECT * FROM sync_runs")]))

    def test_incomplete_first_read_does_not_shorten_history(self):
        with mock.patch.object(net, "simplefin_get", return_value={}):
            with self.assertRaises(simplefin.SourceError):
                self.sync()
        self.assertEqual(self.rows("SELECT cursor, bank_last_success, last_sync_ok FROM items"), [(None, None, 0)])
        self.assertEqual(self.rows("SELECT ok FROM sync_runs"), [(0,)])
        self.assertEqual(self.sync()["added"], 2)
        self.assertEqual(self.bridge.claims, 1)
        with mock.patch.object(net, "simplefin_get", return_value={"connections": []}):
            self.assertEqual(self.sync()["removed"], 0)

    def test_a_list_left_out_is_an_empty_list(self):
        account = {"id": "a", "name": "Checking", "currency": "USD", "balance-date": DAY, "balance": "10"}
        pending = {"id": "p", "posted": 0, "pending": True, "amount": "-4.00"}
        self.bridge.connections = [{"accounts": [dict(account, transactions=[pending])]}]
        self.assertEqual(self.sync()["added"], 1)
        account = dict(account, balance="20")
        for payload in [{"accounts": [account], "errors": []},
                        {"connections": [{"conn_id": "1"}], "accounts": [account]},
                        {"connections": [{"accounts": [account]}]}]:
            with self.subTest(payload=payload), mock.patch.object(net, "simplefin_get", return_value=payload):
                self.assertEqual(self.sync()["removed"], 1, "the hold was cancelled")
                self.assertEqual(self.rows("SELECT max(current_cents) FROM balances"), [(2000,)])
            self.assertEqual(self.sync()["added"], 1)
        with mock.patch.object(net, "simplefin_get", return_value={"accounts": [dict(account, transactions=None)]}):
            with self.assertRaises(simplefin.SourceError):
                self.sync()
        self.assertEqual(self.rows("SELECT count(*) FROM transactions"), [(1,)])

    def test_incomplete_read_keeps_pending_balance_cursor_and_success(self):
        row = {"id": "p", "posted": 0, "pending": True, "amount": "-4.00",
               "transacted_at": int(datetime.now(timezone.utc).timestamp())}
        account = {"id": "a", "balance": "10", "currency": "USD", "transactions": [row]}
        self.bridge.connections = [{"accounts": [account]}]
        self.sync()
        self.rows("UPDATE items SET bank_last_success='before'")
        before = self.rows("SELECT cursor,bank_last_success FROM items")
        missing = {"id": "a", "balance": "20", "currency": "USD"}
        for bad in [{}, {"connections": [{}]}, {"connections": [{"accounts": [missing]}]},
                    {"connections": [{"accounts": [dict(missing, transactions=[dict(row, amount="")])]}]},
                    {"connections": [{"accounts": [dict(account, balance="bad")]}]}]:
            with self.subTest(bad=bad), mock.patch.object(net, "simplefin_get", return_value=bad):
                with self.assertRaises(simplefin.SourceError):
                    self.sync()
                self.assertEqual(self.rows("SELECT cursor,bank_last_success FROM items"), before)
                self.assertEqual(self.rows("SELECT last_sync_ok FROM items"), [(0,)])
                self.assertEqual(self.rows("SELECT amount_cents,pending FROM transactions"), [(400, 1)])
                self.assertEqual(self.rows("SELECT current_cents FROM balances"), [(1000,)])
        account["transactions"] = []
        self.assertEqual(self.sync()["removed"], 1)
        self.assertEqual(self.rows("SELECT last_sync_ok FROM items"), [(1,)])

    def test_an_error_with_no_accounts_keeps_the_last_success_and_records_the_failure(self):
        self.sync()
        self.rows("UPDATE items SET bank_last_success='2025-01-01T00:00:00+00:00', bank_last_failure=NULL")
        self.bridge.errlist, self.bridge.connections = [{"code": "gen.auth", "msg": "Sign in to SimpleFIN"}], []
        with self.assertRaisesRegex(simplefin.SourceError, "Sign in to SimpleFIN"):
            self.sync()
        success, failure = self.rows("SELECT bank_last_success, bank_last_failure FROM items")[0]
        self.assertEqual(success, "2025-01-01T00:00:00+00:00")
        self.assertIsNotNone(failure)
        self.assertEqual(self.rows("SELECT ok, error_code FROM sync_runs ORDER BY id"), [(1, None), (0, "SIMPLEFIN_ERROR")])
        self.assertEqual(self.rows("SELECT count(*) FROM transactions"), [(2,)])

    def test_a_pending_row_that_posts_under_a_new_id_is_not_double_counted(self):
        today = int(datetime.now(timezone.utc).timestamp())
        pending = {"id": "p1", "posted": 0, "amount": "-10.00", "description": "Pending",
                   "transacted_at": today, "pending": True}
        posted = {"id": "p1P", "posted": today, "amount": "-10.00", "description": "Posted",
                  "transacted_at": today, "pending": False}

        def connections(txns):
            return [{"conn_id": "c1", "name": "Demo", "org_name": "Demo",
                     "accounts": [{"id": "acct_1", "name": "Checking", "currency": "USD", "balance": "10.00",
                                   "available-balance": "10.00", "balance-date": today, "transactions": txns}]}]

        self.bridge.connections = connections([pending])
        self.assertEqual(self.sync()["added"], 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions WHERE pending=1")[0][0], 1)
        self.bridge.connections = connections([posted])
        out = self.sync()
        self.assertEqual((out["added"], out["removed"]), (1, 1))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions WHERE pending=1")[0][0], 0)

    def test_vanished_pending_rows_are_pruned_only_on_accounts_in_the_payload(self):
        today = int(datetime.now(timezone.utc).timestamp())

        def pending(ident):
            return {"id": ident, "posted": 0, "amount": "-10.00", "description": "Pending",
                    "transacted_at": today, "pending": True}

        def connections(accounts):
            return [{"conn_id": "c1", "name": "Demo", "org_name": "Demo", "accounts": accounts}]

        def account(ident, txns):
            return {"id": ident, "name": ident, "currency": "USD", "balance": "10.00",
                    "available-balance": "10.00", "balance-date": today, "transactions": txns}

        self.bridge.connections = connections([account("acct_1", [pending("p1")]),
                                               account("acct_2", [pending("p2")])])
        self.assertEqual(self.sync()["added"], 2)
        self.bridge.connections = connections([account("acct_1", [])])
        out = self.sync()
        self.assertEqual(out["removed"], 1)
        self.assertEqual([r[0] for r in self.rows("SELECT transaction_id FROM transactions ORDER BY transaction_id")],
                         ["acct_2:p2"])

    def test_a_failed_get_after_the_claim_keeps_the_access_url(self):
        self.bridge.fail_get = True
        with self.assertRaises(net.NetError):
            self.sync()
        row = self.rows("SELECT item_id, token_item FROM items")[0]
        self.assertEqual(row[0], simplefin.item_id_for(self.bridge.access))
        self.assertTrue(row[1].startswith(crypto.PREFIX))
        self.assertEqual(crypto.TokenCipher(KEY).decrypt(row[1]), self.bridge.access)
        self.bridge.fail_get = False
        os.environ.pop(simplefin.SETUP_NAME, None)
        self.assertEqual(self.sync(), {"added": 2, "modified": 0, "removed": 0})
        self.assertEqual(self.bridge.claims, 1)

    def test_a_missing_bank_key_stops_before_anything_is_stored(self):
        os.environ.pop(crypto.KEY_NAME, None)
        with self.assertRaises(crypto.TokenKeyMissing):
            self.sync()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM items")[0][0], 0)


def day(ago):
    """Noon UTC, `ago` days back, as SimpleFIN sends it."""
    now = datetime.now(timezone.utc)
    return int(now.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()) - ago * 86400


def day_text(ago):
    return datetime.fromtimestamp(day(ago), timezone.utc).date().isoformat()


def charge(ident, ago, amount="-10.00", pending=False):
    return {"id": ident, "posted": 0 if pending else day(ago), "transacted_at": day(ago), "amount": amount,
            "description": ident, "pending": pending}


@contextmanager
def clock(zone):
    """The person's time zone, for both programs."""
    with mock.patch.dict(os.environ, {"TZ": zone}):
        time.tzset()
        yield
    time.tzset()


def evening():
    """A time zone where it is still yesterday, just before midnight."""
    return clock(f"EVE{datetime.now(timezone.utc).hour + 1}")


def early():
    """The first second of the UTC day: yesterday evening west of it."""
    return day(0) - 12 * 3600 + 1


class RealRules(SimpleFinCase):
    """What a person sees when the bridge follows the published rules."""
    Bridge = RuleBridge

    def setUp(self):
        super().setUp()
        self.today = datetime.now(timezone.utc).date()
        self.bridge.balance, self.bridge.balance_date = "100.00", day(0)
        self.one, self.two = [charge("new", 0), charge("spring", 200), charge("old", 720)], [charge("b", 1)]
        self.bridge.accounts = {("1", "one"): self.one, ("2", "two"): self.two}

    def names(self):
        return sorted(r[0] for r in self.rows("SELECT name FROM transactions"))

    def tearDown(self):
        spans = self.bridge.days()
        super().tearDown()
        self.assertTrue(all(0 < (end - start).days <= 44 for start, end in spans), spans)

    def fill(self):
        """The first sync and the next ones, until two years are there."""
        for _ in range(5):
            self.sync()
            self.another_day()

    def test_the_first_syncs_get_two_years_newest_first_in_allowed_steps(self):
        self.assertEqual(self.sync()["added"], 3)
        self.assertEqual(self.names(), ["b", "new", "spring"], "more than a year comes at once")
        asked = self.bridge.days()
        self.assertEqual((asked[0], len(asked)), ((self.today - timedelta(days=43), self.today + timedelta(days=1)), 9))
        for _ in range(2):
            self.sync()
            asked += self.bridge.days()[1:]
            self.later(24)
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])
        self.assertEqual((len(asked), asked[-1][0]), (17, self.today - timedelta(days=730)))
        self.assertTrue(all((end - start).days <= 44 for start, end in asked))
        self.assertTrue(all(newer[0] == older[1] for newer, older in zip(asked, asked[1:])))
        for _ in range(3):
            self.assertEqual(self.sync(), {"added": 0, "modified": 0, "removed": 0})
            self.assertEqual(self.bridge.days(), [(self.today - timedelta(days=7), self.today + timedelta(days=1))])

    def test_an_evening_charge_gets_the_day_it_is_here_and_keeps_it(self):
        self.one[:] = [{**charge("fuel", 0), "posted": early(), "transacted_at": early()},
                       {**charge("market", 0, pending=True), "transacted_at": early()}, {**charge("supper", 0), "transacted_at": early()}]
        diner = charge("diner", 0, pending=True)
        del diner["transacted_at"]
        self.one.append(diner)

        def days():
            return dict(self.rows("SELECT name, min(date, coalesce(authorized_date, date)) FROM transactions WHERE account_id='one'"))
        here = dict.fromkeys(("diner", "fuel", "market", "supper"), day_text(1))
        with evening():
            self.sync()
            self.assertEqual(days(), here)
        # Saved with the UTC day, as before: the next sync corrects the same rows.
        self.rows("UPDATE transactions SET date=?, authorized_date=NULL WHERE account_id='one'", (day_text(0),))
        with evening():
            self.assertEqual((self.sync()["added"], days()), (0, here))
        # The next morning, still west of UTC, they stay where they are.
        with clock("DAY1"):
            self.assertEqual((self.sync()["added"], days()), (0, here))

    def test_a_day_the_bank_stamps_on_the_hour_stays_that_day(self):
        # Midnight UTC, midnight in New York, noon: each seen on an evening west of there.
        hours = {f"at{hour}": day(0) + (hour - 12) * 3600 for hour in (0, 4, 5, 12)}
        self.one[:] = [{**charge(name, 0), "posted": at, "transacted_at": at} for name, at in hours.items()]
        self.one.append({**charge("held", 0, pending=True), "transacted_at": hours["at0"]})

        def days():
            return self.rows("SELECT DISTINCT date, authorized_date FROM transactions WHERE account_id='one'")
        with evening():
            self.sync()
            self.assertEqual(days(), [(day_text(0), day_text(0))])
        # A row saved a day early by a test build gets its day back.
        self.rows("UPDATE transactions SET date=?, authorized_date=? WHERE account_id='one'", (day_text(1), day_text(1)))
        with clock("DAY1"):
            self.sync()
        self.assertEqual(days(), [(day_text(0), day_text(0))])

    def test_a_day_of_purchase_that_comes_later_does_not_make_a_charge_new(self):
        self.sync()
        self.rows("UPDATE transactions SET authorized_date=NULL, updated_at='2020-01-01T00:00:00+00:00'")
        self.two[0]["amount"] = "-11.00"
        self.sync()
        self.assertEqual(self.rows("SELECT name, authorized_date, updated_at < '2021' FROM transactions WHERE name IN ('b', 'new') ORDER BY 1"),
                         [("b", day_text(1), 0), ("new", day_text(0), 1)])

    def test_the_notice_about_long_ranges_is_not_an_error(self):
        self.one += [charge("tip", 1, "-30.00", pending=True), charge("cancelled", 1, "-250.00", pending=True)]
        for advice in ([{"code": "gen.api", "msg": NOTICE}], [{"code": "gen.", "msg": NOTICE}], [{"msg": NOTICE.upper()}],
                       [{"code": "gen.range", "msg": "The date range is longer than the recommended 45 days."}],
                       [{"code": "gen.api", "msg": "start-date is more than 45 days before end-date; this may be capped"}]):
            for version_one in (False, True):
                with self.subTest(advice, version_one=version_one):
                    self.rows("DELETE FROM transactions"), self.rows("DELETE FROM accounts"), self.another_day()
                    self.bridge.advice, self.bridge.version_one = advice, version_one
                    self.assertNotIn("note", self.sync())
                    self.assertNotIn("note", self.sync())
                    self.assertEqual(self.names(), ["b", "cancelled", "new", "spring", "tip"])
                    self.assertEqual(self.rows("SELECT item_error_code FROM items"), [(None,)])
                    with mock.patch.dict(self.bridge.accounts, {("1", "one"): [charge("posted", 0, "-36.00"), *self.one[:3]]}):
                        self.assertEqual(self.sync()["removed"], 2)
        # A real error beside it still counts, and for its own account only.
        self.bridge.advice, self.bridge.version_one = [{"code": "gen.api", "msg": NOTICE}], False
        self.sync()
        self.bridge.errlist = [{"code": "act.missingdata", "account_id": "one", "msg": "Incomplete"}]
        self.one[:], self.two[:] = [], [charge("tea", 0)]
        self.assertEqual(self.sync()["note"], "SimpleFIN: one: Incomplete. " + AGAIN)
        self.assertEqual(self.rows("SELECT count(*) FROM transactions WHERE pending=1"), [(2,)])
        self.assertIn("tea", self.names())

    def test_a_date_range_the_bank_did_cut_or_refuse_is_an_error(self):
        self.one.append(charge("hold", 30, pending=True))
        self.sync()
        with mock.patch.dict(self.bridge.accounts, {("1", "one"): []}):
            for text in ("Requested date range exceeds the limit of 30 days and was capped.", "Date range missing for this bank"):
                self.bridge.advice = [{"code": "gen.api", "msg": text}]
                self.assertIn("note", self.sync())
                self.assertIn("hold", self.names())
        refused = {"errlist": [{"code": "gen.api", "msg": NOTICE}], "errors": [NOTICE], "accounts": []}
        with mock.patch.object(self.bridge, "answer", lambda query: (200, json.dumps(refused))):
            with self.assertRaisesRegex(Exception, "Your saved data is unchanged"):
                self.sync()
        self.assertIn("hold", self.names())

    def test_a_bank_that_refuses_long_ranges_gets_short_ones_only(self):
        self.bridge.refuses = True
        self.one.append(charge("old hold", 70, "-80.00", pending=True))
        self.fill()
        # A hold of 70 days, 100 days away, and another address: each used to ask for up to 89 days.
        self.one.remove(self.one[-1])
        self.assertEqual(self.sync()["removed"], 1)
        self.rows("UPDATE accounts SET listed_to=date('now','-100 days')")
        self.one.append(charge("away", 80))
        self.assertEqual(self.sync(), {"added": 1, "modified": 0, "removed": 0})
        self.assertEqual(self.names(), ["away", "b", "new", "old", "spring"])
        self.bridge.days()
        self.sync()
        self.assertEqual(len(self.bridge.days()), 1, "the days before are not read again")

    def test_one_bank_that_needs_a_sign_in_does_not_stop_the_others(self):
        self.fill()
        self.bridge.days()
        self.one.append(charge("coffee", 0)), self.two.append(charge("tea", 0))
        self.bridge.balance, self.bridge.quiet = "250.00", {"two"}
        self.bridge.errlist = [{"code": "con.auth", "conn_id": "2", "msg": "Sign in\nagain\u202e"}]
        self.bridge.balance_date = day(3)
        out = self.sync()
        self.assertEqual((out["added"], out["note"]), (1, "SimpleFIN: Bank 2: Sign in again. Sign in to the bank on SimpleFIN's site, "
                                                       "then sync again. Everything else is saved."))
        self.assertIn("coffee", self.names())
        balances = dict(self.rows("SELECT account_id, current_cents FROM balances ORDER BY fetched_at, rowid"))
        self.assertEqual(balances, {"one": 25000, "two": 10000}, "a bank that can't sign in keeps its last good balance")
        self.assertEqual(self.rows("SELECT item_error_code, last_sync_ok FROM items"), [("SIMPLEFIN_BANK_ERROR", 1)])
        self.assertEqual(len(self.bridge.days()), 1)
        # Fixed at the bank: nothing it held back is lost and the notice clears.
        self.bridge.errlist, self.bridge.quiet = [], set()
        self.assertEqual(self.sync(), {"added": 1, "modified": 0, "removed": 0})
        self.assertEqual(self.rows("SELECT item_error_code FROM items"), [(None,)])

    def test_one_account_that_cannot_be_read_does_not_stop_the_others(self):
        self.two.append(charge("held", 2, "-7.00", pending=True))
        self.sync()
        good, before = self.bridge.answer, self.rows("SELECT * FROM transactions WHERE account_id='two' ORDER BY 1")

        def spoil(change):
            def answer(query):
                status, body = good(query)
                body = json.loads(body)
                change(next(a for a in body["accounts"] if a["id"] == "two"), body)
                return status, json.dumps(body)
            return mock.patch.object(self.bridge, "answer", answer)

        cases = {"no id": lambda a, body: a.pop("id"), "not an account": lambda a, body: body["accounts"].__setitem__(1, None),
                 "bad balance": lambda a, body: a.update(balance="n/a"), "bad list": lambda a, body: a.update(transactions=None),
                 "bad row": lambda a, body: a["transactions"].append({"id": "x", "posted": day(0), "amount": ""}),
                 "sent twice": lambda a, body: body["accounts"].append(a)}
        self.bridge.balance = "50.00"
        for n, (name, change) in enumerate(cases.items()):
            with self.subTest(name), spoil(change):
                self.one.append(charge(f"coffee {n}", 0))
                out = self.sync()
                self.assertEqual((out["added"], out["removed"]), (1, 0))
                who = "One account" if name == "not an account" else "two"
                self.assertEqual(out["note"], f"SimpleFIN: {who}: incomplete data was left out. " + AGAIN)
                self.assertEqual(self.rows("SELECT * FROM transactions WHERE account_id='two' ORDER BY 1"), before)
                self.assertEqual(self.rows("SELECT DISTINCT current_cents FROM balances WHERE account_id='two'"), [(10000,)])
                self.assertEqual(self.rows("SELECT item_error_code, last_sync_ok FROM items"), [("SIMPLEFIN_BANK_ERROR", 1)])
        # The bank says why itself: its own words are enough.
        self.bridge.errlist = [{"code": "act.failed", "account_id": "two", "msg": "No balance today"}]
        with spoil(cases["bad balance"]):
            self.assertEqual(self.sync()["note"], "SimpleFIN: two: No balance today. " + AGAIN)
        self.bridge.errlist = []
        self.two.append(charge("tea", 0))
        self.assertEqual(self.sync(), {"added": 1, "modified": 0, "removed": 0})
        self.assertEqual(self.rows("SELECT item_error_code FROM items"), [(None,)])

    def test_a_bad_row_in_old_history_keeps_the_newer_days(self):
        self.two.append({"id": "bad", "posted": day(300), "amount": "", "description": "bad"})
        self.assertIn("two: incomplete data was left out", self.sync()["note"])
        self.assertEqual(self.names(), ["b", "new", "spring"])
        for _ in range(4):
            self.another_day()
            self.bridge.days()
            self.assertIn("two: incomplete data was left out", self.sync()["note"])
            self.assertLessEqual(len(self.bridge.days()), 5)
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])
        self.two.pop()
        self.two.append(charge("two old", 700))
        for _ in range(5):
            self.another_day()
            self.sync()
        self.assertIn("two old", self.names())

    def test_a_general_error_saves_what_came_and_asks_again_for_the_rest(self):
        self.bridge.version_one, self.bridge.errlist = True, [{"msg": "The bridge is slow today"}]
        for _ in range(2):
            self.assertIn("The bridge is slow today", self.sync()["note"])
            self.assertEqual(self.names(), ["b", "new"])
            self.assertEqual(len(self.bridge.days()), 1)
        self.bridge.errlist = []
        self.fill()
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])

    def test_a_sentence_that_names_one_bank_holds_back_only_that_one(self):
        self.bridge.old_errors = ["Connection to Bank 2 may need attention"]
        self.assertIn("SimpleFIN: Connection to Bank 2 may need attention.", self.sync()["note"])
        self.assertEqual(self.names(), ["b", "new", "spring"])
        self.two.append(charge("b late", 200))
        self.bridge.old_errors = []
        self.another_day()
        self.fill()
        self.assertEqual(self.names(), ["b", "b late", "new", "old", "spring"])

    def test_a_sentence_that_may_be_about_any_bank_holds_back_all(self):
        said = "Connection to {} may need attention".format
        for one, two, text in (("Bank", "Bank 2", said("Bank 2")), ("Bank", "My bank", said("Bank")), ("Bank", "Bank", said("Bank")),
                               ("Bank 1", "Bank 2", "Bank 1 and Bank 2 are slow"), ("Ally", "Bank 2", "Really slow today, Allys too"),
                               ("One", "Bank 2", "One or more connections may need attention"),
                               ("Bank 1", "Bank 2", "The bridge is slow today")):
            with self.subTest(one=one, two=two, text=text):
                self.bridge.bank = {"1": one, "2": two}.get
                self.bridge.old_errors = [text]
                self.assertIn(text, self.sync()["note"])
                self.assertEqual(len(self.bridge.days()), 1)

    def test_an_answer_cut_off_in_the_middle_keeps_the_newer_days(self):
        self.bridge.cut_after = 1
        said = "SimpleFIN sent an answer that can't be read. Try again later."
        self.assertEqual(self.sync()["note"], said + " Newer days are saved.")
        self.assertEqual(self.names(), ["b", "new"])
        self.bridge.cut_after = 0
        for self.bridge.fail_after in (None, 0):
            with self.assertRaises((net.NetError, simplefin.SourceError)) as caught:
                self.sync()
            self.assertIn(said, str(caught.exception))
        self.bridge.cut_after = self.bridge.fail_after = None
        self.another_day()
        self.fill()
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])

    def test_a_hold_older_than_a_week_is_counted_once_when_it_posts(self):
        self.one[:] = [charge("hold", 30, "-80.00", pending=True)]
        self.sync()
        self.one[:] = [charge("posted", 0, "-80.00")]
        self.assertEqual(self.sync()["removed"], 1)
        self.assertEqual(self.names(), ["b", "posted"])

    def test_a_hold_that_posts_while_the_bank_reports_an_error_is_counted_once(self):
        self.one[:] = [charge("hold", 2, "-80.00", pending=True), charge("other hold", 2, "-9.00", pending=True)]
        self.sync()
        self.one[:] = [charge("posted", 0, "-80.00")]
        self.bridge.errlist = [{"code": "act.missingdata", "account_id": "one", "msg": "Incomplete"}]
        self.assertEqual(self.sync()["removed"], 1)
        self.assertEqual(self.names(), ["b", "other hold", "posted"], "a hold the bank may only have left out stays")

    def test_a_long_gap_is_filled_a_few_requests_at_a_time(self):
        self.fill()
        self.bridge.days()
        self.rows("UPDATE accounts SET listed_from=date(listed_from,'-400 days'), listed_to=date('now','-300 days')")
        self.sync()
        self.assertEqual(len(self.bridge.days()), 5)
        for _ in range(3):
            self.another_day()
            self.sync()
        self.bridge.days()
        self.sync()
        self.assertEqual(len(self.bridge.days()), 1)

    def test_a_bank_that_leaves_out_empty_lists_is_read_once_and_its_cancelled_hold_goes(self):
        self.bridge.leaves_out_empty = True
        self.one[:] = [charge("hold", 2, "-80.00", pending=True), charge("old", 720)]
        self.two[:] = []
        self.fill()
        self.assertEqual(self.names(), ["hold", "old"])
        self.bridge.days()
        self.one.pop(0)
        self.assertEqual(self.sync(), {"added": 0, "modified": 0, "removed": 1})
        self.assertEqual(len(self.bridge.days()), 1, "old days are read once")
        # The bank had nothing for this account at first; now it has all of it.
        self.two[:] = [charge("two new", 1), charge("two old", 700)]
        self.fill()
        self.assertEqual(self.names(), ["old", "two new", "two old"])

    def test_a_new_address_for_the_same_accounts_settles_after_one_sync(self):
        self.one[:] = [charge("hold", 2, "-80.00", pending=True)]
        with mock.patch.dict(os.environ, {simplefin.ACCESS_NAME: self.bridge.access_url("one")}):
            self.fill()
        self.bridge.days()
        self.one[:] = [charge("posted", 0, "-80.00")]
        with mock.patch.dict(os.environ, {simplefin.ACCESS_NAME: self.bridge.access_url("two")}):
            for _ in range(4):
                self.sync()
                self.assertEqual(len(self.bridge.days()), 1)
        self.assertEqual(self.names(), ["b", "posted"])
        self.assertEqual(self.rows("SELECT count(*), count(DISTINCT a.item_id) FROM items JOIN accounts a USING(item_id)"), [(2, 1)])
        self.assertEqual(self.rows("SELECT count(*) FROM items"), [(1,)], "the old address is not kept as a bank of its own")

    def test_no_day_gets_more_than_24_requests_whatever_the_clock_says(self):
        self.sync()
        for n in range(60):
            # The clock was days or years ahead or behind, or right, at the sync before.
            self.rows("UPDATE simplefin_requests SET at=at+? WHERE id=(SELECT max(id) FROM simplefin_requests)", ([864000, 0, -864000][n % 3],))
            self.rows("UPDATE accounts SET listed_to='2099-01-01'")
            try:
                self.sync()
            except Exception as exc:
                self.assertIn("SimpleFIN's 24 requests a day", str(exc))
        self.assertEqual(len(self.bridge.days()), 24)
        self.assertIn("SIMPLEFIN_LIMIT", str(self.rows("SELECT error_code FROM sync_runs ORDER BY id DESC LIMIT 1")))
        # The clock jumped, so nobody can tell what is left: one request a day at least, and a true message.
        with self.assertRaisesRegex(Exception, "clock"):
            self.sync()
        self.later(24)
        self.sync()
        self.assertEqual(len(self.bridge.days()), 1)
        with self.assertRaisesRegex(Exception, "clock"):
            self.sync()

    def test_a_right_clock_is_never_locked_out(self):
        self.sync()
        sent = len(self.bridge.days())
        self.assertLessEqual(sent, 9, "the first sync leaves room for more")
        synced = 0
        for _ in range(40):
            self.later(1 / 6)
            try:
                self.sync()
                synced += 1
            except Exception as exc:
                self.assertIn("SimpleFIN allows 24 requests a day, and Plainbook sent them in the last 24 hours", str(exc))
        self.assertEqual(sent + len(self.bridge.days()), 24)
        self.assertGreaterEqual(synced, 10)
        # A day after the last request everything is free again, and one sync a day or a week always works.
        for hours in (24, 24, 1, 24, 168, 168, 168):
            self.later(hours)
            self.sync()
            self.assertLessEqual(1, len(self.bridge.days()))
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])

    def test_a_clock_that_is_wrong_at_every_start_still_syncs_every_day(self):
        st = bankstore.Store(self.root / "bank", name=bankstore.DB_NAME)
        now = int(datetime.now(timezone.utc).timestamp())
        try:
            for name, start in (("years behind", lambda day: now - 9 * 365 * 86400 + day * 86400), ("back to one day", lambda day: now - 86400 * 4000),
                                ("a few hours behind", lambda day: now + day * 86400 - 5 * 3600), ("ahead", lambda day: now + 86400 * 4000)):
                with self.subTest(name):
                    st.db.execute("DELETE FROM simplefin_requests")
                    for _ in range(24):
                        st.count_request(now)
                    for days in range(1, 40):
                        # At the start, and four hours later when the clock has been set right.
                        for right, at in ((False, start(days)), (True, now + days * 86400)):
                            free = st.requests_today(at)[0] < 24
                            self.assertTrue(free or not right, days)
                            st.count_request(at, sent=free)
        finally:
            st.close()

    def test_a_request_that_never_left_does_not_count(self):
        self.sync()
        self.another_day()
        self.bridge.stop()
        try:
            for _ in range(3):
                with self.assertRaisesRegex(Exception, "did not answer"):
                    self.sync()
            self.assertEqual(self.rows("SELECT coalesce(sum(sent), 0) FROM simplefin_requests"), [(0,)])
        finally:
            self.bridge.start()

    def test_old_days_never_use_up_what_new_charges_need(self):
        self.sync()
        for n in range(8):
            self.rows("UPDATE accounts SET listed_to='2099-01-01'")
            self.one.append(charge(f"coffee {n}", 0))
            self.assertEqual(self.sync()["added"], 1)
        # A bank connected again under new account IDs still gets its newest 44 days.
        self.rows("UPDATE accounts SET listed_to=date('now')")
        self.bridge.accounts["3", "three"] = [charge("three", 30)]
        self.sync()
        self.assertIn("three", self.names())

    def test_requests_are_free_again_after_a_day(self):
        st = bankstore.Store(self.root / "bank", name=bankstore.DB_NAME)
        try:
            for n in range(8):
                for _ in range(3):
                    st.count_request(n * 4 * 3600)
            self.assertEqual(st.requests_today(8 * 4 * 3600), (18 - 3, True))
            self.assertEqual(st.requests_today(7 * 4 * 3600), (18, True))
            self.assertEqual(st.requests_today(14 * 4 * 3600), (0, True), "a day after the last one")
        finally:
            st.close()

    def test_a_clock_a_few_days_ahead_does_not_lose_a_late_charge(self):
        self.sync()
        # The clock said five days later than it was. By now that day has come.
        self.bridge.balance_date = day(5)
        self.sync()
        self.bridge.balance_date = day(0)
        self.one.append(charge("late", 10))
        self.assertEqual(self.sync()["added"], 1)
        self.assertIn("late", self.names())

    def test_the_same_problem_in_both_lists_holds_back_one_bank_only(self):
        self.bridge.errlist = [{"code": "con.auth", "conn_id": "2", "msg": "Sign in again"}]
        self.bridge.old_errors = ["Connection to Bank 2 may need attention"]
        self.assertNotIn("may need attention", self.sync()["note"])
        self.assertEqual(self.names(), ["b", "new", "spring"])
        self.one[:] = self.one[1:]
        self.bridge.old_errors.append("The bridge is slow today")
        self.assertIn("slow today", self.sync()["note"], "a sentence more than the new list is news")

    def test_no_password_is_saved_or_shown(self):
        login = f"{USER}:{PASSWORD}"
        secrets = (PASSWORD, "pw-9f8e7d", base64.b64encode(login.encode()).decode(), "abc123def456",
                   base64.b64encode(b"other:pass-77").decode())
        said = f"cannot read {self.bridge.url.replace('//', f'//{login}@')}/bridge/demo/accounts or ftp://me:pw-9f8e7d@x.example/a"
        said += f" twice, {PASSWORD.upper()} and {PASSWORD[:9]}\n  {PASSWORD[9:]}"
        headers = f"sent Basic {secrets[2]} and Bearer {secrets[3]}, Basic {secrets[4]}"
        names = [said, headers]
        self.bridge.names = {"one": said, "two": headers}
        self.bridge.bank = lambda c: names[c == "2"]
        self.one[:] = [{**charge("a", 0), "description": said}, {**charge("b", 0), "description": headers}]
        for errors in ([], [{"code": "con.auth", "conn_id": "2", "msg": said}], [{"code": "gen.", "msg": headers}]):
            self.bridge.errlist = errors
            shown = json.dumps(self.sync())
            for secret in (*secrets, PASSWORD.upper(), PASSWORD[9:]):
                self.assertNotIn(secret, shown)
                for file in (self.root / "bank").iterdir():
                    self.assertNotIn(secret.encode(), file.read_bytes(), file.name)
        self.bridge.accounts, self.bridge.errlist = {}, [{"code": "gen.auth", "msg": said}]
        with self.assertRaises(Exception) as caught:
            self.sync()
        self.assertFalse([s for s in secrets if s in str(caught.exception)])
        self.assertIn("SimpleFIN: cannot read", str(caught.exception))

    def test_a_clock_that_was_ahead_does_not_stop_later_syncs(self):
        self.sync()
        self.bridge.days()
        self.rows("UPDATE accounts SET listed_to='2099-01-01'")
        self.rows("UPDATE items SET cursor='2099-01-01'")
        self.one.append(charge("coffee", 0))
        self.assertEqual(self.sync()["added"], 1)

    def test_history_cut_short_carries_on_where_it_stopped(self):
        self.bridge.fail_after = 2
        self.assertIn("isn't working", self.sync()["note"])
        self.assertEqual(self.names(), ["b", "new"])
        self.bridge.days()
        self.bridge.fail_after = None
        for _ in range(6):
            self.another_day()
            self.sync()
            asked = self.bridge.days()
            self.assertLessEqual(len(asked), 5, "SimpleFIN allows 24 requests a day")
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])
        self.assertEqual(len(asked), 1)

    def test_a_database_from_0_1_1_is_filled_and_its_double_charge_goes(self):
        self.fill()
        self.rows("UPDATE accounts SET listed_from=NULL, listed_to=NULL")
        self.rows("UPDATE items SET cursor=date('now','-1 day')")
        self.rows("DELETE FROM transactions WHERE name='spring'")
        self.rows("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,name,pending,updated_at)"
                  " SELECT 'one:hold','one',item_id,date('now','-40 days'),1000,'hold',1,'x' FROM items")
        self.assertEqual(self.sync(), {"added": 1, "modified": 0, "removed": 1})
        self.assertEqual(self.names(), ["b", "new", "old", "spring"])

    def test_an_unreadable_answer_says_what_was_wrong(self):
        good = {"id": "t", "posted": day(1), "amount": "-1.00", "description": "x"}
        for text, change in (("an invalid amount", {"transactions": [{**good, "amount": "abc"}]}),
                             ("an invalid date", {"transactions": [{**good, "posted": "soon"}]}),
                             ("an incomplete balance", {"balance-date": None}),
                             ("an incomplete response", {"transactions": [{**good, "id": ""}]}),
                             ("repeated an account ID", None)):
            account = {"id": "one", "name": "One", "currency": "USD", "balance": "1.00", "balance-date": day(0), **(change or {})}
            body = json.dumps({"errlist": [], "accounts": [account] * (1 if change else 2)})
            with self.subTest(text), mock.patch.object(self.bridge, "answer", lambda query: (200, body)):
                with self.assertRaisesRegex(Exception, f"SimpleFIN.* {text}.* Your saved data is unchanged"):
                    self.sync()

    def test_refusals_say_what_to_do(self):
        self.sync()
        for status, text in ((302, "another address"), (200, "can't be read"), (402, "payment"), (403, "Connect SimpleFIN again"), (429, "too often"), (503, "isn't working")):
            with self.subTest(status=status), mock.patch.object(self.bridge, "answer", lambda query: (status, "<html>")):
                self.another_day()
                with self.assertRaisesRegex(Exception, f"SimpleFIN.*{text}.* Your saved data is unchanged") as caught:
                    self.sync()
                self.assertGreater(str(caught.exception).count(". "), 1, "what went wrong, and what to do")
        self.bridge.stop()
        try:
            with self.assertRaisesRegex(Exception, "SimpleFIN did not answer. Check the internet connection.* unchanged"):
                self.sync()
        finally:
            self.bridge.start()


class Follow(SimpleFinCase):
    """What a person wrote on a hold, after the bank posts it as another charge."""
    Bridge = RuleBridge

    def setUp(self):
        super().setUp()
        self.bridge.balance, self.bridge.balance_date = "100.00", day(0)
        self.one = []
        self.bridge.accounts = {("1", "one"): self.one, ("2", "two"): []}
        self.cfg.data_dir.mkdir(mode=0o700, parents=True)
        self.hub_path = self.cfg.data_dir / "hub.sqlite"
        hubdb.open_hub(self.hub_path).close()

    def sync(self):
        """A whole sync as the program runs it, bank and edits."""
        with closing(hubdb.open_hub(self.hub_path)) as conn:
            got = syncer.run(conn, self.cfg.data_dir, simplefin.SimpleFinSource(), self.cfg, forced=True)
        self.assertEqual(got["state"], "done", got["error"])
        return got

    def hub(self, sql, args=()):
        with closing(sqlite3.connect(self.hub_path, isolation_level=None)) as conn:
            return conn.execute(sql, args).fetchall()

    def hold(self, ident, days, amount, name, note=None):
        self.one.append({**charge(ident, days, amount, pending=True), "description": name})
        if note:
            self.hub("INSERT INTO txn_overrides(transaction_id,category,merchant_label,note,updated_at) VALUES(?,'travel','Mine',?,'x')",
                     (f"one:{ident}", note))

    def post(self, ident, days, amount, name, bought=None):
        row = {**charge(ident, days, amount), "description": name}
        row.pop("transacted_at", None)
        self.one.append({**row, **({"transacted_at": day(bought)} if bought is not None else {})})

    def bank_says(self, *posted, keep=()):
        self.one[:] = [t for t in self.one if t["id"] in keep]
        for row in posted:
            self.post(*row)

    def answer(self, body):
        """What the app answers to a person's choice."""
        hub = api.Hub(replace(self.cfg, receipts=True))
        try:
            return hub.handle("POST", "/api/feedback", {}, body)[0]
        finally:
            hub.close()

    def test_a_person_can_match_a_receipt_to_a_simplefin_charge(self):
        self.post("TRN-1", 0, "-60.00", "COSTCO WHSE #12")
        self.sync()
        # The receipt says another day and shop, so nothing matched it.
        self.hub("INSERT INTO receipts(id,created_at,updated_at,status,source,store,purchased_at,subtotal_cents,tax_cents,total_cents,item_count,checks)"
                 " VALUES(1,?1,?1,'unmatched','camera','corner shop',?1,6000,0,6000,1,'{}')", (f"{day_text(20)}T10:00:00+00:00",))
        self.hub("INSERT INTO receipt_items(receipt_id,line,raw_text,description,line_cents,category,cat_source,confidence)"
                 " VALUES(1,1,'FOOD','FOOD',6000,'groceries','seed','plain')")
        self.assertEqual(self.answer({"target": "receipt", "id": "1:one:TRN-9", "action": "link"}), 404)
        self.assertEqual(self.answer({"target": "receipt", "id": "1:one:TRN-1", "action": "link"}), 201)
        self.assertEqual(self.hub("SELECT transaction_id, state FROM receipt_links"), [("one:TRN-1", "linked")])

    def notes(self):
        return dict(self.hub("SELECT transaction_id, note FROM txn_overrides"))

    def test_everything_written_on_a_hold_moves_to_the_posted_charge(self):
        self.hold("h1", 30, "-80.00", "HOTEL ASTOR 1200", "wedding")
        self.hold("h2", 3, "-60.00", "COSTCO WHSE")
        self.hold("h3", 3, "-100.00", "TARGET STORE")
        self.sync()
        self.hub("INSERT INTO txn_splits(transaction_id,part,category,amount_cents,created_at) VALUES('one:h2',1,'groceries',2000,'x'),"
                 "('one:h2',2,'home',4000,'x'),('one:h3',1,'groceries',12000,'x'),('one:h3',2,'dining',-2000,'x')")
        for ref in ("one:h1", "one:h2~2"):
            self.hub("INSERT INTO folder_members(folder_id,kind,ref,created_at) VALUES(7,'txn',?,'x')", (ref,))
        self.hub("INSERT INTO feedback(created_at,target,target_id,action,payload,before) VALUES('x','txn','one:h1','note','{}',?)",
                 ('{"entries": [{"table": "txn_overrides", "key": "one:h1", "rows": []}]}',))
        self.bank_says(("p1", 0, "-80.00", "HOTEL ASTOR"), ("p2", 0, "-60.00", "COSTCO WHSE #12"), ("p3", 0, "-100.00", "TARGET STORE"))
        for _ in range(3):
            self.sync()
        self.assertEqual(self.hub("SELECT transaction_id,category,merchant_label,note FROM txn_overrides"), [("one:p1", "travel", "Mine", "wedding")])
        self.assertEqual(self.hub("SELECT transaction_id,part,amount_cents FROM txn_splits ORDER BY 1, 2"),
                         [("one:p2", 1, 2000), ("one:p2", 2, 4000), ("one:p3", 1, 12000), ("one:p3", 2, -2000)], "a part can be a refund")
        self.assertEqual(self.hub("SELECT ref FROM folder_members WHERE folder_id=7 ORDER BY 1"), [("one:p1",), ("one:p2~2",)])
        (target, before), = self.hub("SELECT target_id, before FROM feedback")
        self.assertEqual((target, "h1" in before), ("one:p1", False), "Undo works on the posted charge")
        self.assertEqual(self.rows("SELECT transaction_id,pending_transaction_id FROM transactions ORDER BY 1"),
                         [("one:p1", "one:h1"), ("one:p2", "one:h2"), ("one:p3", "one:h3")], "a later sync remembers it")

    def test_a_hold_saved_with_tomorrows_day_is_corrected_and_its_note_moves_on(self):
        self.hold("h", 0, "-60.00", "HARDWARE STORE", "keep")
        self.one[0]["transacted_at"] = early()
        self.sync()
        self.rows("UPDATE transactions SET date=?", (day_text(0),))
        with evening():
            self.sync()
            self.assertEqual(self.rows("SELECT date FROM transactions"), [(day_text(1),)])
            self.one[:] = [{**charge("p", 0, "-60.00"), "posted": early() + 1, "transacted_at": early(), "description": "HARDWARE STORE"}]
            self.sync()
            self.assertEqual(self.rows("SELECT transaction_id, date FROM transactions"), [("one:p", day_text(1))])
        self.assertEqual(self.notes().get("one:p"), "keep")

    def fare(self, ident, bought, posted=0):
        self.one.append({**charge(ident, 0, "-2.90", pending=not posted), "posted": posted, "transacted_at": bought, "description": "METRO FARE"})
        if not posted:
            self.hub("INSERT INTO txn_overrides(transaction_id,category,note,updated_at) VALUES(?,'travel',?,'x')", (f"one:{ident}", ident))

    def test_two_equal_purchases_of_one_day_one_in_the_evening_keep_their_own_notes(self):
        self.fare("h1", day(1)), self.fare("h2", early())
        self.hub("INSERT INTO txn_splits(transaction_id,part,category,amount_cents,created_at) VALUES('one:h2',1,'groceries',100,'x'),('one:h2',2,'home',190,'x')")
        with evening():
            self.sync()
            self.assertEqual(self.rows("SELECT date FROM transactions"), [(day_text(1),)] * 2)
            self.one.clear()
            self.fare("p1", day(1), early() + 5), self.fare("p2", early(), early() + 5)
            self.sync()
        self.assertEqual(self.hub("SELECT transaction_id,category,note FROM txn_overrides ORDER BY 1"), [("one:p1", "travel", "h1"), ("one:p2", "travel", "h2")])
        self.assertEqual(self.hub("SELECT DISTINCT transaction_id FROM txn_splits"), [("one:p2",)])

    def test_the_note_of_the_next_days_equal_purchase_does_not_land_on_the_evening_one(self):
        self.fare("h1", early())
        with evening():
            self.sync()
        self.fare("h2", early() + 2 * 3600)
        with clock("DAY1"):
            self.sync()
            self.assertEqual(self.rows("SELECT transaction_id, date FROM transactions ORDER BY 1"), [("one:h1", day_text(1)), ("one:h2", day_text(0))])
            self.one.clear()
            self.fare("p1", early(), early() + 3 * 3600)
            self.sync()
        self.assertNotEqual(self.notes().get("one:p1"), "h2")

    def test_a_cancelled_hold_keeps_nothing_and_gives_nothing_away(self):
        self.hold("h", 3, "-20.00", "TARGET STORE", "mine"), self.hold("tip", 3, "-30.00", "BISTRO", "dinner")
        self.post("before", 2, "-20.00", "TARGET STORE")
        self.sync()
        self.bank_says(("p1", 0, "-21.00", "TARGET STORE"), ("p2", 0, "-20.00", "SHELL OIL"), ("p3", 0, "20.00", "TARGET STORE"),
                       ("p4", 0, "-36.00", "BISTRO"), keep={"before"})
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "mine", "one:tip": "dinner"}, "another amount, another shop, a refund, a charge from before")
        self.assertEqual(self.rows("SELECT count(*) FROM transactions WHERE pending=1 OR pending_transaction_id IS NOT NULL"), [(0,)])

    def test_a_charge_that_comes_some_syncs_after_the_hold_went_takes_its_note(self):
        self.hold("h", 30, "-80.00", "HOTEL ASTOR", "wedding"), self.hold("c", 2, "-5.00", "BLUE CAFE", "coffee")
        self.post("usual", 9, "-5.00", "BLUE CAFE")
        self.sync()
        self.bank_says(keep={"usual"})
        self.sync()
        self.sync()
        self.assertEqual(self.rows("SELECT count(*) FROM transactions"), [(1,)], "the holds don't count any more")
        # Another shop, another amount, and an amount that is usual there: none of them for sure.
        self.bank_says(("x", 1, "-80.00", "SHELL OIL"), ("y", 1, "-81.00", "HOTEL ASTOR"), ("z", 0, "-5.00", "BLUE CAFE"), keep={"usual"})
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "wedding", "one:c": "coffee"})
        self.bank_says(("p", 0, "-80.00", "HOTEL ASTOR #12"), keep={"usual", "x", "y", "z"})
        self.sync()
        self.assertEqual(self.notes(), {"one:p": "wedding", "one:c": "coffee"})
        self.bank_says(("q", 0, "-80.00", "HOTEL ASTOR #12"), keep={"usual", "x", "y", "z", "p"})
        self.sync()
        self.assertEqual(self.rows("SELECT transaction_id FROM transactions WHERE pending_transaction_id='one:h'"), [("one:p",)], "once")

    def test_a_charge_long_after_the_hold_went_is_another_purchase(self):
        self.hold("h", 30, "-80.00", "HOTEL ASTOR", "cancelled")
        self.sync()
        self.bank_says()
        self.sync()
        self.rows("UPDATE simplefin_holds SET went=date(went, '-8 days')")
        self.bank_says(("p", 0, "-80.00", "HOTEL ASTOR"))
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "cancelled"})

    def test_two_charges_that_come_later_or_a_hold_that_comes_back_move_nothing(self):
        self.hold("h", 3, "-80.00", "HOTEL ASTOR", "wedding"), self.hold("k", 3, "-9.00", "PARKING", "mine")
        self.sync()
        self.bank_says()
        self.sync()
        self.hold("k", 3, "-9.00", "PARKING")
        self.post("p", 0, "-80.00", "HOTEL ASTOR"), self.post("q", 1, "-80.00", "HOTEL ASTOR"), self.post("r", 0, "-9.00", "PARKING")
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "wedding", "one:k": "mine"})

    def test_a_charge_listed_beside_its_hold_takes_the_note_when_the_hold_goes(self):
        self.hold("h", 3, "-80.00", "HOTEL ASTOR", "wedding"), self.hold("c", 3, "-5.00", "BLUE CAFE", "coffee")
        self.post("usual", 9, "-5.00", "BLUE CAFE")
        self.sync()
        self.rows("UPDATE transactions SET updated_at=date(updated_at, '-1 day')")
        self.post("p", 0, "-80.00", "HOTEL ASTOR"), self.post("d", 0, "-5.00", "BLUE CAFE")
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "wedding", "one:c": "coffee"}, "the hold is still there")
        self.bank_says(keep={"p", "d", "usual"})
        self.sync()
        self.assertEqual(self.notes(), {"one:p": "wedding", "one:c": "coffee"})

    def test_two_that_fit_equally_well_are_left_alone(self):
        for name, holds, posts, want in (
                ("one hold, two charges", [("a", 2)], [("p", 0, None), ("q", 0, None)], {"one:a": "a"}),
                ("two holds, one charge", [("a", 2), ("b", 2)], [("p", 0, None)], {"one:a": "a", "one:b": "b"}),
                ("the bank names the day", [("a", 2), ("b", 3)], [("p", 0, 3), ("q", 0, 2)], {"one:q": "a", "one:p": "b"}),
                ("charged when it ships", [("a", 5)], [("p", 0, 1)], {"one:p": "a"}),
                ("bought again another day", [("a", 3)], [("p", 0, 1), ("q", 7, None)], {"one:a": "a"}),
                ("bought the day it posted", [("a", 5)], [("p", 0, 0)], {"one:p": "a"}),
                ("a week apart", [("a", 1), ("b", 9)], [("p", 0, None), ("q", 7, None)], {"one:p": "a", "one:q": "b"})):
            with self.subTest(name):
                self.rows("DELETE FROM transactions"), self.hub("DELETE FROM txn_overrides")
                self.another_day()
                self.one.clear()
                for ident, days in holds:
                    self.hold(ident, days, "-5.00", "BLUE CAFE", note=ident)
                self.sync()
                self.bank_says(*((ident, days, "-5.00", "BLUE CAFE", bought) for ident, days, bought in posts))
                self.sync()
                self.assertEqual(self.notes(), want)

    def test_a_note_already_on_the_posted_charge_stays(self):
        self.hold("h", 3, "-20.00", "TARGET", "from the hold")
        self.sync()
        self.hub("INSERT INTO txn_overrides(transaction_id,note,updated_at) VALUES('one:p','mine','x')")
        self.bank_says(("p", 0, "-20.00", "TARGET"))
        self.sync()
        self.assertEqual(self.hub("SELECT transaction_id,note,category FROM txn_overrides"), [("one:p", "mine", "travel")])

    def test_a_double_charge_from_0_1_1_joins_and_an_unrelated_one_does_not(self):
        self.hold("h", 30, "-80.00", "HOTEL", "wedding"), self.hold("k", 30, "-9.00", "PARKING", "cancelled")
        self.post("p", 0, "-80.00", "HOTEL"), self.post("q", 28, "-9.00", "PARKING")
        self.sync()
        # 0.1.1 stored the holds first and kept them beside what came later; "q" was there from the start.
        self.rows("UPDATE accounts SET listed_from=NULL, listed_to=NULL")
        self.rows("UPDATE transactions SET updated_at=CASE name WHEN 'HOTEL' THEN '2026-01-02' ELSE '2026-01-01' END")
        self.rows("UPDATE transactions SET updated_at='2026-01-01' WHERE pending=1")
        self.bank_says(keep={"p", "q"})
        self.sync()
        self.assertEqual(self.notes(), {"one:p": "wedding", "one:k": "cancelled"})

    def test_a_charge_that_was_there_before_the_hold_never_takes_its_note(self):
        self.hold("h", 1, "-20.00", "TARGET", "mine")
        self.post("before", 0, "-20.00", "TARGET")
        self.sync()
        # A sync with a clock 40 days behind sets the last day read back.
        self.rows("UPDATE accounts SET listed_from=?, listed_to=? WHERE account_id='one'",
                  (day_text(130), day_text(40)))
        self.rows("UPDATE transactions SET updated_at=date(updated_at, '-1 day') WHERE pending=0")
        self.bank_says(keep={"before"})
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "mine"})

    def test_a_charge_that_posts_long_after_the_hold_during_a_bank_error_joins_later(self):
        self.hold("h", 30, "-80.00", "HOTEL", "wedding")
        self.sync()
        # Yesterday the bank had an error and sent the charge; today it lists everything again.
        self.rows("UPDATE accounts SET listed_to=? WHERE account_id='one'", (day_text(1),))
        self.rows("UPDATE transactions SET updated_at=date(updated_at, '-1 day')")
        self.bank_says(("p", 0, "-80.00", "HOTEL"))
        self.bridge.errlist = [{"code": "act.missingdata", "account_id": "one", "msg": "Incomplete"}]
        self.sync()
        self.assertEqual(self.notes(), {"one:h": "wedding"}, "not sure yet")
        self.bridge.errlist = []
        self.sync()
        self.assertEqual(self.notes(), {"one:p": "wedding"})

    def test_one_charge_clears_one_of_two_equal_holds_while_the_bank_has_an_error(self):
        self.hold("a", 2, "-5.00", "CAFE"), self.hold("b", 2, "-5.00", "CAFE"), self.hold("0", 2, "-6.00", "CAFE")
        self.sync()
        self.bank_says(("p", 0, "-5.00", "CAFE"))
        self.bridge.errlist = [{"code": "act.missingdata", "account_id": "one", "msg": "Incomplete"}]
        self.sync()
        self.assertEqual(self.rows("SELECT count(*), sum(amount_cents) FROM transactions WHERE pending=1"), [(2, 1100)], "only an equal amount")

    def test_a_sync_is_saved_whole_or_not_at_all(self):
        self.hold("h", 1, "-5.00", "CAFE")
        self.sync()
        tables = ("transactions", "accounts", "balances", "items")
        before = {t: self.rows(f"SELECT * FROM {t}") for t in tables}
        # The last thing a sync writes fails.
        self.rows("CREATE TRIGGER full BEFORE INSERT ON sync_runs WHEN new.ok=1 BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        self.bank_says(("p", 0, "-7.00", "CAFE"))
        self.bridge.balance = "55.00"
        with self.assertRaises(AssertionError):
            self.sync()
        self.assertEqual({t: self.rows(f"SELECT * FROM {t}") for t in tables}, before)
        self.rows("DROP TRIGGER full")
        self.sync()
        self.assertEqual(self.rows("SELECT transaction_id FROM transactions"), [("one:p",)])


class Guards(unittest.TestCase):
    def test_plain_http_off_the_machine_and_missing_credentials_are_refused(self):
        creds = "user:pass@"
        for url in (f"http://{creds}bridge.example.com/simplefin/x",
                    "https://bridge.example.com/simplefin/x",
                    "https://bridge.example.com/simplefin/x?token=1",
                    "not a url", f"https://{creds}bridge.example.com"):
            with self.assertRaises(net.Refused, msg=url):
                net.simplefin_parts(url)

    def test_only_the_accounts_path_leaves_the_process(self):
        with self.assertRaises(net.Refused):
            net.simplefin_get(f"https://{'u:p@'}bridge.example.com/simplefin/x", "/transactions")

    def test_plain_http_to_loopback_needs_the_test_flag(self):
        with mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "", net.TEST_URL_ENV: "http://127.0.0.1:9"}):
            for call in (lambda: net.simplefin_parts("http://u:p@127.0.0.1:9/simplefin"),
                         lambda: net.simplefin_claim("http://127.0.0.1:9/simplefin/claim/x"),
                         lambda: net.plaid_base("sandbox")):
                with self.assertRaises(net.Refused):
                    call()
        with mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "1"}):
            self.assertEqual(net.simplefin_parts("http://u:p@127.0.0.1:9/simplefin")[0], "http://127.0.0.1:9/simplefin")

    def test_no_setup_token_and_no_stored_url_is_a_config_error(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = Config(bank_db=Path(t) / "bank" / bankstore.DB_NAME, data_dir=Path(t) / "d", pin=None, no_auth=True)
            with mock.patch.dict(os.environ, {"HOME": t, crypto.KEY_NAME: KEY}):
                for name in (simplefin.SETUP_NAME, simplefin.ACCESS_NAME):
                    os.environ.pop(name, None)
                with self.assertRaises(Exception) as cm:
                    simplefin.SimpleFinSource(secrets=secretstore.EnvSecretStore({})).sync(cfg)
        self.assertIn("MONEYHUB_SIMPLEFIN", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
