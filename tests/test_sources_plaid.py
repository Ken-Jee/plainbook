
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moneyhub_oss.config import Config
from moneyhub_oss.secretstore import EnvSecretStore
from moneyhub_oss.sources import SourceNotConfigured, crypto, net, plaid, plaid_source, store as bankstore
from tests import fakeplaid

KEY = crypto.TokenCipher.generate_key()


class PlaidSourceCase(unittest.TestCase):
    def setUp(self):
        self.fake = fakeplaid.FakePlaid().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "1", net.TEST_URL_ENV: self.fake.url, "HOME": self.tmp.name})
        self.env.start()
        self.cipher = crypto.TokenCipher(KEY)
        self.client = plaid.Plaid("sandbox", fakeplaid.CLIENT_ID, fakeplaid.SECRET)
        self.data_dir = self.root / "bank"
        self.db_path = self.data_dir / "bank.sqlite"
        self.store = bankstore.Store(self.data_dir)
        self.cfg = Config(data_dir=self.root, bank_db=self.db_path, pin=None, no_auth=True)
        self.src = plaid_source.PlaidSource(client=self.client, cipher=self.cipher)

    def tearDown(self):
        self.store.close()
        self.env.stop()
        self.fake.stop()
        self.tmp.cleanup()

    def connect(self, blob=None):
        pub = self.client.sandbox_public_token("ins_109508")
        token, item = self.client.exchange(pub)
        self.store.upsert_item(item, "sandbox", blob or self.cipher.encrypt(token), "ins_109508",
                               "First Platypus Bank", None, None, None)
        return token, item

    def rows(self, sql, args=()):
        return self.store.db.execute(sql, args).fetchall()

    def pages(self, *answers):
        """Plaid's next answers to /transactions/sync, in order. Works for the Rust program too (native_bank_sync.py)."""
        blank = dict(added=[], modified=[], removed=[], has_more=False, transactions_update_status="NOT_READY")
        return mock.patch.object(self.fake, "_sync", side_effect=[(200, {**blank, **a}) for a in answers])


class PlaidSync(PlaidSourceCase):
    def test_a_full_pass_stores_institutions_accounts_balances_and_transactions(self):
        self.fake.add(120)
        self.connect()
        out = self.src.sync(self.cfg)
        self.assertEqual(out, {"added": 120, "modified": 0, "removed": 0})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 120)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM accounts")[0][0], 2)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM balances")[0][0], 2)
        self.assertEqual([r[0] for r in self.rows("SELECT mask FROM accounts ORDER BY account_id")], ["3333", "0000"])
        row = self.rows("SELECT institution_name, last_sync_ok, cursor FROM items")[0]
        self.assertEqual((row[0], row[1], bool(row[2])), ("First Platypus Bank", 1, True))
        self.assertEqual(self.rows("SELECT ok, added FROM sync_runs")[0], (1, 120))

    def test_incomplete_page_or_stalled_cursor_preserves_the_last_good_read(self):
        self.fake.add(1)
        _, item = self.connect()
        self.src.sync(self.cfg)
        self.store.db.execute("UPDATE items SET bank_last_success='before'")
        cur = self.store.cursor(item)
        page = dict(added=[], modified=[], removed=[], has_more=False, next_cursor=cur)
        before = self.rows("SELECT * FROM balances")
        for bad in [{}, dict(page, added=None), dict(page, removed=[{}]), dict(page, modified=[{}]),
                    dict(page, has_more=1), dict(page, next_cursor=""), dict(page, has_more=True)]:
            with self.subTest(bad=bad), mock.patch.object(self.client, "sync_page", side_effect=[bad, page]) as get:
                with self.assertRaises(plaid_source.SourceError):
                    self.src.sync(self.cfg)
                self.assertEqual(get.call_count, 1)
                self.assertEqual(self.rows("SELECT cursor,bank_last_success,last_sync_ok FROM items"), [(cur, "before", 0)])
                self.assertEqual(self.rows("SELECT * FROM balances"), before)
                self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions"), [(1,)])
        self.fake.add(1)
        self.assertEqual(self.src.sync(self.cfg)["added"], 1)
        self.assertEqual(self.rows("SELECT last_sync_ok FROM items"), [(1,)])

    def test_a_new_bank_whose_history_is_not_ready_is_connected_not_failed(self):
        _, item = self.connect()
        with self.pages({"next_cursor": ""}):
            self.assertEqual(self.src.sync(self.cfg)["added"], 0)
        self.assertEqual(self.rows("SELECT last_sync_ok,last_error_code,cursor FROM items"), [(1, None, None)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM balances"), [(2,)])
        self.fake.add(3)
        self.assertEqual(self.src.sync(self.cfg)["added"], 3)
        # Waiting again, after the saved place was reset, must not clear what is stored.
        self.store.reset_cursor(item)
        with self.pages({"next_cursor": ""}):
            self.assertEqual(self.src.sync(self.cfg)["removed"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions"), [(3,)])

    def test_a_charge_removed_on_one_page_and_added_on_a_later_one_is_kept(self):
        row, other = self.fake.add(2)
        self.connect()
        self.src.sync(self.cfg)
        with self.pages({"removed": [{"transaction_id": t["transaction_id"]} for t in (row, other)], "has_more": True, "next_cursor": "x"},
                        {"added": [dict(row, amount=9)], "next_cursor": "y"}):
            self.src.sync(self.cfg)
        self.assertEqual(self.rows("SELECT transaction_id,amount_cents FROM transactions"), [(row["transaction_id"], 900)])

    def test_a_charge_changed_removed_and_added_again_ends_with_the_last_amount(self):
        row, = self.fake.add(1)
        self.connect()
        self.src.sync(self.cfg)
        with self.pages({"modified": [dict(row, amount=13)], "has_more": True, "next_cursor": "x"},
                        {"removed": [{"transaction_id": row["transaction_id"]}], "has_more": True, "next_cursor": "y"},
                        {"added": [dict(row, amount=40)], "next_cursor": "z"}):
            self.src.sync(self.cfg)
        self.assertEqual(self.rows("SELECT transaction_id,amount_cents FROM transactions"), [(row["transaction_id"], 4000)])

    def test_one_bank_that_cannot_be_saved_does_not_stop_the_next(self):
        self.fake.add(2)
        self.fake.access["x"] = "a_first"
        self.store.upsert_item("a_first", "sandbox", self.cipher.encrypt("x"), "ins", "First Bank", None, None, None)
        self.connect()
        self.store.db.execute("CREATE TRIGGER t BEFORE UPDATE ON items WHEN NEW.item_id='a_first' AND NEW.last_sync_at IS OLD.last_sync_at"
                              " BEGIN SELECT RAISE(ABORT,'full'); END")
        self.assertEqual(self.src.sync(self.cfg)["added"], 2)
        self.assertEqual(self.rows("SELECT ok,error_code FROM sync_runs ORDER BY id"), [(0, "SAVE_FAILED"), (1, None)])

    def test_missing_item_or_invalid_accounts_are_failed_runs(self):
        self.connect()
        for method, bad in [("item", {}), ("accounts", None), ("accounts", [{"account_id": "a"}])]:
            with self.subTest(method=method), mock.patch.object(self.client, method, return_value=bad):
                with self.assertRaises(plaid_source.SourceError):
                    self.src.sync(self.cfg)
                self.assertEqual(self.rows("SELECT cursor,bank_last_success,last_sync_ok FROM items"), [(None, None, 0)])
                self.assertEqual(self.rows("SELECT COUNT(*) FROM accounts"), [(0,)])

    def test_an_empty_body_or_invalid_json_is_not_a_page(self):
        for body in (b"", b"{"):
            with mock.patch.object(net, "_send", return_value=(200, body)), self.assertRaises(net.NetError):
                self.client.sync_page("synthetic", None)

    def test_page_and_time_limits_apply_across_the_whole_read(self):
        page = dict(added=[], modified=[], removed=[], has_more=True, next_cursor="b")
        with mock.patch.object(self.client, "sync_page", return_value=page) as get:
            with mock.patch.object(plaid, "MAX_SYNC_PAGES", 1), self.assertRaises(net.Incomplete):
                plaid.fetch_changes(self.client, "synthetic", "a", "i")
            self.assertEqual(get.call_count, 1)
            with mock.patch.object(plaid, "MAX_SYNC_SECONDS", 0), self.assertRaises(net.Incomplete):
                plaid.fetch_changes(self.client, "synthetic", "a", "i")
            self.assertEqual(get.call_count, 1)

    def test_a_second_pass_is_quiet_and_only_applies_what_changed(self):
        self.fake.add(60)
        self.connect()
        self.assertEqual(self.src.sync(self.cfg)["added"], 60)
        self.assertEqual(self.src.sync(self.cfg), {"added": 0, "modified": 0, "removed": 0})
        ids = sorted(self.fake.state())
        self.fake.add(7)
        self.fake.modify(ids[0], amount=1.23)
        self.fake.remove(ids[1])
        pending = self.fake.add(1, pending=True)[0]["transaction_id"]
        posted = self.fake.post_pending(pending)
        out = self.src.sync(self.cfg)
        self.assertEqual((out["added"], out["modified"], out["removed"]), (9, 1, 2))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 67)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions WHERE pending=1")[0][0], 0)
        self.assertEqual(self.rows("SELECT amount_cents FROM transactions WHERE transaction_id=?",
                                   (posted["transaction_id"],))[0][0], int(round(posted["amount"] * 100)))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions WHERE transaction_id=?", (ids[1],))[0][0], 0)

    def test_only_the_clients_own_env_is_synced(self):
        self.fake.add(5)
        self.connect()
        token, _ = self.client.exchange(self.client.sandbox_public_token("ins_109508"))
        self.store.upsert_item("item_prod", "production", self.cipher.encrypt(token), "ins", "Prod Bank", None, None, None)
        self.store.upsert_item("item_sfn", "simplefin", self.cipher.encrypt(token), "ins", "Other", None, None, None)
        out = self.src.sync(self.cfg)
        self.assertEqual(out["added"], 5)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions WHERE item_id='item_prod'")[0][0], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions WHERE item_id='item_sfn'")[0][0], 0)

    def test_a_bank_that_refuses_records_the_failure_and_syncs_nothing(self):
        self.connect()
        self.client.item = mock.Mock(side_effect=net.PlaidError(400, {"error_code": "ITEM_LOGIN_REQUIRED"}, "/item/get"))
        with self.assertRaises(plaid_source.SourceError):
            self.src.sync(self.cfg)
        self.assertEqual(tuple(self.rows("SELECT last_sync_ok, last_error_code FROM items")[0]),
                         (0, "ITEM_LOGIN_REQUIRED"))
        self.assertEqual(tuple(self.rows("SELECT ok, error_code FROM sync_runs")[0]), (0, "ITEM_LOGIN_REQUIRED"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)
        self.assertTrue(list((self.data_dir / "failed").glob("*.json")))

    def test_a_healthy_bank_still_syncs_when_another_credential_cannot_be_read(self):
        self.fake.add(5)
        self.connect()
        self.store.upsert_item("item_broken", "sandbox", crypto.PREFIX + "bogus", "ins", "Other Bank", None, None, None)
        out = self.src.sync(self.cfg)
        self.assertEqual(out["added"], 5)
        self.assertEqual(self.rows("SELECT last_error_code FROM items WHERE item_id='item_broken'")[0][0], "TOKEN_UNREADABLE")


class PlaidGuards(PlaidSourceCase):
    def test_a_plaintext_token_is_refused_and_nothing_leaves_the_machine(self):
        self.connect(blob="plaid-access-token-synthetic")
        self.fake.requests.clear()
        with self.assertRaises(plaid_source.SourceError) as cm:
            self.src.sync(self.cfg)
        self.assertIn("TOKEN_UNREADABLE", str(cm.exception))
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)
        self.assertEqual(self.rows("SELECT last_error_code FROM items")[0][0], "TOKEN_UNREADABLE")

    def test_the_stored_credential_stays_encrypted_and_never_shows_up_in_the_run(self):
        self.fake.add(3)
        token, _ = self.connect()
        out = self.src.sync(self.cfg)
        blob = self.rows("SELECT token_item FROM items")[0][0]
        self.assertTrue(blob.startswith(crypto.PREFIX))
        self.assertEqual(self.cipher.decrypt(blob), token)
        self.assertNotIn(token, json.dumps(out) + json.dumps([tuple(r) for r in self.rows("SELECT * FROM sync_runs")]))

    def test_no_connections_is_a_quiet_no_op(self):
        self.assertEqual(self.src.sync(self.cfg), {"added": 0, "modified": 0, "removed": 0})
        self.assertEqual(self.fake.requests, [])

    def test_missing_keys_are_a_config_error_that_never_echoes_a_secret(self):
        with mock.patch.dict(os.environ, {"HOME": self.tmp.name}):
            os.environ.pop("PLAID_CLIENT_ID", None)
            os.environ.pop("PLAID_ENV", None)
            with self.assertRaises(SourceNotConfigured) as cm:
                plaid_source.PlaidSource(secrets=EnvSecretStore({})).sync(self.cfg)
            self.assertIn("sync process", str(cm.exception))
            os.environ["PLAID_CLIENT_ID"] = fakeplaid.CLIENT_ID
            with self.assertRaises(SourceNotConfigured) as cm:
                plaid_source.PlaidSource(secrets=EnvSecretStore({})).sync(self.cfg)
        self.assertIn("PLAID_SECRET", str(cm.exception))
        self.assertNotIn(fakeplaid.SECRET, str(cm.exception))

    def test_the_key_and_the_client_come_from_the_environment(self):
        src = plaid_source.PlaidSource(secrets=EnvSecretStore({crypto.KEY_NAME: KEY}))
        self.assertEqual(src.cipher().decrypt(self.cipher.encrypt("t")), "t")
        with mock.patch.dict(os.environ, {"PLAID_CLIENT_ID": fakeplaid.CLIENT_ID, "PLAID_ENV": "sandbox"}):
            client = plaid_source.PlaidSource(secrets=EnvSecretStore({"PLAID_SECRET": fakeplaid.SECRET})).client()
        self.assertEqual((client.env, client._auth["client_id"]), ("sandbox", fakeplaid.CLIENT_ID))


if __name__ == "__main__":
    unittest.main()
