from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from urllib.parse import quote

from moneyhub_oss import connections as conns, fixture, hubdb
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from tests.test_api import AS_OF, ServerCase

from tests.fakelink import FakeHelper

PUBLIC = "public-sandbox-12345678-1234-1234-1234-123456789abc"


class Connections(ServerCase):
    @classmethod
    def setUpClass(cls):
        os.environ["MONEYHUB_LINK_HELPER"] = "1"
        super().setUpClass()
        cls.cfg = cls.srv.app.cfg

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("MONEYHUB_LINK_HELPER", None)
        super().tearDownClass()

    def setUp(self):
        self.srv.app.hub.hub.execute("DELETE FROM link_requests")
        self.srv.app.hub.hub.execute("DELETE FROM settings WHERE key=?", (conns.COST_SETTING,))
        d = conns.link_dir(self.cfg.data_dir)
        for f in d.iterdir():
            f.unlink()

    def wait_state(self, want, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _, c, _ = self.req("GET", "/api/connections")
            if c["link"]["state"] in want:
                return c
            time.sleep(0.05)
        self.fail(f"state never reached {want}: {c['link']}")

    def test_lists_the_bank_with_opaque_ids_and_no_token_names(self):
        st, c, _ = self.req("GET", "/api/connections")
        self.assertEqual(st, 200)
        self.assertEqual(len(c["institutions"]), 1)
        inst = c["institutions"][0]
        self.assertTrue(inst["id"].startswith("c_") and all(a["id"].startswith("a_") for a in inst["accounts"]))
        self.assertEqual(inst["status"], "ok")
        self.assertEqual(inst["actions"], ["add_accounts"])
        import sqlite3
        con = sqlite3.connect(self.money_db)
        n = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        con.close()
        self.assertEqual(len(inst["accounts"]), n)
        raw = json.dumps(c)
        self.assertNotIn("plaid-access-token", raw)
        self.assertNotIn("item-", raw)
        self.assertEqual(c["link"], {"state": "idle"})
        self.assertEqual(c["cost"]["add_accounts"]["monthly_cents"], 0)
        self.assertEqual((c["cost"]["add_bank"]["confirmed"], c["cost"]["add_bank"]["available"], c["cost"]["add_bank"]["label"]),
                         (False, False, "Choose your Plaid plan"))
        self.assertNotIn("Free", c["cost"]["add_bank"]["text"])
        self.assertTrue(all(s["url"].startswith("https://plaid.com/") and s["fetched_at"] for s in c["cost"]["sources"]))

    def test_add_accounts_end_to_end_with_the_fake_helper(self):
        helper = FakeHelper(self.cfg.data_dir, self.money_db, step=0.05)
        inst = self.req("GET", "/api/connections")[1]["institutions"][0]["id"]
        st, link, _ = self.req("POST", "/api/connections/link", {"mode": "add_accounts", "institution": inst})
        self.assertEqual((st, link["state"], link["institution"]), (202, "requested", inst))
        req = json.loads((conns.link_dir(self.cfg.data_dir) / "request.json").read_text())
        self.assertEqual(req["item_id"], "item_synthetic_01")
        self.assertEqual(oct((conns.link_dir(self.cfg.data_dir) / "request.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_accounts"})[0], 409)
        t = threading.Thread(target=helper.once, kwargs={"timeout": 10})
        t.start()
        c = self.wait_state(("ready",))
        self.assertTrue(c["link"]["link_token"].startswith("link-fake-"))
        rid = c["link"]["id"]
        self.assertEqual(self.req("POST", f"/api/connections/link/{rid}/result", {"public_token": "nope"})[0], 400)
        st, _, _ = self.req("POST", f"/api/connections/link/{rid}/result",
                            {"public_token": PUBLIC, "accounts": [{"name": "Car loan", "mask": "0001", "type": "loan", "subtype": "auto"}]})
        self.assertEqual(st, 200)
        c = self.wait_state(("done",))
        t.join()
        self.assertNotIn("link_token", c["link"])
        self.assertEqual(c["link"]["result"]["new_accounts"], 1)
        self.assertEqual(len(c["institutions"][0]["accounts"]), 4)
        row = self.srv.app.hub.hub.execute("SELECT state, result FROM link_requests WHERE id=?", (rid,)).fetchone()
        self.assertEqual(row["state"], "done")
        self.assertEqual(self.req("POST", f"/api/connections/link/{rid}/result", {"public_token": PUBLIC})[0], 409)

    def record_plan(self, plan: str, used: int, at: str = "2000-01-01T00:00:00+00:00"):
        hubdb.set_setting(self.srv.app.hub.hub, conns.COST_SETTING, json.dumps({"plaid_plan": plan, "production_items_used": used, "recorded_at": at}))
        self.srv.app.hub._bump()

    def served(self) -> dict:
        return self.req("GET", "/api/connections")[1]["cost"]["add_bank"]

    def test_a_new_bank_needs_the_cost_confirmation_and_records_it(self):
        self.record_plan("trial", 1)
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_bank"})[0], 400)
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True})[0], 400)
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": "yes", "cost_text": "x"})[0], 400)
        text = self.served()["text"]
        self.assertTrue(text.startswith("Free on your Plaid Trial plan") and "(1 used;" in text, text)
        st, link, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": text})
        self.assertEqual(st, 202)
        row = self.srv.app.hub.hub.execute("SELECT * FROM link_requests WHERE id=?", (link["id"],)).fetchone()
        self.assertTrue(row["cost_confirmed_at"])
        self.assertEqual(row["cost_text"], text)
        req = json.loads((conns.link_dir(self.cfg.data_dir) / "request.json").read_text())
        self.assertEqual((req["mode"], bool(req["cost_confirmed_at"]), req["item_id"]), ("add_bank", True, None))

    def test_no_recorded_plan_means_add_a_bank_is_off_and_the_rest_stays_on(self):
        c = self.served()
        self.assertEqual((c["confirmed"], c["available"], c["plan"], c["monthly_cents"]), (False, False, None, None))
        for text in (c["text"], "Free on your Plaid Trial plan; uses 1 of 10 bank connections (1 used)", "x"):
            st, body, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": text})
            self.assertEqual((st, body["error"]), (409, "choose your Plaid plan first"))
        self.assertIsNone(self.srv.app.hub.hub.execute("SELECT 1 FROM link_requests").fetchone())
        self.assertFalse((conns.link_dir(self.cfg.data_dir) / "request.json").exists())
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_accounts"})[0], 202)
        self.srv.app.hub.hub.execute("UPDATE link_requests SET state='cancelled'")
        (conns.link_dir(self.cfg.data_dir) / "request.json").unlink()
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "reconnect"})[0], 202)
        for bad in ('{"plaid_plan": "trial"}', '{"plaid_plan": "free", "production_items_used": 1, "recorded_at": "x"}',
                    '{"plaid_plan": "trial", "production_items_used": "1", "recorded_at": "x"}', "not json"):
            hubdb.set_setting(self.srv.app.hub.hub, conns.COST_SETTING, bad)
            self.assertFalse(self.served()["confirmed"], bad)

    def test_a_recorded_count_outside_0_to_1000_or_not_an_integer_is_no_record(self):
        for used in (-1, -9, 1001, True, False, 1.0, "3", None):
            hubdb.set_setting(self.srv.app.hub.hub, conns.COST_SETTING,
                              json.dumps({"plaid_plan": "trial", "production_items_used": used, "recorded_at": "2000-01-01T00:00:00+00:00"}))
            self.assertIsNone(conns.recorded_plan(self.srv.app.hub.hub), used)
            self.assertFalse(self.served()["confirmed"], used)
        for used in (0, 1000):
            self.record_plan("trial", used)
            self.assertEqual(conns.recorded_plan(self.srv.app.hub.hub)["production_items_used"], used)

    def test_the_sentence_comes_from_the_recorded_plan(self):
        self.record_plan("trial", 4)
        c = self.served()
        self.assertEqual((c["confirmed"], c["available"], c["plan"], c["monthly_cents"], c["items_used"]), (True, True, "trial", 0, 4))
        self.assertIn("(4 used;", c["text"])
        self.record_plan("paid", 12)
        c = self.served()
        self.assertEqual((c["plan"], c["monthly_cents"], c["available"]), ("paid", None, True))
        self.assertNotIn("Free", c["text"])
        self.assertIn("bills each bank connection monthly", c["text"])

    def test_picking_a_plan_on_the_screen_records_it_and_answers_with_the_cost(self):
        paid = "Plaid bills each bank connection monthly on your paid plan, at the price shown in your Plaid dashboard. This adds one more."
        for plan, body, want in [
            ("trial", {"items_used": 3}, ("trial", "trial", True, True, "free on the Trial plan · 3 of 10 used")),
            ("pay-as-you-go", {}, ("paid", "pay-as-you-go", True, True, "billed monthly by Plaid")),
            ("growth", {"items_used": None}, ("paid", "growth", True, True, "billed monthly by Plaid")),
            ("custom", {"items_used": 7}, ("paid", "custom", True, True, "billed monthly by Plaid")),
            ("unknown", {}, ("unknown", "unknown", False, True, "plan not known · cost can't be estimated")),
        ]:
            with self.subTest(plan=plan):
                st, cost, _ = self.req("POST", "/api/connections/plan", {"plan": plan, **body})
                self.assertEqual(st, 200, cost)
                c = cost["add_bank"]
                self.assertEqual((c["plan"], c["plan_name"], c["confirmed"], c["available"], c["label"]), want)
                self.assertEqual(self.served(), c, "the answer is what the Connections screen serves next")
                if plan == "trial":
                    self.assertTrue(c["text"].startswith("Free on your Plaid Trial plan") and "(3 used;" in c["text"], c["text"])
                elif plan == "unknown":
                    self.assertEqual(c["text"], "We can't estimate what Plaid will charge for another bank because your plan isn't known. "
                                                "Check your Plaid dashboard for the price.")
                else:
                    self.assertEqual(c["text"], paid)
        self.assertEqual(json.loads(hubdb.get_setting(self.srv.app.hub.hub, conns.COST_SETTING))["plaid_plan"], "unknown")

    def test_a_bad_plan_or_count_is_refused_and_keeps_the_old_plan(self):
        self.record_plan("trial", 2)
        before = self.served()
        for body in ({}, {"plan": "free"}, {"plan": "paid"}, {"plan": "Growth"}, {"plan": ["trial"]}, {"plan": None},
                     {"plan": "trial"}, {"plan": "trial", "items_used": None}, {"plan": "trial", "items_used": -1},
                     {"plan": "trial", "items_used": 1001}, {"plan": "trial", "items_used": "3"}, {"plan": "trial", "items_used": 2.5},
                     {"plan": "trial", "items_used": True}, {"plan": "growth", "items_used": -4}):
            with self.subTest(body=body):
                st, out, _ = self.req("POST", "/api/connections/plan", body)
                self.assertEqual(st, 400, out)
                self.assertTrue(out["error"].startswith("plan must be" if "items_used" not in out["error"] else "items_used:"), out)
        self.assertEqual(self.served(), before)

    def test_plan_changes_are_refused_cross_site(self):
        st, _, _ = self.req("POST", "/api/connections/plan", {"plan": "unknown"}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        self.assertIsNone(conns.recorded_plan(self.srv.app.hub.hub))

    def test_an_unknown_plan_still_adds_a_bank_with_the_warning_ticked(self):
        self.assertEqual(self.req("POST", "/api/connections/plan", {"plan": "unknown"})[0], 200)
        text = self.served()["text"]
        st, body, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": text + "x"})
        self.assertEqual((st, body["error"]), (409, "the cost changed; read it again"))
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_bank", "cost_text": text})[0], 400)
        st, link, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": text})
        self.assertEqual(st, 202, link)
        row = self.srv.app.hub.hub.execute("SELECT cost_confirmed_at, cost_text FROM link_requests WHERE id=?", (link["id"],)).fetchone()
        self.assertTrue(row["cost_confirmed_at"])
        self.assertEqual(row["cost_text"], text)

    def test_trial_cap_counts_banks_added_here_since_the_record_and_turns_add_a_bank_off(self):
        self.record_plan("trial", 9, at="2020-01-01T00:00:00+00:00")
        self.assertEqual((self.served()["items_used"], self.served()["available"]), (9, True))
        self.srv.app.hub.hub.execute("INSERT INTO link_requests(id, mode, requested_at, state, updated_at) VALUES"
                                     "('lr_20300101T000000_aaaa', 'add_bank', '2030-01-01T00:00:00+00:00', 'done', 'x'),"
                                     "('lr_20300101T000001_bbbb', 'add_bank', '2030-01-01T00:00:01+00:00', 'cancelled', 'x'),"
                                     "('lr_20190101T000000_cccc', 'add_bank', '2019-01-01T00:00:00+00:00', 'done', 'x')")
        c = self.served()
        self.assertEqual((c["items_used"], c["available"], c["label"]), (10, False, "all 10 Trial connections used"))
        st, body, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": c["text"]})
        self.assertEqual(st, 409)
        self.assertIn("All 10 Trial connections are used", body["error"])
        self.record_plan("trial", 0, at="2031-01-01T00:00:00+00:00")
        self.assertEqual(self.served()["items_used"], 1)

    def test_the_server_takes_only_the_sentence_it_serves_now(self):
        self.record_plan("trial", 1)
        old = self.served()["text"]
        for text in ("x", "Free on your Trial plan", old + " ", old.replace("1 used", "0 used")):
            st, body, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": text})
            self.assertEqual((st, body["error"]), (409, "the cost changed; read it again"), text)
        self.record_plan("trial", 3)
        st, body, _ = self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": old})
        self.assertEqual((st, body["error"]), (409, "the cost changed; read it again"))
        self.assertIsNone(self.srv.app.hub.hub.execute("SELECT 1 FROM link_requests").fetchone())
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_bank", "confirm_cost": True, "cost_text": self.served()["text"]})[0], 202)

    def test_plaid_cost_cli_records_shows_and_clears(self):
        import contextlib
        import io
        from moneyhub_oss import cli
        tmp = self.cfg.data_dir.parent
        env = {"MONEYHUB_BANK_DB": str(self.money_db), "MONEYHUB_DATA_DIR": str(self.cfg.data_dir)}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch("moneyhub_oss.config.check_private_dir"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["plaid-cost", "--plan", "trial"]), 1)
                self.assertEqual(cli.main(["plaid-cost", "--plan", "trial", "--items-used", "2"]), 0)
            self.assertIn("Add a bank on: Free on your Plaid Trial plan", out.getvalue())
            self.assertEqual(conns.recorded_plan(self.srv.app.hub.hub)["production_items_used"], 2)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["plaid-cost", "--plan", "growth"]), 0)
            self.assertIn("Add a bank on: Plaid bills each bank connection monthly", out.getvalue())
            self.assertEqual(conns.recorded_plan(self.srv.app.hub.hub)["plan_name"], "growth")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["plaid-cost", "--plan", "unknown"]), 0)
            self.assertIn("Add a bank on: We can't estimate what Plaid will charge", out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["plaid-cost", "--plan", "paid", "--items-used", "4"]), 0)
            self.assertEqual(self.served()["plan"], "paid")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["plaid-cost", "--clear"]), 0)
            self.assertIsNone(conns.recorded_plan(self.srv.app.hub.hub))

    def test_cancel_and_bad_input(self):
        helper = FakeHelper(self.cfg.data_dir, self.money_db, step=0.05)
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "transfer"})[0], 400)
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_accounts", "institution": "c_nope"})[0], 404)
        self.assertEqual(self.req("POST", "/api/connections/link/lr_x/result", {"public_token": PUBLIC})[0], 404)
        self.req("POST", "/api/connections/link", {"mode": "reconnect"})
        t = threading.Thread(target=helper.once, kwargs={"timeout": 10})
        t.start()
        rid = self.wait_state(("ready",))["link"]["id"]
        self.assertEqual(self.req("POST", f"/api/connections/link/{rid}/exit", {"error_code": "bad code; rm"})[0], 400)
        self.assertEqual(self.req("POST", f"/api/connections/link/{rid}/exit", {"error_code": None})[0], 200)
        self.assertEqual(self.wait_state(("cancelled",))["link"]["state"], "cancelled")
        t.join()
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_accounts"})[0], 202)

    def test_a_helper_that_never_starts_turns_into_failed(self):
        st, link, _ = self.req("POST", "/api/connections/link", {"mode": "add_accounts"})
        old = "2000-01-01T00:00:00+00:00"
        self.srv.app.hub.hub.execute("UPDATE link_requests SET requested_at=? WHERE id=?", (old, link["id"]))
        _, c, _ = self.req("GET", "/api/connections")
        self.assertEqual((c["link"]["state"], c["link"]["error"]), ("failed", "the connection helper did not start"))
        self.assertEqual(self.req("POST", "/api/connections/link", {"mode": "add_accounts"})[0], 202)

    def test_link_writes_never_touch_the_bank_data(self):
        sha = self.money_db.read_bytes()
        for method, path, body in [("POST", "/api/connections/link", {"mode": "add_accounts"}),
                                   ("POST", "/api/connections/link/lr_20300101T000000_abcd/result", {"public_token": PUBLIC}),
                                   ("POST", "/api/connections/link/lr_20300101T000000_abcd/exit", {})]:
            st, _, _ = self.req(method, path, body)
            self.assertIn(st, (200, 202, 404, 409))
            self.assertEqual(self.money_db.read_bytes(), sha, f"{method} {path} touched the bank data")


class PlanNeedsSignIn(ServerCase):
    no_auth = False

    def test_saving_a_plan_needs_a_signed_in_owner(self):
        st, body, _ = self.req("POST", "/api/connections/plan", {"plan": "unknown"})
        self.assertEqual((st, body["error"]), (401, "sign in"))
        self.assertIsNone(conns.recorded_plan(self.srv.app.hub.hub))


class ConnectPage(ServerCase):
    def test_only_connect_gets_the_plaid_csp_with_a_fresh_nonce(self):
        st, _, h = self.req("GET", "/")
        self.assertNotIn("plaid", h["content-security-policy"])
        pages = self.srv.app.pages
        had = pages.get("connect.html")
        pages.setdefault("connect.html", b'<script nonce="__NONCE__" src="/connect.js"></script>')
        try:
            st, body, h = self.req("GET", "/connect")
            self.assertEqual((st, h["cache-control"]), (200, "no-store"))
            csp = h["content-security-policy"]
            nonce = re.search(r"'nonce-([A-Za-z0-9_-]{20,})'", csp).group(1)
            self.assertIn(f"script-src 'self' 'nonce-{nonce}' https://cdn.plaid.com/link/v2/stable/link-initialize.js;", csp)
            self.assertNotIn("'unsafe-inline' https://cdn", csp)
            self.assertIn(f'nonce="{nonce}"'.encode(), body)
            self.assertNotIn(b"__NONCE__", body)
            self.assertNotEqual(nonce, re.search(r"'nonce-([^']+)'", self.req("GET", "/connect")[2]["content-security-policy"]).group(1))
        finally:
            if had is None:
                pages.pop("connect.html", None)
        self.assertEqual(self.req("GET", "/connect")[0], 200 if had else 404)


class ConnectNonce(unittest.TestCase):
    def test_the_nonce_is_stamped_into_the_page_and_the_csp(self):
        from moneyhub_oss import server
        page = b'<script nonce="__NONCE__" src="/connect.js"></script>'
        csp = server.connect_csp("abc123abc123abc123abc1")
        self.assertIn("'nonce-abc123abc123abc123abc1'", csp)
        self.assertIn("frame-src https://cdn.plaid.com/;", csp)
        self.assertIn(b"__NONCE__", page)


class HelperMissing(unittest.TestCase):
    def test_503_when_the_helper_is_not_installed(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        fixture.build(root / "money.sqlite", AS_OF)
        cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", no_auth=True, port=0, link_helper_env="0")
        srv = make_server(cfg)
        try:
            st, body = srv.app.hub.handle("POST", "/api/connections/link", {}, {"mode": "add_accounts"})
            self.assertEqual(st, 503)
            self.assertFalse(srv.app.hub.connections()["helper"]["installed"])
        finally:
            srv.server_close()
            srv.app.hub.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


from datetime import date as _date, timedelta as _td  # noqa: E402

from moneyhub_oss import bills as billsmod, engine  # noqa: E402
from tests.test_core_engine import txn  # noqa: E402

TODAY = _date(2030, 6, 15)


def monthly(merchant, cat, cents, start, n, day=None, acct="chk"):
    out = []
    d = start
    for _ in range(n):
        out.append(txn(d, cents, merchant, cat, acct=acct))
        d = engine._add_months(d, 1)
    return out


class MultiPlanMerchants(unittest.TestCase):
    def test_a_store_billing_two_plans_gives_two_series(self):
        tx = monthly("Appstore", "subscriptions.tech.software", -299, _date(2029, 12, 7), 7) \
            + monthly("Appstore", "subscriptions.tech.software", -1099, _date(2029, 12, 21), 7)
        rec = [r for r in engine.detect_recurring(tx, TODAY) if r["merchant_key"] == "appstore"]
        self.assertEqual(sorted(r["typical_cents"] for r in rec), [299, 1099])
        self.assertTrue(all(r["kind"] == "subscription" and r["active"] and r["band"] for r in rec))
        self.assertEqual(len({r["series_key"] for r in rec}), 2)
        self.assertTrue(all(r["series_key"].rsplit("|", 1)[0] == "appstore" for r in rec))

    def test_a_plan_with_one_off_top_ups_keeps_its_plain_key(self):
        tx = monthly("Aibox", "subscriptions.tech.ai", -2000, _date(2029, 12, 4), 7)
        for d, c in [(_date(2030, 1, 19), -5000), (_date(2030, 3, 2), -11800), (_date(2030, 5, 27), -2600)]:
            tx.append(txn(d, c, "Aibox", "subscriptions.tech.ai"))
        rec = [r for r in engine.detect_recurring(tx, TODAY) if r["merchant_key"] == "aibox"]
        self.assertEqual(len(rec), 1)
        self.assertEqual((rec[0]["series_key"], rec[0]["typical_cents"], rec[0]["band"]), ("aibox|out", 2000, False))

    def test_a_variable_utility_is_not_split(self):
        tx = []
        for i, c in enumerate([-11000, -11800, -12500, -14000, -15900, -13200]):
            tx.append(txn(engine._add_months(_date(2030, 1, 10), i), c, "Power Co", "utilities.electric"))
        rec = [r for r in engine.detect_recurring(tx, TODAY) if r["merchant_key"] == "power co"]
        self.assertEqual(len(rec), 1)
        self.assertFalse(rec[0]["band"])

    def test_safe_to_spend_does_not_count_another_plans_charge_as_paid(self):
        tx = monthly("Appstore", "subscriptions.tech.software", -299, _date(2030, 1, 14), 5) \
            + monthly("Appstore", "subscriptions.tech.software", -1099, _date(2030, 1, 16), 6)
        rec = engine.detect_recurring(tx, _date(2030, 6, 15))
        accts = [{"account_id": "chk", "type": "depository", "subtype": "checking", "available_cents": 50000, "current_cents": 50000}]
        safe = engine.safe_to_spend(accts, rec, _date(2030, 6, 15), payday_hint=_date(2030, 6, 30))
        self.assertIn(299, [b["amount_cents"] for b in safe["bills"]])
        r = engine.reconcile(tx, accts, engine.Taxonomy.default(), _date(2030, 6, 15), safe=safe, recurring=rec)
        self.assertTrue(next(c for c in r["checks"] if c["id"] == "safe")["ok"])


class FalseBills(unittest.TestCase):
    def test_a_restaurant_three_months_running_is_not_a_bill(self):
        tx = [txn(engine._add_months(_date(2030, 2, 6), i), c, "Taco Place", "dining.restaurants") for i, c in enumerate([-1200, -2400, -1500, -2600])]
        self.assertEqual([r for r in engine.detect_recurring(tx, TODAY) if r["merchant_key"] == "taco place"], [])


class MovedAndStoppedBills(unittest.TestCase):
    def setUp(self):
        self.old_rent = monthly("Landlord A", "rent", -150000, _date(2029, 8, 28), 8)
        self.new_rent = monthly("Landlord B", "rent", -155000, _date(2030, 4, 1), 3, acct="sav")
        self.power = monthly("Power Co", "utilities.electric", -12000, _date(2029, 8, 18), 7)

    def test_a_listed_bill_follows_its_successor_and_a_stopped_one_is_asked_about(self):
        tx = self.old_rent + self.new_rent + self.power
        rec = engine.detect_recurring(tx, TODAY)
        old = next(r for r in rec if r["merchant_key"] == "landlord a")
        bills = [{"id": 1, "label": "Rent", "due_day": 1, "amount_cents": 150000, "series_key": old["series_key"], "active": 1},
                 {"id": 2, "label": "Power", "due_day": 18, "amount_cents": 12000, "series_key": None, "active": 1}]
        mt = {t["merchant_key"]: t["merchant"] for t in tx}
        r = billsmod.reconcile_bills(bills, rec, mt)
        rent, power = r["bills"]
        self.assertEqual((rent["matched"], rent["how"], rent["merchant_key"]), (True, "moved", "landlord b"))
        self.assertIn("moved", rent["note_auto"])
        self.assertEqual((power["matched"], power["how"], power["stale"]), (False, "stopped", True))
        self.assertEqual(power["last_seen"], "2030-02-18")
        self.assertIn(power, r["unmatched_bills"])
        self.assertNotIn("landlord b|out", [s["series_key"] for s in r["unlisted_series"]])

    def test_amount_and_day_never_match_a_stopped_series(self):
        rec = engine.detect_recurring(self.power, TODAY)
        b = {"id": 3, "label": "Something", "due_day": 18, "amount_cents": 12000}
        self.assertEqual(billsmod.match_bill(b, rec, {})[1], "none")


class SafeToSpendFromSavings(unittest.TestCase):
    def test_rent_from_savings_counts_only_what_savings_lacks(self):
        tx = monthly("Landlord B", "rent", -150000, _date(2030, 1, 17), 5, acct="sav") + \
            [txn(_date(2030, 6, 5) - _td(days=14 * i), 200000, "Payroll", "income.pay") for i in range(8)]
        rec = engine.detect_recurring(tx, _date(2030, 6, 15))
        accts = [{"account_id": "chk", "type": "depository", "subtype": "checking", "available_cents": 300000, "current_cents": 300000},
                 {"account_id": "sav", "type": "depository", "subtype": "savings", "available_cents": 40000, "current_cents": 40000}]
        safe = engine.safe_to_spend(accts, rec, _date(2030, 6, 15))
        rent = next(b for b in safe["bills"] if b["merchant"] == "Landlord B")
        self.assertEqual((rent["bill_cents"], rent["covered_cents"], rent["amount_cents"]), (150000, 40000, 110000))
        self.assertIn("paid from savings", rent["basis"])
        self.assertEqual(safe["safe_cents"], 300000 - 110000)
        r = engine.reconcile(tx, accts, engine.Taxonomy.default(), _date(2030, 6, 15), safe=safe, recurring=rec)
        self.assertTrue(next(c for c in r["checks"] if c["id"] == "safe")["ok"])


class SubscriptionTotalsAgree(ServerCase):

    def both(self):
        subs = self.req("GET", "/api/subscriptions")[1]["summary"]
        rec = self.req("GET", "/api/recurring")[1]["summary"]
        return (subs["count"], subs["monthly_cents"], subs["yearly_cents"]), (rec["subs_count"], rec["subs_monthly_cents"], rec["subs_yearly_cents"])

    def test_same_plans_same_total(self):
        a, b = self.both()
        self.assertEqual(a, b)
        self.assertGreater(a[0], 0)
        subs = self.req("GET", "/api/subscriptions")[1]
        self.assertNotIn("fiberline", [v["merchant_key"] for v in subs["active"]])
        key = subs["active"][0]["series_key"]
        for status in ("notbill", "cancelled", ""):
            self.req("PATCH", f"/api/recurring/{quote(key, safe='')}", {"status": status})
            a, b = self.both()
            self.assertEqual(a, b, status)


class CancelledSubscriptions(ServerCase):
    def test_cancelled_leaves_the_totals_and_comes_back_if_charged_again(self):
        st, subs, _ = self.req("GET", "/api/subscriptions")
        self.assertEqual(st, 200)
        self.assertTrue(subs["active"])
        first = subs["active"][0]
        for k in ("series_key", "last_charge", "next_expected", "price_change", "status", "monthly_cents", "flags", "actions", "basis"):
            self.assertIn(k, first)
        self.assertEqual(first["actions"], ["keep", "cancel", "cancelled"])
        before = subs["summary"]
        st, _, _ = self.req("PATCH", f"/api/recurring/{quote(first['series_key'], safe='')}", {"status": "cancelled"})
        self.assertEqual(st, 200)
        hub = self.srv.app.hub
        mark = hub.hub.execute("SELECT cancelled_on FROM recurring_marks WHERE series_key=?", (first["series_key"],)).fetchone()
        self.assertEqual(mark["cancelled_on"], AS_OF.isoformat())
        _, after, _ = self.req("GET", "/api/subscriptions")
        self.assertEqual(after["summary"]["count"], before["count"] - 1)
        self.assertEqual(after["summary"]["yearly_cents"], before["yearly_cents"] - first["yearly_cents"])
        self.assertEqual(after["summary"]["monthly_cents"], after["summary"]["yearly_cents"] // 12)
        self.assertEqual([v["series_key"] for v in after["cancelled"]], [first["series_key"]])
        self.assertTrue(after["cancelled"][0]["cancelled_at"])
        _, home, _ = self.req("GET", "/api/home")
        self.assertNotIn(first["series_key"], [u["series_key"] for u in home["upcoming"]])
        _, recur, _ = self.req("GET", "/api/recurring")
        self.assertEqual(recur["summary"]["subs_count"], before["count"] - 1)
        hub.hub.execute("UPDATE recurring_marks SET cancelled_on='2000-01-01' WHERE series_key=?", (first["series_key"],))
        hub._bump()
        _, again, _ = self.req("GET", "/api/subscriptions")
        back = next(v for v in again["active"] if v["series_key"] == first["series_key"])
        self.assertIn("charged after you cancelled", back["flags"])
        self.req("PATCH", f"/api/recurring/{quote(first['series_key'], safe='')}", {"status": ""})


class ImportStagedBillUpdates(unittest.TestCase):
    def test_a_correction_applies_only_to_an_untouched_row(self):
        from moneyhub_oss import cli
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        fixture.build(root / "money.sqlite", AS_OF)
        env = {"MONEYHUB_BANK_DB": str(root / "money.sqlite"), "MONEYHUB_DATA_DIR": str(root / "hub"), "MONEYHUB_CREDIT_SEED": str(root / "absent.json")}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            conn = hubdb.open_hub(root / "hub" / "hub.sqlite")
            for i, label in ((1, "Rent"), (2, "Water"), (3, "Phone")):
                conn.execute("INSERT INTO bills(id, label, source, created_at, updated_at) VALUES(?,?,?,?,?)", (i, label, "list", "x", "t0"))
            conn.execute("UPDATE bills SET updated_at='t1-user' WHERE id=3")
            conn.close()
            stage = root / "stage"
            stage.mkdir()
            (stage / "staged.json").write_text(json.dumps({"merchants": [], "bill_updates": [
                {"id": 1, "label": "Rent", "expect_updated_at": "t0", "set": {"series_key": "landlord b|out"}},
                {"id": 2, "label": "Water", "expect_updated_at": "t0", "set": {"category": "utilities.water", "paid_from": "checking", "label": "x"}},
                {"id": 3, "label": "Phone", "expect_updated_at": "t0", "set": {"category": "utilities.phone"}},
                {"id": 2, "label": "Water", "expect_updated_at": "t0", "set": {"category": "no.such.node"}}]}))
            self.assertEqual(cli.main(["import-staged", str(stage)]), 0)
            conn = hubdb.open_hub(root / "hub" / "hub.sqlite")
            rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM bills")}
            conn.close()
            self.assertEqual(rows[1]["series_key"], "landlord b|out")
            self.assertEqual((rows[2]["category"], rows[2]["paid_from"], rows[2]["label"]), ("utilities.water", "checking", "Water"))
            self.assertIsNone(rows[3]["category"])
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            tmp.cleanup()


class ImportStagedNeverRecordsThePlaidPlan(unittest.TestCase):

    def test_plaid_cost_in_a_staged_file_is_skipped(self):
        import contextlib
        import io
        import unittest.mock
        from moneyhub_oss import cli
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            fixture.build(root / "money.sqlite", AS_OF)
            stage = root / "stage"
            stage.mkdir()
            (stage / "staged.json").write_text(json.dumps({"merchants": [], "settings": {
                "plaid.cost": json.dumps({"plaid_plan": "trial", "production_items_used": 0, "recorded_at": "2000-01-01T00:00:00+00:00"}),
                "example.setting": "example"}}))
            env = {"MONEYHUB_BANK_DB": str(root / "money.sqlite"), "MONEYHUB_DATA_DIR": str(root / "hub")}
            with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch("moneyhub_oss.config.check_private_dir"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["import-staged", str(stage)]), 0)
            conn = hubdb.open_hub(root / "hub" / "hub.sqlite")
            try:
                self.assertIsNone(hubdb.get_setting(conn, conns.COST_SETTING))
                self.assertIsNone(conns.recorded_plan(conn))
                self.assertEqual(hubdb.get_setting(conn, "example.setting"), "example")
            finally:
                conn.close()


class ThinMonths(unittest.TestCase):
    def test_a_month_with_a_fraction_of_the_usual_activity_is_left_out_of_typical(self):
        tx = []
        for m in range(1, 7):
            n = 2 if m == 4 else 20
            for i in range(n):
                tx.append(txn(_date(2030, m, 1 + i), -5000, f"Shop{i}", "groceries"))
        ts = engine.true_spend(tx, engine.Taxonomy.default(), _date(2030, 7, 10))
        self.assertEqual(ts["thin_months"], ["2030-04"])
        self.assertEqual(ts["totals"]["typical_cents"], 100000)
        self.assertNotIn("2030-04", ts["typical_from"])
        self.assertIn("2030-04 left out", ts["basis"]["typical"])
        r = engine.reconcile(tx, [], engine.Taxonomy.default(), _date(2030, 7, 10), ts=ts)
        self.assertTrue(next(c for c in r["checks"] if c["id"] == "partition")["ok"])
