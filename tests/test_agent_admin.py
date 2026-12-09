from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss import fixture
from moneyhub_oss.agents import tokens
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from tests.test_agent_api import AgentCase

AS_OF = date(2030, 6, 15)


class Admin(AgentCase):
    def issue_token(self, label="admin test", specs=(("accounts", "read"),), ttl=30):
        return tokens.issue(self.hub, label, specs, ttl)

    def test_the_owner_can_issue_list_and_revoke_a_token(self):
        st, made, _ = self.req("POST", "/api/agents/tokens",
                               {"label": "laptop", "scopes": [{"data_type": "accounts", "mode": "read"}], "ttl_days": 7})
        self.assertEqual(st, 201)
        self.assertTrue(made["token"].startswith("mha_"))
        self.assertTrue(made["shown_once"])
        self.assertIsNotNone(made["expires_at"])
        self.assertEqual(made["scopes"], [{"data_type": "accounts", "mode": "read", "accounts": [],
                                           "date_from": None, "date_to": None, "redaction": "masked"}])
        st, listing, _ = self.req("GET", "/api/agents/tokens")
        self.assertEqual(st, 200)
        item = next(t for t in listing["tokens"] if t["id"] == made["id"])
        self.assertEqual(item["label"], "laptop")
        self.assertNotIn("token", item)
        self.assertNotIn("token_hash", json.dumps(listing))
        self.assertNotIn(made["token"], json.dumps(listing))
        st, body, _ = self.req("POST", f"/api/agents/tokens/{made['id']}/revoke", {})
        self.assertEqual((st, body["id"]), (200, made["id"]))
        st, _, _ = self.req("GET", "/api/agent/v1/tools", headers=self.bearer(made["token"]))
        self.assertEqual(st, 401)
        st, _, _ = self.req("POST", "/api/agents/tokens/999999/revoke", {})
        self.assertEqual(st, 404)

    def test_issue_rejects_bad_labels_scopes_and_ttls(self):
        bad = [
            {"label": "", "scopes": [{"data_type": "accounts", "mode": "read"}]},
            {"label": "l", "scopes": []},
            {"label": "l", "scopes": [{"data_type": "audit", "mode": "read"}]},
            {"label": "l", "scopes": [{"data_type": "secrets", "mode": "read"}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "delete"}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read", "accounts": "acc_chk"}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read", "date_from": "nope"}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read", "date_from": "2030-06-30",
                                       "date_to": "2030-06-01"}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read", "redaction": "none"}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read", "extra": 1}]},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read"}], "ttl_days": 0},
            {"label": "l", "scopes": [{"data_type": "transactions", "mode": "read"}], "ttl_days": "7"},
            {"label": "x" * 41, "scopes": [{"data_type": "transactions", "mode": "read"}]},
        ]
        for body in bad:
            with self.subTest(body=body):
                st, answer, _ = self.req("POST", "/api/agents/tokens", body)
                self.assertEqual(st, 400, answer)

    def test_an_agent_bearer_gets_no_owner_route(self):
        tok = self.issue_token("escalation", [("transactions", "write")])
        before = len(self.req("GET", "/api/agents/tokens")[1]["tokens"])
        calls = [("GET", "/api/agents/tokens", None),
                 ("POST", "/api/agents/tokens", {"label": "x", "scopes": [{"data_type": "accounts", "mode": "read"}]}),
                 ("POST", f"/api/agents/tokens/{tok['id']}/revoke", {}),
                 ("GET", "/api/agents/audit?limit=1", None)]
        for method, path, body in calls:
            with self.subTest(path=path):
                st, _, _ = self.req(method, path, body, headers=self.bearer(tok["token"]))
                self.assertIn(st, (401, 403))
        st, listing, _ = self.req("GET", "/api/agents/tokens")
        self.assertEqual(len(listing["tokens"]), before)
        self.assertIsNone(self.hub.execute("SELECT revoked_at FROM agent_tokens WHERE id=?", (tok["id"],)).fetchone()["revoked_at"])

    def test_audit_is_newest_first_pages_back_and_reports_the_chain(self):
        tok = self.issue_token("audited")
        for _ in range(3):
            st, _, _ = self.call(tok["token"], "list_accounts")
            self.assertEqual(st, 200)
        st, page, _ = self.req("GET", "/api/agents/audit?limit=2")
        self.assertEqual(st, 200)
        self.assertEqual(len(page["items"]), 2)
        self.assertTrue(page["verify_chain"])
        self.assertGreater(page["items"][0]["id"], page["items"][1]["id"])
        self.assertEqual(page["next_before"], page["items"][-1]["id"])
        st, older, _ = self.req("GET", f"/api/agents/audit?limit=2&before={page['next_before']}")
        self.assertEqual(st, 200)
        self.assertTrue(all(row["id"] < page["next_before"] for row in older["items"]))
        for query in ("limit=0", "limit=201", "before=0"):
            st, _, _ = self.req("GET", "/api/agents/audit?" + query)
            self.assertEqual(st, 400)
        row = self.hub.execute("SELECT id, tool FROM agent_audit ORDER BY id DESC LIMIT 1").fetchone()
        self.hub.execute("UPDATE agent_audit SET tool=? WHERE id=?", ("tampered", row["id"]))
        st, broken, _ = self.req("GET", "/api/agents/audit?limit=1")
        self.assertEqual(st, 200)
        self.assertFalse(broken["verify_chain"])
        self.hub.execute("UPDATE agent_audit SET tool=? WHERE id=?", (row["tool"], row["id"]))
        st, fixed, _ = self.req("GET", "/api/agents/audit?limit=1")
        self.assertTrue(fixed["verify_chain"])

    def test_the_agents_page_is_served_and_uses_text_not_inner_html(self):
        st, body, headers = self.req("GET", "/agents")
        self.assertEqual(st, 200)
        self.assertIn(b"AI assistants", body)
        self.assertTrue(headers["content-type"].startswith("text/html"))
        self.assertIn("content-security-policy", headers)
        st, script, headers = self.req("GET", "/agents.js")
        self.assertEqual(st, 200)
        self.assertTrue(headers["content-type"].startswith("text/javascript"))
        self.assertNotIn(b"innerHTML", script)
        st, _, _ = self.req("GET", "/agents.html")
        self.assertEqual(st, 200)


class RateSetting(unittest.TestCase):
    def test_moneyhub_agent_rate_sets_the_per_token_budget(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        money = root / "money.sqlite"
        fixture.build(money, AS_OF)
        env = {"MONEYHUB_AGENT_RATE": "2", "MONEYHUB_TODAY": AS_OF.isoformat()}
        with mock.patch.dict(os.environ, env):
            cfg = Config(bank_db=money, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0,
                         bank_source="demo")
            self.assertEqual(cfg.agent_rate, 2)
            srv = make_server(cfg)
        srv_port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            tok = tokens.issue(srv.app.hub.hub, "small", [("accounts", "read")], 30)
            for _ in range(2):
                self.assertEqual(self._req(srv_port, "POST", "/api/agent/v1/call/list_accounts",
                                           {}, {"Authorization": f"Bearer {tok['token']}"})[0], 200)
            st, body, headers = self._req(srv_port, "POST", "/api/agent/v1/call/list_accounts",
                                          {}, {"Authorization": f"Bearer {tok['token']}"})
            self.assertEqual(st, 429)
            self.assertIn("retry-after", headers)
        finally:
            srv.shutdown()
            srv.server_close()
            srv.app.hub.close()
            tmp.cleanup()

    def test_a_non_positive_rate_is_refused(self):
        tmp = tempfile.TemporaryDirectory()
        for value in ("0", "-1", "many"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"MONEYHUB_AGENT_RATE": value}):
                with self.assertRaises(SystemExit):
                    Config(data_dir=Path(tmp.name) / "hub", pin=None, no_auth=True)
        tmp.cleanup()

    def _req(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        head = {"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
        head.update(headers or {})
        conn.request(method, path, body=json.dumps(body or {}), headers=head)
        response = conn.getresponse()
        data = response.read()
        payload = json.loads(data) if (response.getheader("Content-Type") or "").startswith("application/json") else data
        out = (response.status, payload, {k.lower(): v for k, v in response.getheaders()})
        conn.close()
        return out


if __name__ == "__main__":
    unittest.main()
