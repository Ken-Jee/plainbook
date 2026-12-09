
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from moneyhub_oss.sources import linkpage, net, plaid, plaidconfig as config, redact
from moneyhub_oss.sources.store import Store
from tests import fakeplaid
REPO = Path(__file__).resolve().parent.parent

TOKEN = "access-production-0f1e2d3c-4b5a-6978-8a9b-acbdcedf0123"


class Redactor(unittest.TestCase):
    def setUp(self):
        redact._known.clear()

    def test_tokens_secrets_ids_numbers(self):
        redact.register("s3cr3t-value-xyz")
        cases = {
            f"token {TOKEN} end": "token access-production-[REDACTED] end",
            "pt public-sandbox-11111111-2222-3333-4444-555555555555": "pt public-sandbox-[REDACTED]",
            "lt link-production-11111111-2222-3333-4444-555555555555": "lt link-production-[REDACTED]",
            '{"secret": "abc", "client_id": "zzz"}': '{"secret": "[REDACTED]", "client_id": "[REDACTED]"}',
            "PLAID-SECRET: hunter2": "PLAID-SECRET: [REDACTED]",
            "access_token=foo&x=1": "access_token=[REDACTED]&x=1",
            f"id {fakeplaid.CLIENT_ID} sec {fakeplaid.SECRET}": "id [REDACTED-ID] sec [REDACTED-ID]",
            "acct 1234567890123 routing 021000021": "acct [REDACTED-NUM] routing [REDACTED-NUM]",
            '"account_number": "000123"': '"account_number": "[REDACTED]"',
            "value s3cr3t-value-xyz here": "value [REDACTED] here",
            "ACCESS-PRODUCTION-0F1E2D3C-4B5A-6978-8A9B-ACBDCEDF0123": "ACCESS-PRODUCTION-[REDACTED]",
            "tail 0f1e2d3c-4b5a-6978-8a9b-acbdcedf0123 x": "tail [REDACTED-UUID] x",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(redact.text(raw), want)

    def test_leaves_ordinary_output_alone(self):
        for s in ("2026-10-09 14:02Z (3h ago)", "$1,234.56", "-12.34", "+120 ~3 -2", "ins_109508",
                  "history 2024-10-10 to 2026-10-09 (730 days, 412 txns)", "1234567"):
            with self.subTest(s=s):
                self.assertEqual(redact.text(s), s)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.henv = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.henv.start()

    def tearDown(self):
        self.henv.stop()
        self.tmp.cleanup()

    def test_perms(self):
        d = self.home / "bank-data"
        s = Store(d)
        s.close()
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((d / "bank.sqlite").stat().st_mode), 0o600)
        os.chmod(d, 0o755)
        os.chmod(d / "bank.sqlite", 0o644)
        Store(d).close()
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((d / "bank.sqlite").stat().st_mode), 0o600)

    def test_refuses_a_relative_data_dir(self):
        with self.assertRaises(config.ConfigError):
            Store(Path("relative/bank-data"))

    def _txns(self, n, item="item1"):
        rng = fakeplaid.random.Random(1)
        return [plaid.parse_txn(fakeplaid._txn(i, rng), item) for i in range(n)]

    def test_logo_url_and_website_parsed_and_stored(self):
        base = fakeplaid._txn(0, fakeplaid.random.Random(1))
        top = plaid.parse_txn(dict(base, logo_url="https://plaid-merchant-logos.plaid.com/x_1.png", website="https://www.Example.com/a"), "i")
        self.assertEqual((top["logo_url"], top["website"]), ("https://plaid-merchant-logos.plaid.com/x_1.png", "example.com"))
        party = plaid.parse_txn(dict(base, logo_url=None, website=None, counterparties=[
            {"type": "payment_terminal", "logo_url": "https://a.plaid.com/t.png"},
            {"type": "merchant", "logo_url": "https://b.plaid.com/m.png", "website": "m.example.org"}]), "i")
        self.assertEqual((party["logo_url"], party["website"]), ("https://b.plaid.com/m.png", "m.example.org"))
        for bad in ("http://plaid.com/x.png", "javascript:alert(1)", "https://a b/c.png", "https://x/" + "a" * 600, 7):
            with self.subTest(bad=bad):
                self.assertIsNone(plaid.parse_txn(dict(base, logo_url=bad, website=bad), "i")["logo_url"])
        for bad in ("not a site", "localhost", "a..b", "<x>.com"):
            with self.subTest(bad=bad):
                self.assertIsNone(plaid.parse_txn(dict(base, website=bad), "i")["website"])
        d = self.home / "d"
        d.mkdir(mode=0o700)
        old = sqlite3.connect(d / "bank.sqlite")
        old.executescript(__import__("moneyhub_oss.sources.store", fromlist=["SCHEMA"]).SCHEMA)
        old.close()
        s = Store(d)
        cols = [r[1] for r in s.db.execute("PRAGMA table_info(transactions)")]
        self.assertEqual(cols[-2:], ["logo_url", "website"])
        s.upsert_item("i", "sandbox", "plaid-access-token-sandbox-x", "ins", "Bank", None, None, None)
        s.apply_sync("i", [top], [], [], "c1", replace=True)
        self.assertEqual(s.db.execute("SELECT logo_url, website FROM transactions").fetchone(),
                         ("https://plaid-merchant-logos.plaid.com/x_1.png", "example.com"))
        Store(d)
        s.close()

    def test_idempotent_apply(self):
        s = Store(self.home / "d")
        s.upsert_item("item1", "sandbox", "plaid-access-token-sandbox-x", "ins", "Bank", None, None, None)
        rows = self._txns(30)
        first = s.apply_sync("item1", rows, [], [], "c1", replace=True)
        self.assertEqual(first["added"], 30)
        snap = s.db.execute("SELECT * FROM transactions ORDER BY 1").fetchall()
        for _ in range(3):
            again = s.apply_sync("item1", rows, [], [], "c1", replace=True)
            self.assertEqual(again, {"added": 0, "modified": 0, "removed": 0})
        self.assertEqual(s.db.execute("SELECT * FROM transactions ORDER BY 1").fetchall(), snap)

    def test_replace_drops_rows_missing_from_full_pass(self):
        s = Store(self.home / "d")
        s.upsert_item("item1", "sandbox", "plaid-access-token-sandbox-x", "ins", "Bank", None, None, None)
        rows = self._txns(10)
        s.apply_sync("item1", rows, [], [], "c1", replace=True)
        c = s.apply_sync("item1", rows[:7], [], [], "c2", replace=True)
        self.assertEqual(c["removed"], 3)
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 7)
        self.assertEqual(s.cursor("item1"), "c2")

    def test_failures_redacted_and_pruned(self):
        s = Store(self.home / "d")
        p = s.save_failure("/transactions/sync", 400, {"error_code": "X", "error_message": f"bad {TOKEN}",
                                                       "request_id": "r1"})
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertNotIn(TOKEN, p.read_text())
        self.assertIn("access-production-[REDACTED]", p.read_text())
        self.assertEqual(s.prune_failures(), 0)
        old = time.time() - 8 * 86400
        os.utime(p, (old, old))
        self.assertEqual(s.prune_failures(), 1)
        self.assertFalse(p.exists())


class SyncLogic(unittest.TestCase):
    def setUp(self):
        self.fake = fakeplaid.FakePlaid().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "1", net.TEST_URL_ENV: self.fake.url, "HOME": self.tmp.name})
        self.env.start()
        self.client = plaid.Plaid("sandbox", fakeplaid.CLIENT_ID, fakeplaid.SECRET)
        pub = self.client.sandbox_public_token("ins_109508")
        self.token, self.item = self.client.exchange(pub)
        self.store = Store(Path(self.tmp.name) / "d")
        self.store.upsert_item(self.item, "sandbox", "plaid-access-token-sandbox-x", "ins", "B", None, None, None)

    def tearDown(self):
        self.store.close()
        self.env.stop()
        self.fake.stop()
        self.tmp.cleanup()

    def sync(self, reset=False):
        if reset:
            self.store.reset_cursor(self.item)
        cur = self.store.cursor(self.item)
        ch = plaid.fetch_changes(self.client, self.token, cur, self.item)
        return ch, self.store.apply_sync(self.item, ch["added"], ch["modified"], ch["removed"], ch["cursor"],
                                         replace=cur is None)

    def local(self):
        return {r[0]: r[1] for r in self.store.db.execute("SELECT transaction_id, amount_cents FROM transactions")}

    def remote(self):
        return {k: int(round(t["amount"] * 100)) for k, t in self.fake.state().items()}

    def test_added_modified_removed_and_mutation_restart(self):
        self.fake.add(120)
        ch, c = self.sync()
        self.assertEqual(c["added"], 120)
        ids = sorted(self.fake.state())
        self.fake.add(70)
        self.fake.modify(ids[0], amount=1.23)
        self.fake.remove(ids[1])
        self.fake.fail_on_request = 2
        ch, c = self.sync()
        self.assertEqual(ch["restarts"], 1)
        self.assertEqual((c["added"], c["modified"], c["removed"]), (71, 1, 1))
        self.assertEqual(self.local(), self.remote())

    def test_mutation_during_full_pass_restarts(self):
        self.fake.add(120)
        self.fake.fail_on_request = 2
        ch, c = self.sync()
        self.assertEqual(ch["restarts"], 1)
        self.assertEqual(self.local(), self.remote())

    def test_cursor_reset_converges_and_is_idempotent(self):
        self.fake.add(80)
        self.sync()
        ids = sorted(self.fake.state())
        self.fake.remove(ids[2])
        self.fake.modify(ids[3], amount=9.99)
        self.store.db.execute("UPDATE transactions SET amount_cents=1 WHERE transaction_id=?", (ids[4],))
        self.store.db.execute("INSERT INTO transactions SELECT 'ghost', account_id, item_id, date, authorized_date,"
                              " amount_cents, currency, name, merchant_name, pending, pending_transaction_id,"
                              " category_primary, category_detailed, payment_channel, updated_at, logo_url, website"
                              " FROM transactions LIMIT 1")
        ch, c = self.sync(reset=True)
        self.assertEqual(self.local(), self.remote())
        ch, c = self.sync()
        self.assertEqual(c, {"added": 0, "modified": 0, "removed": 0})
        ch, c = self.sync(reset=True)
        self.assertEqual(c, {"added": 0, "modified": 0, "removed": 0})

    def test_gives_up_after_repeated_mutations(self):
        self.fake.add(120)
        calls = {"n": 0}
        orig = self.client.sync_page

        def flaky(token, cursor):
            calls["n"] += 1
            if cursor:
                raise net.PlaidError(400, {"error_code": plaid.MUTATION_DURING_PAGINATION})
            return orig(token, cursor)
        self.client.sync_page = flaky
        with self.assertRaises(net.PlaidError):
            plaid.fetch_changes(self.client, self.token, None, self.item, max_restarts=3)
        self.assertEqual(calls["n"], 8)


class LinkPage(unittest.TestCase):
    def test_bind_policy(self):
        for ip in ("192.168.1.5", "10.0.0.1", "127.0.0.1", "::1"):
            self.assertTrue(linkpage.check_bind(ip))
        for ip in ("0.0.0.0", "1.1.1.1", "8.8.8.8", "::", "localhost"):
            with self.subTest(ip=ip), self.assertRaises(linkpage.LinkPageError):
                linkpage.check_bind(ip)

    def _serve(self, expiry=5):
        box = {}
        ready = threading.Event()

        def run():
            try:
                box["result"] = linkpage.serve_once("link-production-11111111-2222-3333-4444-555555555555",
                                                    "127.0.0.1", 0, expiry=expiry,
                                                    on_ready=lambda u: (box.update(url=u), ready.set()))
            except linkpage.LinkPageError as exc:
                box["error"] = exc
            ready.set()
        t = threading.Thread(target=run)
        t.start()
        ready.wait(5)
        return box, t

    def _get(self, url):
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, ""
        except urllib.error.URLError:
            return 0, ""

    def _post(self, url, obj):
        req = urllib.request.Request(url, data=json.dumps(obj).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_single_use_random_path(self):
        box, t = self._serve()
        url = box["url"]
        path = url.split("/", 3)[3]
        self.assertGreaterEqual(len(path), 30)
        base = url[: -len(path)]
        self.assertEqual(self._get(base)[0], 404)
        self.assertEqual(self._get(base + "x" + path)[0], 404)
        code, page = self._get(url)
        self.assertEqual(code, 200)
        self.assertIn("cdn.plaid.com/link/v2/stable/link-initialize.js", page)
        nonce = json.loads(page.split('type="application/json">', 1)[1].split("</script>", 1)[0])["nonce"]
        good = "public-production-11111111-2222-3333-4444-555555555555"
        self.assertEqual(self._post(url + "/done", {"nonce": "wrong", "public_token": good}), 403)
        self.assertEqual(self._post(url + "/done", {"nonce": nonce, "public_token": "nope"}), 400)
        self.assertEqual(self._post(url + "/done", {"nonce": nonce, "public_token": good,
                                                    "institution": "ins_15"}), 200)
        t.join(5)
        self.assertEqual(box["result"], {"public_token": good, "institution": "ins_15"})
        self.assertNotEqual(self._get(url)[0], 200)

    def test_expires(self):
        box, t = self._serve(expiry=0.5)
        t.join(5)
        self.assertIn("expired", str(box["error"]))


class ConfigTests(unittest.TestCase):
    def test_from_env_and_validation(self):
        cfg = config.from_env({"PLAID_ENV": "production", "PLAID_CLIENT_ID": fakeplaid.CLIENT_ID, "PLAID_REDIRECT_URI": "https://example.test:8151/connect"})
        self.assertEqual((cfg.env, cfg.client_id, cfg.redirect_uri), ("production", fakeplaid.CLIENT_ID, "https://example.test:8151/connect"))
        self.assertEqual(config.from_env({"PLAID_CLIENT_ID": fakeplaid.CLIENT_ID}).env, "sandbox")
        for bad in ({"PLAID_ENV": "development", "PLAID_CLIENT_ID": fakeplaid.CLIENT_ID}, {"PLAID_CLIENT_ID": "x"}, {},
                    {"PLAID_CLIENT_ID": fakeplaid.CLIENT_ID, "PLAID_REDIRECT_URI": "http://example.test/connect"}):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.from_env(bad)
