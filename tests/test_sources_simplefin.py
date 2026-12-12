
import base64
import http.server
import json
import os
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from moneyhub_oss import secretstore
from moneyhub_oss.config import Config
from moneyhub_oss.sources import crypto, net, simplefin, store as bankstore

KEY = crypto.TokenCipher.generate_key()
USER, PASSWORD = "demo", "synthetic-bridge-password"
DEMO_TOKEN = ("aHR0cHM6Ly9icmlkZ2Uuc2ltcGxlZmluLm9yZy9zaW1wbGVmaW4vY2xhaW0vZGVtbw==")
DAY = int(datetime(2025, 9, 1, tzinfo=timezone.utc).timestamp())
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

    def start(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                raw = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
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
                if not self.path.startswith("/bridge/demo/accounts"):
                    return self._send(404, "{}")
                self._send(200, json.dumps({"errlist": fake.errlist, "connections": fake.connections}))

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class SimpleFinCase(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge().start()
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

    def test_the_second_run_uses_the_stored_url_and_only_overlaps_a_week(self):
        self.assertEqual(self.sync()["added"], 2)
        os.environ.pop(simplefin.SETUP_NAME, None)
        self.assertEqual(self.sync(), {"added": 0, "modified": 0, "removed": 0})
        self.assertEqual(self.bridge.claims, 1)
        start = (datetime.now(timezone.utc).date() - timedelta(days=simplefin.OVERLAP_DAYS)).isoformat()
        self.assertIn(f"start-date={start}", self.bridge.gets[-1])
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

    def test_balances_only_do_not_remove_pending_transactions(self):
        account = {"id": "a", "name": "Checking", "currency": "USD", "balance-date": DAY, "balance": "10"}
        pending = {"id": "p", "posted": 0, "pending": True, "amount": "-4.00"}
        self.bridge.connections = [{"accounts": [dict(account, transactions=[pending])]}]
        self.assertEqual(self.sync()["added"], 1)
        self.rows("UPDATE items SET cursor='2026-01-01'")
        account["balance"] = "20"
        for payload in [{"accounts": [account], "errors": []},
                        {"connections": [{"conn_id": "1"}], "accounts": [account]},
                        {"connections": [{"accounts": [account]}]}]:
            with self.subTest(payload=payload), mock.patch.object(net, "simplefin_get", return_value=payload):
                self.assertEqual(self.sync()["removed"], 0)
                self.assertEqual(self.rows("SELECT amount_cents,pending FROM transactions"), [(400, 1)])
                self.assertEqual(self.rows("SELECT max(current_cents) FROM balances"), [(2000,)])
                self.assertEqual(self.rows("SELECT cursor FROM items"), [("2026-01-01",)])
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

    def test_an_errlist_run_keeps_the_last_success_and_records_the_failure(self):
        self.sync()
        st = bankstore.Store(self.root / "bank", name=bankstore.DB_NAME)
        try:
            st.db.execute("UPDATE items SET bank_last_success=?, bank_last_failure=NULL",
                          ("2025-01-01T00:00:00+00:00",))
        finally:
            st.close()
        self.bridge.errlist = [{"code": "CONNECTION_ERROR", "msg": "x"}]
        with self.assertRaises(simplefin.SourceError):
            self.sync()
        row = self.rows("SELECT bank_last_success, bank_last_failure FROM items")[0]
        self.assertEqual(row[0], "2025-01-01T00:00:00+00:00")
        self.assertIsNotNone(row[1])
        self.assertNotEqual(row[1], row[0])

    def test_a_bridge_error_records_a_failure_and_applies_no_accounts(self):
        self.bridge.errlist = [{"code": "CONNECTION_ERROR", "msg": "x"}]
        with self.assertRaises(simplefin.SourceError):
            self.sync()
        self.assertEqual(self.rows("SELECT ok, error_code FROM sync_runs")[0], (0, "SIMPLEFIN_ERROR"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM accounts")[0][0], 0)
        self.assertIsNotNone(self.rows("SELECT bank_last_failure FROM items")[0][0])
        self.assertIsNone(self.rows("SELECT bank_last_success FROM items")[0][0])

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

    def test_a_bridge_error_applies_no_transactions(self):
        self.bridge.errlist = [{"code": "CONNECTION_ERROR", "msg": "x"}]
        with self.assertRaises(simplefin.SourceError):
            self.sync()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM accounts")[0][0], 0)
        self.assertEqual(self.rows("SELECT ok, error_code FROM sync_runs")[0], (0, "SIMPLEFIN_ERROR"))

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
