
import json
import threading
import time
import unittest
from unittest import mock

from moneyhub_oss import connections as conns
from moneyhub_oss.sources import crypto, linkjob, net
from tests.test_sources_plaid import PlaidSourceCase


class WrongItem:
    def __init__(self, inner, item_id):
        self._inner = inner
        self._item_id = item_id

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def exchange(self, token):
        access, _ = self._inner.exchange(token)
        return access, self._item_id


class RaisingAccounts:
    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def accounts(self, access):
        raise RuntimeError("the bank refused to list accounts")


class LinkWorkerCase(PlaidSourceCase):
    def setUp(self):
        super().setUp()
        self.cfg = type(self.cfg)(data_dir=self.root / "hub", bank_db=self.db_path, pin=None, no_auth=True)
        (self.root / "hub").mkdir(mode=0o700, exist_ok=True)
        self.worker = linkjob.LinkWorker(self.cfg, client=self.client, cipher=self.cipher, wait_seconds=5)

    def request(self, mode="add_accounts", **extra):
        rid = "lr_20300101T000000_abcd"
        body = {"id": rid, "mode": mode, "item_id": None, "requested_at": "2030-01-01T00:00:00+00:00", **extra}
        conns.write_json(self.worker.dir / "request.json", body)
        return rid

    def state(self):
        return conns.read_json(self.worker.dir / "state.json") or {}

    def wait_for(self, want, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.state()
            if st.get("state") in want:
                return st
            time.sleep(0.02)
        self.fail(f"state never reached {want}: {self.state()}")

    def in_background(self):
        t = threading.Thread(target=self.worker.once, kwargs={"poll": 0.02})
        t.start()
        return t


class LinkWorkerOneShot(LinkWorkerCase):
    def test_add_accounts_end_to_end_through_the_request_and_result_files(self):
        token, item = self.connect()
        self.fake.add(12)
        rid = self.request(item_id=item, institution="c_" + item[:4])
        t = self.in_background()
        st = self.wait_for(("ready",))
        self.assertEqual(st["id"], rid)
        self.assertTrue(st["link_token"].startswith("link-sandbox-"))
        self.assertTrue(st["expires_at"])
        self.assertEqual([b for b in self.fake.link_bodies if "access_token" in b][-1]["access_token"], token)
        pub = self.client.sandbox_public_token("ins_109508")
        conns.write_json(self.worker.dir / "result.json",
                        {"id": rid, "public_token": pub, "institution_id": "ins_109508", "institution_name": "First Platypus Bank"})
        t.join(5)
        st = self.wait_for(("done",))
        self.assertEqual(st["result"]["new_accounts"], 2)
        self.assertEqual(st["result"]["transactions_added"], 12)
        self.assertFalse((self.worker.dir / "request.json").exists())
        self.assertFalse((self.worker.dir / "result.json").exists())
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 12)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM items WHERE last_sync_ok=1")[0][0], 1)

    def test_add_bank_opens_a_link_token_without_a_stored_credential(self):
        self.fake.add(1)
        rid = self.request(mode="add_bank")
        t = self.in_background()
        self.wait_for(("ready",))
        self.assertNotIn("access_token", self.fake.link_bodies[-1])
        conns.write_json(self.worker.dir / "result.json", {"id": rid, "public_token": self.client.sandbox_public_token("ins_109508")})
        t.join(5)
        self.wait_for(("done",))
        row = self.rows("SELECT env, token_item, institution_name FROM items")[0]
        self.assertEqual(row[0], "sandbox")
        self.assertTrue(row[1].startswith(crypto.PREFIX))
        self.assertTrue(self.cipher.decrypt(row[1]).startswith("access-"))

    def test_exit_cancels_without_storing_anything(self):
        _, item = self.connect()
        rid = self.request(item_id=item)
        t = self.in_background()
        self.wait_for(("ready",))
        conns.write_json(self.worker.dir / "exit.json", {"id": rid, "error_code": None})
        t.join(5)
        self.assertEqual(self.state()["state"], "cancelled")
        self.assertFalse((self.worker.dir / "exit.json").exists())

    def test_a_failed_link_records_the_banks_error_code(self):
        _, item = self.connect()
        rid = self.request(item_id=item)
        t = self.in_background()
        self.wait_for(("ready",))
        conns.write_json(self.worker.dir / "exit.json", {"id": rid, "error_code": "INVALID_MFA"})
        t.join(5)
        self.assertEqual((self.state()["state"], self.state()["error"]), ("failed", "INVALID_MFA"))

    def test_a_bad_public_token_never_reaches_the_store(self):
        _, item = self.connect()
        rid = self.request(item_id=item)
        t = self.in_background()
        self.wait_for(("ready",))
        conns.write_json(self.worker.dir / "result.json", {"id": rid, "public_token": "public-sandbox-nope"})
        t.join(5)
        st = self.state()
        self.assertEqual(st["state"], "failed")
        self.assertIn("public token", st["error"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_a_failure_after_the_exchange_still_keeps_the_encrypted_item(self):
        self.fake.add(3)
        rid = self.request(mode="add_bank")
        worker = linkjob.LinkWorker(self.cfg, client=RaisingAccounts(self.client), cipher=self.cipher, wait_seconds=5)
        t = threading.Thread(target=worker.once, kwargs={"poll": 0.02})
        t.start()
        self.wait_for(("ready",))
        pub = self.client.sandbox_public_token("ins_109508")
        conns.write_json(worker.dir / "result.json",
                         {"id": rid, "public_token": pub, "institution_id": "ins_109508", "institution_name": "First Platypus Bank"})
        t.join(5)
        rows = self.rows("SELECT env, token_item FROM items")
        self.assertEqual(len(rows), 1)
        env, blob = rows[0]
        self.assertEqual(env, "sandbox")
        self.assertTrue(blob.startswith(crypto.PREFIX))
        self.assertTrue(self.cipher.decrypt(blob).startswith("access-"))
        self.assertEqual(self.rows("SELECT ok, error_code FROM sync_runs")[0][0], 0)

    def test_a_failed_reconnect_keeps_the_last_successful_bank_state(self):
        token, item = self.connect()
        self.store.db.execute(
            "UPDATE items SET bank_last_success=?, institution_id=?, institution_name=? WHERE item_id=?",
            ("2030-01-01T00:00:00+00:00", "ins_before", "Bank Before", item))
        rid = self.request(item_id=item)
        worker = linkjob.LinkWorker(self.cfg, client=RaisingAccounts(self.client), cipher=self.cipher, wait_seconds=5)
        t = threading.Thread(target=worker.once, kwargs={"poll": 0.02})
        t.start()
        self.wait_for(("ready",))
        pub = self.client.sandbox_public_token("ins_109508")
        conns.write_json(worker.dir / "result.json",
                         {"id": rid, "public_token": pub, "institution_id": "ins_after",
                          "institution_name": "Bank After"})
        t.join(5)
        row = self.rows("SELECT bank_last_success, institution_id, institution_name, bank_last_failure, "
                        "token_item FROM items")[0]
        self.assertEqual(row[:3], ("2030-01-01T00:00:00+00:00", "ins_before", "Bank Before"))
        self.assertIsNone(row[3])
        self.assertNotEqual(self.cipher.decrypt(row[4]), token)
        self.assertEqual(self.state()["state"], "failed")

    def test_an_add_accounts_link_for_another_item_is_refused(self):
        _, item = self.connect()
        self.fake.add(3)
        rid = self.request(item_id=item)
        worker = linkjob.LinkWorker(self.cfg, client=WrongItem(self.client, "item_other"), cipher=self.cipher, wait_seconds=5)
        t = threading.Thread(target=worker.once, kwargs={"poll": 0.02})
        t.start()
        self.wait_for(("ready",))
        pub = self.client.sandbox_public_token("ins_109508")
        conns.write_json(worker.dir / "result.json",
                         {"id": rid, "public_token": pub, "institution_id": "ins_109508", "institution_name": "First Platypus Bank"})
        t.join(5)
        st = self.state()
        self.assertEqual(st["state"], "failed")
        self.assertIn("different bank connection", st["error"])

    def test_an_unexpected_failure_still_records_a_failed_state(self):
        self.request(mode="add_bank")
        with mock.patch.object(linkjob.LinkWorker, "_run", side_effect=RuntimeError("boom")):
            self.assertEqual(self.worker.once(), "failed")
        self.assertEqual((self.state()["state"], self.state()["error"]), ("failed", "RuntimeError"))

    def test_two_workers_one_request_exactly_one_claims_it(self):
        self.request()
        w1 = linkjob.LinkWorker(self.cfg, client=self.client, cipher=self.cipher)
        w2 = linkjob.LinkWorker(self.cfg, client=self.client, cipher=self.cipher)
        real = conns.read_json

        def slow(path):
            time.sleep(0.2)
            return real(path)

        results = []
        barrier = threading.Barrier(2)

        def run(w):
            barrier.wait()
            results.append(w.once())

        with mock.patch.object(linkjob.LinkWorker, "_run", return_value="done"), \
                mock.patch("moneyhub_oss.connections.read_json", side_effect=slow):
            t1 = threading.Thread(target=run, args=(w1,))
            t2 = threading.Thread(target=run, args=(w2,))
            t1.start()
            t2.start()
            t1.join(5)
            t2.join(5)
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertFalse((self.worker.dir / "request.json").exists())

    def test_a_request_for_a_connection_that_is_not_in_the_store_fails_cleanly(self):
        self.request(item_id="item_gone")
        self.assertEqual(self.worker.once(), "failed")
        self.assertEqual(self.state()["state"], "failed")
        self.assertIn("not in the bank store", self.state()["error"])

    def test_a_malformed_request_is_refused(self):
        conns.write_json(self.worker.dir / "request.json", {"id": "lr_x", "mode": "nope"})
        self.assertEqual(self.worker.once(), "failed")
        self.assertIn("malformed", self.state()["error"])

    def test_an_idle_worker_does_nothing(self):
        self.assertIsNone(self.worker.once())
        self.assertEqual(self.state(), {})

    def test_the_window_closing_records_expiry(self):
        _, item = self.connect()
        self.worker.wait_seconds = 0.2
        self.request(item_id=item)
        self.assertEqual(self.worker.once(), "expired")
        self.assertEqual(self.state()["state"], "expired")

    def test_a_plaintext_credential_stops_the_prepare_step(self):
        _, item = self.connect(blob="plaid-access-token-synthetic")
        self.request(item_id=item)
        self.assertEqual(self.worker.once(), "failed")
        self.assertIn("not encrypted", self.state()["error"])

    def test_nothing_the_web_can_read_carries_the_bank_credential(self):
        token, item = self.connect()
        rid = self.request(item_id=item)
        t = self.in_background()
        self.wait_for(("ready",))
        raw = json.dumps(self.state())
        self.assertNotIn(token, raw)
        pub = self.client.sandbox_public_token("ins_109508")
        conns.write_json(self.worker.dir / "result.json", {"id": rid, "public_token": pub})
        t.join(5)
        self.wait_for(("done",))
        self.assertNotIn(token, json.dumps(self.state()))


class LinkWorkerPageMode(LinkWorkerCase):
    def test_the_worker_serves_the_page_itself_and_finishes_the_request(self):
        import urllib.request
        _, item = self.connect()
        self.fake.add(3)
        self.request(item_id=item)
        urls = []
        worker = linkjob.LinkWorker(self.cfg, client=self.client, cipher=self.cipher, wait_seconds=5,
                                    page_mode=True, page_bind="127.0.0.1", on_ready=urls.append)
        t = threading.Thread(target=worker.once, kwargs={"poll": 0.02})
        t.start()
        for _ in range(250):
            if urls:
                break
            time.sleep(0.02)
        self.assertTrue(urls, "the link page never came up")
        with urllib.request.urlopen(urls[0], timeout=5) as r:
            page = r.read().decode()
        self.assertIn("link-initialize.js", page)
        nonce = json.loads(page.split('type="application/json">', 1)[1].split("</script>", 1)[0])["nonce"]
        pub = self.client.sandbox_public_token("ins_109508")
        req = urllib.request.Request(urls[0] + "/done", method="POST", data=json.dumps(
            {"nonce": nonce, "public_token": pub, "institution": "ins_109508"}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 200)
        t.join(5)
        self.assertEqual(self.state()["state"], "done")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 3)


if __name__ == "__main__":
    unittest.main()
