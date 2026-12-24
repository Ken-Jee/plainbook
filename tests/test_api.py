from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import quote
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server

AS_OF = date(2030, 6, 15)


class MissingBankStore(unittest.TestCase):
    def test_the_app_starts_before_the_sync_worker_has_made_the_bank_store(self):
        from moneyhub_oss.api import Hub
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bank = root / "data" / "bank.sqlite"
            hub = Hub(Config(bank_db=bank, data_dir=root / "data", no_auth=True, bind="127.0.0.1", port=0))
            try:
                self.assertEqual(hub.money.accounts(), [])
                self.assertFalse(bank.exists())
                fixture.build(bank, AS_OF)
                hub.data()
                self.assertTrue(hub.money.accounts())
            finally:
                hub.close()


class SeedRace(unittest.TestCase):
    def test_a_second_process_seeding_at_the_same_time_is_harmless(self):
        from moneyhub_oss import hubdb
        from moneyhub_oss.taxonomy import DEFAULT_NODES

        class Stale:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, *args):
                if sql.startswith("SELECT id FROM taxonomy"):
                    return iter(())
                return self.conn.execute(sql, *args)

        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "hub.sqlite"
            first, second = hubdb.open_hub(db), hubdb.open_hub(db)
            try:
                seeded = hubdb.seed_taxonomy(first)
                self.assertEqual(hubdb.seed_taxonomy(Stale(second)), 0)
                self.assertEqual(second.execute("SELECT count(*) FROM taxonomy").fetchone()[0], seeded)
            finally:
                first.close()
                second.close()


class ServerCase(unittest.TestCase):
    no_auth = True
    pin = "4242"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.money_db = root / "money.sqlite"
        fixture.build(cls.money_db, AS_OF)
        cls.edit_bank(cls.money_db)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cfg = Config(bank_db=cls.money_db, data_dir=root / "hub", pin=None if cls.no_auth else cls.pin,
                     no_auth=cls.no_auth, bind="127.0.0.1", port=0, bank_source="demo")
        cls.srv = make_server(cfg)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.money_sha = cls.money_db.read_bytes()
        cls.cookie = None

    @classmethod
    def edit_bank(cls, path):
        pass

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Sec-Fetch-Site": "same-origin"}
        if body is not None:
            h["Content-Type"] = "application/json"
        if cookie and self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        ctype = r.getheader("Content-Type") or ""
        payload = json.loads(data) if ctype.startswith("application/json") else data
        out = (r.status, payload, {k.lower(): v for k, v in r.getheaders()})
        c.close()
        return out


class ReadApi(ServerCase):
    def test_health_and_meta(self):
        st, body, _ = self.req("GET", "/api/health")
        self.assertEqual((st, body["ok"]), (200, True))
        st, m, h = self.req("GET", "/api/meta")
        self.assertEqual(st, 200)
        self.assertEqual(m["today"], AS_OF.isoformat())
        self.assertFalse(m["stale"] is None)
        self.assertEqual(h["cache-control"], "no-store")
        self.assertTrue(any(c["id"] == "groceries" for c in m["categories"]))

    def test_home_shape(self):
        st, d, _ = self.req("GET", "/api/home")
        self.assertEqual(st, 200)
        for k in ("safe", "net_worth", "cash_history", "net_worth_history", "month", "upcoming", "insight", "meta"):
            self.assertIn(k, d)
        self.assertEqual(len(d["cash_history"]), 90)
        self.assertEqual(d["safe"]["available_cents"] - d["safe"]["bills_cents"], d["safe"]["safe_cents"])
        self.assertTrue(d["safe"]["payday_known"])
        self.assertLessEqual(len(d["upcoming"]), 4)
        self.assertEqual(d["month"]["day"], AS_OF.day)

    def test_a_refund_comes_off_a_merchants_all_time_total(self):
        st, d, _ = self.req("GET", "/api/transactions?q=partshive")
        self.assertEqual(sorted(t["amount_cents"] for t in d["items"]), [-18999, 4500])
        st, page, _ = self.req("GET", "/api/merchant/" + quote(d["items"][0]["merchant_key"], safe=""))
        self.assertEqual((st, page["stats"]["all_time_cents"]), (200, 14499))

    def test_insights_have_short_titles_and_match_the_reference_engine(self):
        st, ins, _ = self.req("GET", "/api/insights")
        self.assertEqual(st, 200)
        self.assertEqual(ins, self.srv.app.hub.handle("GET", "/api/insights", {}, None)[1], "same insights as the Python engine")
        self.assertTrue(ins)
        for i in ins:
            self.assertTrue(i["title"] and i["text"] and i["basis"] and i["figures"] and i["link"].startswith("#/"), i)
            self.assertLessEqual(len(i["title"]), 40, i["title"])
        st, sp, _ = self.req("GET", "/api/spend")
        self.assertIn("counts once", sp["basis"]["projection"])

    def test_transactions_search_filters_and_paging(self):
        st, d, _ = self.req("GET", "/api/transactions?limit=10")
        self.assertEqual((st, len(d["items"])), (200, 10))
        self.assertEqual(d["next_offset"], 10)
        self.assertGreater(d["total"], 500)
        st, d2, _ = self.req("GET", "/api/transactions?limit=10&offset=10")
        self.assertNotEqual(d["items"][0]["id"], d2["items"][0]["id"])
        st, g, _ = self.req("GET", "/api/transactions?category=groceries&limit=5")
        self.assertTrue(all(t["category"] == "groceries" for t in g["items"]))
        st, s, _ = self.req("GET", "/api/transactions?q=streamflix")
        self.assertTrue(s["total"] >= 3 and all("Streamflix" in t["merchant"] for t in s["items"]))
        st, a, _ = self.req("GET", "/api/transactions?q=15.99")
        self.assertTrue(all(abs(t["amount_cents"]) == 1599 for t in a["items"]))
        st, p, _ = self.req("GET", "/api/transactions?pending=1")
        self.assertEqual(p["total"], 2)
        st, mth, _ = self.req("GET", "/api/transactions?month=2030-05&limit=500")
        self.assertTrue(all(t["date"].startswith("2030-05") for t in mth["items"]))

    def test_transaction_detail(self):
        _, d, _ = self.req("GET", "/api/transactions?q=tunebox&limit=1")
        tid = d["items"][0]["id"]
        st, t, _ = self.req("GET", f"/api/transactions/{tid}")
        self.assertEqual(st, 200)
        self.assertEqual(t["raw_name"], "TUNEBOX PREMIUM")
        self.assertGreaterEqual(t["merchant_stats"]["count"], 3)
        self.assertEqual(self.req("GET", "/api/transactions/nope")[0], 404)

    def test_recurring_summary(self):
        st, d, _ = self.req("GET", "/api/recurring")
        kinds = {r["kind"] for r in d["series"]}
        self.assertTrue({"income", "bill", "subscription"} <= kinds)
        self.assertGreater(d["summary"]["subs_count"], 3)
        self.assertNotIn("Purchase Interest Charge", [r["merchant"] for r in d["series"]])

    def test_accounts(self):
        st, d, _ = self.req("GET", "/api/accounts")
        self.assertEqual(len(d["accounts"]), 3)
        self.assertEqual(d["utilization"]["cards"][0]["limit_cents"], 500000)
        self.assertEqual(d["net_worth"]["total_cents"], d["net_worth"]["assets_cents"] - d["net_worth"]["liabilities_cents"])
        self.assertNotIn("debts", d)
        card = next(a for a in d["accounts"] if a["type"] == "credit")
        st, one, _ = self.req("GET", f"/api/accounts/{card['account_id']}")
        self.assertEqual(len(one["history"]), 365)
        self.assertEqual(len(one["recent"]), 20)

    def test_plan_without_budgets_suggests(self):
        st, p, _ = self.req("GET", "/api/plan?month=2030-06")
        self.assertEqual(st, 200)
        self.assertTrue(p["suggested"])
        self.assertEqual(self.req("GET", "/api/plan?month=bad")[0], 400)

    def test_goals_suggest_emergency_fund(self):
        st, g, _ = self.req("GET", "/api/goals")
        self.assertEqual(g[0]["kind"], "emergency")
        self.assertTrue(g[0]["suggested"])
        self.assertGreater(g[0]["target_cents"], 100000)


class BudgetHistory(ServerCase):
    def test_removing_from_march_keeps_previous_and_later_versions(self):
        def put(month, amount):
            self.assertEqual(self.req("PUT", "/api/plan", {"category": "dining", "month_from": "2030-" + month,
                                                         "amount_cents": amount})[0], 200)

        def plan(month):
            return self.req("GET", "/api/plan?month=2030-" + month)[1]

        for month, amount in [("01", 10000), ("03", 20000), ("07", 30000)]:
            put(month, amount)
        before = plan("02")
        self.assertEqual(self.req("DELETE", "/api/plan/dining?month=2030-03")[1]["deleted"], 1)
        self.assertEqual(plan("02"), before)
        self.assertEqual(plan("03")["rows"], [])
        self.assertFalse(plan("06")["has_plan"])
        self.assertFalse(self.req("GET", "/api/home")[1]["month"]["has_plan"])
        self.assertEqual((plan("07")["planned_cents"], plan("07")["carried_cents"]), (30000, 0))
        self.assertEqual(self.req("DELETE", "/api/plan/dining?month=2030-03")[1]["deleted"], 0)
        self.assertEqual(self.req("DELETE", "/api/plan/dining?month=2030-13")[0], 400)
        put("02", 12345)
        self.assertEqual(plan("03")["rows"], [])
        put("03", 0)
        self.assertEqual(plan("03")["rows"][0]["planned_cents"], 0)
        self.assertEqual(self.req("DELETE", "/api/plan/dining?month=2030-05")[1]["deleted"], 1)
        self.assertTrue(plan("04")["has_plan"])
        self.assertFalse(plan("05")["has_plan"])
        self.assertEqual(plan("07")["planned_cents"], 30000)


class WriteApi(ServerCase):
    def tearDown(self):
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store changed")

    def test_a_full_disk_is_said_plainly(self):
        full = sqlite3.OperationalError("database or disk is full")
        with mock.patch.object(self.srv.app.hub, "add_bill", side_effect=full):
            status, body, _ = self.req("POST", "/api/bills", {"label": "Synthetic", "amount_cents": 100, "due_day": 1})
        self.assertEqual((status, body["error"]), (507, "The disk is full. Free some space, then try again."))

    def test_every_write_route_leaves_bank_data_untouched(self):
        _, d, _ = self.req("GET", "/api/transactions?limit=1")
        t = d["items"][0]
        _, rec, _ = self.req("GET", "/api/recurring")
        key = rec["series"][0]["series_key"]
        calls = [
            ("PATCH", f"/api/transactions/{t['id']}", {"note": "x"}),
            ("PATCH", "/api/merchants/" + quote(t["merchant_key"], safe=""), {"label": "X"}),
            ("POST", "/api/rules", {"pattern": "zzqq", "category": "fun"}),
            ("PUT", "/api/plan", {"category": "fun", "amount_cents": 100, "month_from": "2030-06"}),
            ("POST", "/api/plan/suggest", {}),
            ("DELETE", "/api/plan/fun", {}),
            ("PATCH", "/api/recurring/" + quote(key, safe=""), {"status": "keep"}),
            ("POST", "/api/goals", {"name": "G", "target_cents": 100}),
        ]
        for m, path, body in calls:
            st, payload, _ = self.req(m, path, body)
            self.assertLess(st, 300, (m, path, payload))
            self.assertEqual(self.money_db.read_bytes(), self.money_sha, f"money store changed after {m} {path}")
        _, goals, _ = self.req("GET", "/api/goals")
        gid = next(g["id"] for g in goals if g["name"] == "G")
        _, rules, _ = self.req("GET", "/api/rules")
        rid = next(r["id"] for r in rules if r["pattern"] == "zzqq")
        st, fb, _ = self.req("POST", "/api/feedback", {"target": "txn", "id": t["id"], "action": "ignore", "scope": "this"})
        self.assertEqual(st, 201, fb)
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store changed after POST /api/feedback")
        for m, path, body in [("PATCH", f"/api/goals/{gid}", {"name": "G2"}), ("DELETE", f"/api/goals/{gid}", {}), ("DELETE", f"/api/rules/{rid}", {}),
                              ("POST", f"/api/feedback/{fb['id']}/undo", {})]:
            st, payload, _ = self.req(m, path, body)
            self.assertLess(st, 300, (m, path, payload))
            self.assertEqual(self.money_db.read_bytes(), self.money_sha, f"money store changed after {m} {path}")

    def test_bad_body_types_are_400_not_500(self):
        _, d, _ = self.req("GET", "/api/transactions?limit=1")
        t = d["items"][0]
        self.assertEqual(self.req("PATCH", "/api/merchants/" + quote(t["merchant_key"], safe=""), {"label": {"x": 1}})[0], 400)
        self.assertEqual(self.req("PATCH", f"/api/transactions/{t['id']}", {"note": ["a"]})[0], 400)
        self.assertEqual(self.req("POST", "/api/rules", {"pattern": 12345})[0], 400)
        self.assertEqual(self.req("PUT", "/api/plan", {"category": "fun", "amount_cents": "lots"})[0], 400)
        self.assertEqual(self.req("PUT", "/api/plan", {"category": ["fun"], "amount_cents": 1})[0], 400)
        self.assertEqual(self.req("POST", "/api/goals", {"name": "G", "target_cents": True})[0], 400)
        self.assertEqual(self.req("POST", "/api/goals", {"name": {"n": 1}, "target_cents": 100})[0], 400)
        _, rec, _ = self.req("GET", "/api/recurring")
        self.assertEqual(self.req("PATCH", "/api/recurring/" + quote(rec["series"][0]["series_key"], safe=""), {"status": "keep", "note": 1})[0], 400)
        self.assertEqual(self.req("GET", "/api/transactions?offset=abc")[0], 400)
        self.assertEqual(self.req("GET", "/api/transactions?limit=x")[0], 400)

    def test_500_guard_logs_a_route_template_not_the_path(self):
        buf = io.StringIO()
        with mock.patch.object(self.srv.app.hub, "patch_merchant", side_effect=RuntimeError("boom")), contextlib.redirect_stderr(buf):
            st, body, _ = self.req("PATCH", "/api/merchants/example%20streaming%20co", {"label": "x"})
        self.assertEqual(st, 500)
        self.assertNotIn("boom", json.dumps(body))
        log = buf.getvalue()
        self.assertIn("RuntimeError in PATCH /api/merchants/:id", log)
        self.assertNotIn("streaming", log)
        self.assertEqual(self.money_db.read_bytes(), self.money_sha)

    def test_edits_go_to_hub_store_only(self):
        _, d, _ = self.req("GET", "/api/transactions?q=fuelstop&limit=1")
        t = d["items"][0]
        st, r, _ = self.req("PATCH", f"/api/transactions/{t['id']}", {"category": "fun", "note": "road trip"})
        self.assertEqual((st, r["category"], r["note"], r["category_source"]), (200, "fun", "road trip", "edit"))
        st, r2, _ = self.req("PATCH", f"/api/merchants/{t['merchant_key']}", {"label": "Fuel Stop", "category": "transport"})
        self.assertEqual(st, 200)
        _, again, _ = self.req("GET", f"/api/transactions/{t['id']}")
        self.assertEqual((again["merchant"], again["category"]), ("Fuel Stop", "fun"))
        self.assertEqual(self.req("PATCH", f"/api/transactions/{t['id']}", {"category": "nope"})[0], 400)
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store must never change")
        hub = sqlite3.connect(Path(self.tmp.name) / "hub" / "hub.sqlite")
        self.assertEqual(hub.execute("SELECT count(*) FROM txn_overrides").fetchone()[0], 1)
        self.assertEqual(hub.execute("SELECT label FROM merchants").fetchone()[0], "Fuel Stop")
        hub.close()

    def test_rules_apply_and_delete(self):
        st, r, _ = self.req("POST", "/api/rules", {"pattern": "CAFE LUNA", "category": "fun"})
        self.assertEqual(st, 201)
        _, d, _ = self.req("GET", "/api/transactions?q=cafe%20luna&limit=3")
        self.assertTrue(all(t["category"] == "fun" and t["category_source"] == "rule" for t in d["items"]))
        self.assertEqual(self.req("DELETE", f"/api/rules/{r['id']}")[0], 200)
        _, d, _ = self.req("GET", "/api/transactions?q=cafe%20luna&limit=3")
        self.assertTrue(all(t["category"] == "dining.restaurants" for t in d["items"]))
        self.assertEqual(self.req("POST", "/api/rules", {"pattern": "x"})[0], 400)

    def test_plan_adopt_set_and_rollover(self):
        st, r, _ = self.req("POST", "/api/plan/suggest")
        self.assertGreater(r["created"], 5)
        st, p, _ = self.req("GET", "/api/plan?month=2030-06")
        self.assertTrue(p["has_plan"])
        self.assertEqual(p["suggested"], [])
        st, b, _ = self.req("PUT", "/api/plan", {"category": "dining", "amount_cents": 20000, "rollover": True, "month_from": "2030-06"})
        self.assertEqual(st, 200)
        _, p2, _ = self.req("GET", "/api/plan?month=2030-06")
        dining = next(x for x in p2["rows"] if x["category"] == "dining")
        self.assertEqual(dining["planned_cents"], 20000)
        self.assertEqual(self.req("PUT", "/api/plan", {"category": "income", "amount_cents": 1})[0], 400)
        self.assertEqual(self.req("DELETE", "/api/plan/dining")[1]["deleted"], 1)
        _, home, _ = self.req("GET", "/api/home")
        self.assertTrue(home["month"]["has_plan"])

    def test_recurring_marks(self):
        _, d, _ = self.req("GET", "/api/recurring")
        sub = next(r for r in d["series"] if r["kind"] == "subscription")
        from urllib.parse import quote
        st, m, _ = self.req("PATCH", "/api/recurring/" + quote(sub["series_key"], safe=""), {"status": "cancel"})
        self.assertEqual(m["series_key"], sub["series_key"], "path segments are URL-decoded")
        self.assertEqual((st, m["status"]), (200, "cancel"))
        _, d2, _ = self.req("GET", "/api/recurring")
        self.assertEqual(d2["summary"]["cancel_count"], 1)
        self.assertEqual(d2["summary"]["cancel_yearly_cents"], sub["yearly_cents"])
        self.req("PATCH", f"/api/recurring/{sub['series_key']}", {"status": "dismiss"})
        _, d3, _ = self.req("GET", "/api/recurring")
        self.assertNotIn(sub["series_key"], [r["series_key"] for r in d3["series"]])
        self.req("PATCH", f"/api/recurring/{sub['series_key']}", {"status": None})
        self.assertEqual(self.req("PATCH", f"/api/recurring/{sub['series_key']}", {"status": "bogus"})[0], 400)

    def test_goals(self):
        _, accts, _ = self.req("GET", "/api/accounts")
        sav = next(a for a in accts["accounts"] if a["subtype"] == "savings")
        st, g, _ = self.req("POST", "/api/goals", {"name": "Emergency fund", "kind": "emergency", "target_cents": 300000, "account_id": sav["account_id"]})
        self.assertEqual(st, 201)
        self.assertEqual(g["current_cents"], sav["current_cents"])
        _, goals, _ = self.req("GET", "/api/goals")
        self.assertFalse(any(x.get("suggested") for x in goals))
        st, g2, _ = self.req("PATCH", f"/api/goals/{g['id']}", {"done": True})
        self.assertIsNotNone(g2["done_at"])
        self.assertEqual(self.req("DELETE", f"/api/goals/{g['id']}")[0], 200)
        self.assertEqual(self.req("POST", "/api/goals", {"name": "", "target_cents": 1})[0], 400)

    def test_csrf_and_body_guards(self):
        st, _, _ = self.req("PATCH", "/api/goals/1", {"done": True}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/rules", body="pattern=x", headers={"Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(c.getresponse().status, 415)
        c.close()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/rules", body="{bad json", headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(c.getresponse().status, 400)
        c.close()


class RouteTemplate(unittest.TestCase):
    def test_ids_and_keys_never_appear(self):
        from moneyhub_oss.server import route_template
        self.assertEqual(route_template("/api/merchants/example streaming co"), "/api/merchants/:id")
        self.assertEqual(route_template("/api/recurring/acme|out"), "/api/recurring/:id")
        self.assertEqual(route_template("/api/transactions/txn_123"), "/api/transactions/:id")
        self.assertEqual(route_template("/api/accounts/acc_9"), "/api/accounts/:id")
        self.assertEqual(route_template("/api/home"), "/api/home")
        self.assertEqual(route_template("/api/a/b/c"), "/api/…")
        self.assertEqual(route_template("/some/deep/thing"), "/…")


class StaticAssets(ServerCase):
    def test_shell_and_headers(self):
        st, body, h = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"apple-mobile-web-app-capable", body)
        self.assertIn(b"viewport-fit=cover", body)
        self.assertIn("script-src 'self'", h["content-security-policy"])
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertNotIn("__VERSION__", body.decode())
        v = self.srv.app.version
        self.assertIn(f"/app.js?v={v}".encode(), body)

    def test_sw_manifest_icons(self):
        st, sw, h = self.req("GET", "/sw.js")
        self.assertEqual(st, 200)
        self.assertIn(self.srv.app.version.encode(), sw)
        self.assertIn(b'startsWith("/api/")', sw)
        self.assertEqual(h["service-worker-allowed"], "/")
        st, m, h = self.req("GET", "/manifest.webmanifest")
        self.assertEqual(h["content-type"], "application/manifest+json")
        man = json.loads(m)
        self.assertEqual(man["display"], "standalone")
        self.assertEqual({i["sizes"] for i in man["icons"]}, {"192x192", "512x512"})
        for icon in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            st, b, h = self.req("GET", icon)
            self.assertEqual((st, b[:8]), (200, b"\x89PNG\r\n\x1a\n"))

    def test_versioned_assets_immutable_and_spa_fallback(self):
        _, _, h = self.req("GET", f"/app.css?v={self.srv.app.version}")
        self.assertIn("immutable", h["cache-control"])
        _, _, h = self.req("GET", "/app.css")
        self.assertEqual(h["cache-control"], "no-cache")
        st, body, _ = self.req("GET", "/some/deep/route")
        self.assertEqual(st, 200)
        self.assertIn(b"<title>Plainbook</title>", body)
        self.assertEqual(self.req("GET", "/../etc/passwd")[0], 200)
        self.assertEqual(self.req("GET", "/api/nothing")[0], 404)


class Auth(ServerCase):
    no_auth = False

    def setUp(self):
        self.srv.app.limiter.hits.clear()
        self.srv.app.lockout.reset()

    def test_requires_pin_and_sets_cookie(self):
        self.assertEqual(self.req("GET", "/api/meta")[0], 401)
        st, body, h = self.req("GET", "/")
        self.assertEqual(st, 200, "the shell is public so the login screen can render")
        self.assertEqual(self.req("POST", "/api/login", {"pin": "0000"})[0], 401)
        st, body, h = self.req("POST", "/api/login", {"pin": self.pin})
        self.assertEqual(st, 200)
        cookie = h["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Max-Age=34560000", cookie)
        self.assertNotIn("Secure", cookie)
        type(self).cookie = cookie.split(";")[0]
        self.assertEqual(self.req("GET", "/api/meta")[0], 200)
        st, _, _ = self.req("GET", "/api/meta", headers={"Cookie": self.cookie[:-2] + "zz"}, cookie=False)
        self.assertEqual(st, 401)
        st, _, h = self.req("POST", "/api/logout")
        self.assertIn("Max-Age=0", h["set-cookie"])
        type(self).cookie = None

    def test_secure_flag_behind_https_proxy(self):
        st, _, h = self.req("POST", "/api/login", {"pin": self.pin}, headers={"X-Forwarded-Proto": "https"})
        self.assertIn("; Secure", h["set-cookie"])

    def test_the_pin_is_kept_as_a_scrypt_verifier(self):
        self.assertTrue(self.srv.app.pin_hash.startswith("scrypt$"))
        self.assertNotIn(self.pin, self.srv.app.pin_hash)

    def test_login_body_guards(self):
        for cl in ("-1", "999999999", "abc"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            c.putrequest("POST", "/api/login")
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", cl)
            c.endheaders()
            r = c.getresponse()
            self.assertEqual(r.status, 400, cl)
            self.assertEqual(r.getheader("Connection"), "close")
            c.close()
        self.assertEqual(self.req("POST", "/api/login", {"pin": {"a": 1}})[0], 400)

    def test_rate_limit(self):
        codes = [self.req("POST", "/api/login", {"pin": "1111"})[0] for _ in range(8)]
        self.assertIn(429, codes)


class ConfigGuards(unittest.TestCase):
    def test_refuses_relative_dirs_and_no_auth_off_loopback(self):
        with self.assertRaises(SystemExit):
            Config(data_dir=Path("relative/dir"), pin="1", no_auth=False).validate()
        with self.assertRaises(SystemExit):
            Config(data_dir=Path(tempfile.gettempdir()) / "mh-cfg", no_auth=True, bind="192.0.2.10", pin=None).validate()
        # No credential at all is allowed now: the first visitor makes one with the setup code (test_first_run).


if __name__ == "__main__":
    unittest.main()
