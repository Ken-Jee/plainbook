
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss import connections as conns
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from moneyhub_oss.sources import crypto, linkjob, net, plaid, store as bankstore
from tests import fakeplaid

AS_OF = date(2030, 6, 15)
KEY = crypto.TokenCipher.generate_key()


class WebLinkToPlaid(unittest.TestCase):

    def setUp(self):
        self.fake = fakeplaid.FakePlaid().start()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bank_dir = root / "bank"
        self.bank_dir.mkdir(mode=0o700)
        self.store = bankstore.Store(self.bank_dir)
        self.cipher = crypto.TokenCipher(KEY)
        self.plaid_client = plaid.Plaid("sandbox", fakeplaid.CLIENT_ID, fakeplaid.SECRET)
        self.env = mock.patch.dict(os.environ, {
            net.LOOPBACK_TEST_FLAG: "1",
            net.TEST_URL_ENV: self.fake.url,
            "PLAID_ENV": "sandbox",
            "PLAID_CLIENT_ID": fakeplaid.CLIENT_ID,
            "PLAID_SECRET": fakeplaid.SECRET,
            crypto.KEY_NAME: KEY,
            "MONEYHUB_LINK_HELPER": "1",
            "MONEYHUB_TODAY": AS_OF.isoformat(),
        })
        self.env.start()
        self.cfg = Config(bank_db=self.bank_dir / bankstore.DB_NAME, data_dir=root / "hub", pin=None,
                          no_auth=True, bind="127.0.0.1", port=0, bank_source="plaid")
        self.srv = make_server(self.cfg)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.app.hub.close()
        self.env.stop()
        self.store.close()
        self.fake.stop()
        self.tmp.cleanup()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        h = {"Sec-Fetch-Site": "same-origin"}
        if body is not None:
            h["Content-Type"] = "application/json"
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        ctype = r.getheader("Content-Type") or ""
        c.close()
        return r.status, (json.loads(raw) if ctype.startswith("application/json") else raw)

    def seed_bank(self):
        token, item = self.plaid_client.exchange(self.plaid_client.sandbox_public_token(fakeplaid.INSTITUTION))
        self.store.upsert_item(item, "sandbox", self.cipher.encrypt(token), fakeplaid.INSTITUTION,
                               fakeplaid.INSTITUTION_NAME, None, None, None)
        self.store.upsert_accounts(item, self.plaid_client.accounts(token), bankstore.now())
        return token, item

    def wait_state(self, want, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _, c = self.req("GET", "/api/connections")
            if c["link"]["state"] in want:
                return c
            time.sleep(0.05)
        self.fail(f"state never reached {want}: {c['link']}")

    def test_the_web_asks_and_the_sync_process_completes_the_link(self):
        token, item = self.seed_bank()
        self.fake.add(9)
        inst = conns.opaque("c", item)
        st, link = self.req("POST", "/api/connections/link", {"mode": "add_accounts", "institution": inst})
        self.assertEqual((st, link["state"]), (202, "requested"))

        worker = linkjob.LinkWorker(self.cfg)
        t = threading.Thread(target=worker.once, kwargs={"poll": 0.02})
        t.start()
        c = self.wait_state(("ready",))
        rid = c["link"]["id"]
        self.assertTrue(c["link"]["link_token"].startswith("link-sandbox-"))
        self.assertEqual([b for b in self.fake.link_bodies if "access_token" in b][-1]["access_token"], token)

        pub = self.plaid_client.sandbox_public_token(fakeplaid.INSTITUTION)
        st, _ = self.req("POST", f"/api/connections/link/{rid}/result",
                         {"public_token": pub, "institution": {"institution_id": fakeplaid.INSTITUTION,
                                                               "name": fakeplaid.INSTITUTION_NAME}})
        self.assertEqual(st, 200)
        c = self.wait_state(("done",))
        t.join(5)
        self.assertEqual(c["link"]["result"]["transactions_added"], 9)
        self.assertNotIn("link_token", c["link"])
        raw = json.dumps(c)
        self.assertNotIn(token, raw)
        self.assertNotIn("access-sandbox-", raw)

        rows = self.store.db.execute("SELECT token_item FROM items").fetchall()
        self.assertTrue(all(blob.startswith(crypto.PREFIX) for (blob,) in rows))
        self.assertNotIn(token.encode(), (self.bank_dir / bankstore.DB_NAME).read_bytes())
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM items WHERE last_sync_ok=1").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 9)

    def test_a_link_request_when_the_sync_process_has_no_keys_fails_without_leaking(self):
        self.seed_bank()
        with mock.patch.dict(os.environ, {"PLAID_CLIENT_ID": "", crypto.KEY_NAME: ""}):
            st, link = self.req("POST", "/api/connections/link", {"mode": "add_accounts"})
            self.assertEqual(st, 202)
            self.assertEqual(linkjob.LinkWorker(self.cfg).once(), "failed")
        c = self.wait_state(("failed",))
        self.assertIn("sync process", c["link"]["error"])
        self.assertNotIn(KEY, json.dumps(c))


if __name__ == "__main__":
    unittest.main()
