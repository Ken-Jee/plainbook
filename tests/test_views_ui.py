from __future__ import annotations

import copy
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture
from moneyhub_oss.agents import scopes as agent_scopes
from moneyhub_oss.agents import tokens as agent_tokens
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from moneyhub_oss.views import schema, store

from .agent_state import seed_owner_state

ROOT = Path(__file__).resolve().parents[1]
AS_OF = date(2030, 6, 15)
PIN = "4242"
VIEW = "home"
MARKUP = "<img src=x onerror=alert(1)>"


class ViewsFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.money_db = root / "money.sqlite"
        fixture.build(cls.money_db, AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cfg = Config(bank_db=cls.money_db, data_dir=root / "hub", pin=PIN, no_auth=False,
                     bind="127.0.0.1", port=0, bank_source="demo")
        cls.srv = make_server(cfg)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        seed_owner_state(cls.srv.app.hub, cls.money_db)
        cls.cookie = None
        status, _, headers = cls.req("POST", "/api/login", {"pin": PIN}, cookie=False)
        if status != 200:
            raise AssertionError(f"login failed with {status}")
        cls.cookie = headers["set-cookie"].split(";")[0]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    @classmethod
    def req(cls, method, path, body=None, headers=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        h = {"Sec-Fetch-Site": "same-origin"}
        if body is not None:
            h["Content-Type"] = "application/json"
        if cookie and cls.cookie:
            h["Cookie"] = cls.cookie
        h.update(headers or {})
        supplied = {key.lower() for key in h}
        if (cookie and cls.cookie and method in ("POST", "PUT", "PATCH", "DELETE")
                and path != "/api/login" and "authorization" not in supplied
                and "x-csrf-token" not in supplied):
            code, session, _ = cls.req("GET", "/api/session")
            if code == 200 and session.get("csrf_required") and session.get("csrf_token"):
                h["X-CSRF-Token"] = session["csrf_token"]
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        ctype = r.getheader("Content-Type") or ""
        payload = json.loads(raw) if raw and ctype.startswith("application/json") else raw
        out = (r.status, payload, {k.lower(): v for k, v in r.getheaders()})
        c.close()
        return out

    def issue(self):
        return agent_tokens.issue(self.srv.app.hub.hub, "views ui", [("views", "read")])


class ViewsApi(ViewsFixture):
    def test_owner_cookie_lists_views_and_a_missing_cookie_is_401(self):
        self.assertEqual(self.req("GET", "/api/views", cookie=False)[0], 401)
        status, payload, _ = self.req("GET", "/api/views")
        self.assertEqual(status, 200)
        self.assertIn("home", [row["id"] for row in payload["views"]])
        self.assertEqual(payload["count"], len(payload["views"]))
        self.assertEqual(self.req("HEAD", "/api/views")[0], 200)

    def test_agent_bearer_tokens_are_refused_on_owner_routes(self):
        token = self.issue()
        headers = {"Authorization": "Bearer " + token["token"]}
        for method, path in (("GET", "/api/views"), ("GET", f"/api/views/{VIEW}"),
                             ("GET", f"/api/views/{VIEW}/data"), ("GET", f"/api/views/{VIEW}/revisions"),
                             ("POST", f"/api/views/{VIEW}/undo"), ("POST", f"/api/views/{VIEW}/reset")):
            with self.subTest(path=path):
                self.assertEqual(self.req(method, path, {} if method == "POST" else None, headers)[0], 401)

    def test_detail_data_and_revisions_match_the_store(self):
        status, view, _ = self.req("GET", f"/api/views/{VIEW}")
        self.assertEqual(status, 200)
        self.assertEqual(view["id"], "home")
        self.assertIn("layout", view)
        status, data, _ = self.req("GET", f"/api/views/{VIEW}/data")
        self.assertEqual(status, 200)
        self.assertEqual(data["view"], {k: view[k] for k in ("id", "name", "revision")})
        for page, layout in zip(data["pages"], view["layout"]["pages"], strict=True):
            self.assertEqual(page["id"], layout["id"])
            self.assertEqual([c["id"] for c in page["cards"]], [c["id"] for c in layout["cards"]])
            self.assertTrue(all("error" not in c["data"] for c in page["cards"]))
        with sqlite3.connect(self.money_db) as db:
            inputs = db.execute("SELECT a.type,b.current_cents FROM accounts a JOIN balances b USING(account_id) WHERE b.fetched_at=(SELECT MAX(fetched_at) FROM balances WHERE account_id=a.account_id)").fetchall()
        expected = sum((amount or 0) * (1 if kind in ("depository", "investment") else -1 if kind in ("credit", "loan") else 0) for kind, amount in inputs)
        net = next(c for p in data["pages"] for c in p["cards"] if c["id"] == "net-worth")
        self.assertEqual(net["data"]["value"], expected)
        status, payload, _ = self.req("GET", f"/api/views/{VIEW}/revisions")
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], len(payload["revisions"]))
        self.assertEqual(set(payload["revisions"][0]), {"revision", "at", "by", "token_id"})

    def test_owner_data_equals_render_view_data_under_a_full_grant(self):
        seed_owner_state(self.srv.app.hub, self.money_db)
        store.save(self.srv.app.hub.hub, "owner-parity", copy.deepcopy(store.DEFAULT_HOME),
                   "Owner parity", by="test")
        token = agent_tokens.issue(self.srv.app.hub.hub, "owner parity", [
            ("views", "read"),
            agent_scopes.Scope("transactions", "read", redaction="full"),
            agent_scopes.Scope("balances", "read", redaction="full"),
            agent_scopes.Scope("bills", "read", redaction="full"),
        ])
        status, out, _ = self.req("POST", "/api/agent/v1/call/render_view_data", {"id": "owner-parity"}, {"Authorization": "Bearer " + token["token"]}, cookie=False)
        self.assertEqual(status, 200, out)
        status, payload, _ = self.req("GET", "/api/views/owner-parity/data")
        self.assertEqual(status, 200)
        self.assertEqual(payload, out["result"])
        self.assertEqual([card["id"] for card in payload["pages"][0]["cards"]],
                         ["this-month", "net-worth", "coming-up", "by-category", "recent"])
        for card in payload["pages"][0]["cards"]:
            self.assertNotIn("error", card["data"])

    def test_owner_routes_refuse_a_full_grant_agent_bearer_after_the_rebase(self):
        seed_owner_state(self.srv.app.hub, self.money_db)
        token = agent_tokens.issue(self.srv.app.hub.hub, "owner bearer refusal", [
            ("views", "read"), ("views", "write"),
            agent_scopes.Scope("transactions", "read", redaction="full"),
            agent_scopes.Scope("balances", "read", redaction="full"),
            agent_scopes.Scope("bills", "read", redaction="full"),
        ])
        headers = {"Authorization": "Bearer " + token["token"]}
        for method, path in (("GET", "/api/views"), ("GET", f"/api/views/{VIEW}"),
                             ("GET", f"/api/views/{VIEW}/data"), ("GET", f"/api/views/{VIEW}/revisions"),
                             ("POST", f"/api/views/{VIEW}/undo"), ("POST", f"/api/views/{VIEW}/reset")):
            with self.subTest(path=path):
                self.assertEqual(self.req(method, path, {} if method == "POST" else None, headers)[0], 401)
                self.assertEqual(self.req(method, path, {} if method == "POST" else None, headers,
                                          cookie=False)[0], 401)

    def test_revisions_record_the_agent_token_that_changed_the_view(self):
        token = self.issue()
        store.save(self.srv.app.hub.hub, "agentmade", copy.deepcopy(store.DEFAULT_HOME), "Agent page",
                   by=f"token:{token['id']}", token_id=token["id"])
        status, payload, _ = self.req("GET", "/api/views/agentmade/revisions")
        self.assertEqual(status, 200)
        latest = payload["revisions"][-1]
        self.assertEqual((latest["token_id"], latest["by"]), (token["id"], f"token:{token['id']}"))
        self.assertIn("changed by assistant key #", (ROOT / "moneyhub_oss" / "static" / "app.js").read_text())

    def test_undo_and_reset_round_trip(self):
        original = store.get(self.srv.app.hub.hub, "home")
        layout = copy.deepcopy(original["layout"])
        layout["pages"][0]["title"] = "Changed"
        store.save(self.srv.app.hub.hub, "home", layout, "Home", by="test")
        self.assertEqual(self.req("GET", f"/api/views/{VIEW}")[1]["layout"]["pages"][0]["title"], "Changed")
        status, body, _ = self.req("POST", f"/api/views/{VIEW}/undo")
        self.assertEqual(status, 200)
        self.assertEqual(body["view"]["revision"], original["revision"])
        detail = self.req("GET", f"/api/views/{VIEW}")[1]
        self.assertEqual(detail["layout"], original["layout"])
        status, body, _ = self.req("POST", f"/api/views/{VIEW}/reset")
        self.assertEqual(status, 200)
        detail = self.req("GET", f"/api/views/{VIEW}")[1]
        self.assertEqual(detail["layout"], schema.normalise(store.DEFAULT_HOME))

    def test_cross_site_posts_are_refused_and_methods_are_limited(self):
        status, _, _ = self.req("POST", f"/api/views/{VIEW}/undo", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        self.assertEqual(self.req("POST", "/api/views", {})[0], 405)
        self.assertEqual(self.req("GET", f"/api/views/{VIEW}/undo")[0], 405)
        self.assertEqual(self.req("GET", "/api/views/nope")[0], 404)

    def test_markup_in_a_title_and_a_note_is_refused_by_the_schema(self):
        page = {"version": 1, "pages": [{"id": "home", "title": MARKUP,
                                         "cards": [{"id": "note", "title": "Note", "widget": "note", "options": {"text": "text"}}]}]}
        with self.assertRaises(schema.SchemaError):
            schema.normalise(page)
        note = {"version": 1, "pages": [{"id": "home", "title": "Home",
                                         "cards": [{"id": "note", "title": MARKUP, "widget": "note", "options": {"text": MARKUP}}]}]}
        with self.assertRaises(schema.SchemaError):
            schema.normalise(note)

    def test_a_markup_merchant_name_stays_untrusted_json(self):
        conn = sqlite3.connect(self.money_db)
        conn.execute("UPDATE transactions SET merchant_name=?", (MARKUP,))
        conn.commit()
        conn.close()
        layout = {"version": 1, "pages": [{"id": "home", "title": "Home", "cards": [
            {"id": "recent", "title": "Recent", "widget": "table",
             "query": {"source": "transactions", "metric": "sum", "limit": 10}}]}]}
        store.save(self.srv.app.hub.hub, "inject", layout, "Inject", by="test")
        status, payload, _ = self.req("GET", "/api/views/inject/data")
        self.assertEqual(status, 200)
        card = payload["pages"][0]["cards"][0]
        self.assertEqual(card["data"]["rows"][0]["untrusted"]["merchant"], MARKUP)
        self.assertNotIn("<img", json.dumps(payload).replace(MARKUP, ""))


class ViewsStatic(ViewsFixture):
    def block(self):
        js = (ROOT / "moneyhub_oss" / "static" / "app.js").read_text()
        start = js.index("function viewsLabel")
        end = js.index("const QUEUE", start)
        return js, js[start:end]

    @unittest.skipUnless(shutil.which("node"), "node is not available")
    def test_incomplete_balance_widget_escapes_source_and_keeps_review_link(self):
        card = {"widget": "stat", "data": {"source": MARKUP, "metric": "sum", "value": 123,
                "net_worth": {"exclusions": [{"reasons": ["unclassified", MARKUP]}]}}}
        done = subprocess.run([shutil.which("node"), "--input-type=module"], input=ViewsWidgets().script([card]), text=True, capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        html = json.loads(done.stdout)[0]
        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)
        self.assertIn("&lt;img", html)
        self.assertIn("Current total incomplete", html)
        self.assertEqual(re.findall(r'href="([^"]+)"', html), ["#/networth?at=accounts"])

    def test_a_card_error_renders_into_an_empty_box(self):
        _, block = self.block()
        start = block.index("function viewsCard")
        end = block.index("function viewsPageSection")
        body = block[start:end]
        self.assertIn("data.error", body)
        self.assertIn("esc(data.error)", body)
        self.assertIn('class="empty"', body)

    def test_a_truncated_card_says_partial_list(self):
        _, block = self.block()
        self.assertIn("data.truncated", block)
        self.assertIn("partial list", block)

    def test_the_views_page_is_linked_and_actions_are_wired(self):
        js, block = self.block()
        self.assertIn(f'"#/views/{VIEW}"', js)
        self.assertIn('state.route.tab.startsWith("views/")', js)
        self.assertIn('data-act="view-undo"', block)
        self.assertIn('data-act="view-reset"', block)
        self.assertIn('"/undo"', js)
        self.assertIn('"/reset"', js)


@unittest.skipUnless(shutil.which("node"), "node is not available")
class ViewsWidgets(ViewsFixture):
    PAYLOADS = ("<img src=x onerror=alert(1)>", '"><script>alert(1)</script>', "javascript:alert(1)")
    TAGS = {"section", "div", "p", "span", "table", "thead", "tbody", "tr", "th", "td"}
    ATTRS = {"class", "title", "data-kind"}

    def script(self, cards):
        js = (ROOT / "moneyhub_oss" / "static" / "app.js").read_text()
        block = js[js.index("function viewsLabel"):js.index("const QUEUE")]
        esc = re.search(r"^const esc = .*$", js, re.M).group(0)
        lrow = re.search(r"^const lrow = .*$", js, re.M).group(0)
        completeness = js[js.index("const exclusionNote"):js.index("function monthBars")]
        return (
            esc + "\n" + lrow + "\n" + completeness + "\n"
            'const CATS = { label: {}, path: {} };\n'
            'const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];\n'
            'const state = { today: "2030-06-15" };\n'
            'const money0 = (c) => "$" + (c / 100).toFixed(0);\n'
            'const fmt = { money: (c) => (c == null ? "" : "$" + (c / 100).toFixed(2)), date: (d) => String(d), '
            'month: (m) => String(m), rel: (d) => String(d), time: (t) => String(t) };\n'
            'const chartSlot = (kind, opts, fallback, cls) => `<div class="chart ${cls}" data-kind="${kind}">` + '
            'opts.points.map((p) => `<span class="pt" title="${esc(p.label)}">${esc(opts.format(p.value))}</span>`).join("") + "</div>";\n'
            + block + "\n"
            "const cards = " + json.dumps(cards) + ";\n"
            "process.stdout.write(JSON.stringify(cards.map((card) => viewsCard(card))));\n"
        )

    def cards(self):
        cards = []
        for payload in self.PAYLOADS:
            row = {"untrusted": {"merchant": payload}, "date": "2030-06-01", "amount_cents": -12345,
                   "category_path": payload}
            cards.extend([
                {"id": "note", "title": "Note", "widget": "note", "data": {"text": payload}},
                {"id": "list", "title": "List", "widget": "list", "data": {"rows": [row], "metric": "sum", "truncated": True}},
                {"id": "table", "title": "Table", "widget": "table", "data": {"rows": [row]}},
                {"id": "bar", "title": "Bar", "widget": "bar", "data": {"groups": [{"key": payload, "value": 123}],
                                                                       "group": "category", "metric": "sum"}},
                {"id": "calendar", "title": "Calendar", "widget": "calendar",
                 "data": {"rows": [{"next_date": "2030-06-01", "untrusted": {"merchant": payload}, "amount_cents": -1}]}},
                {"id": "stat", "title": "Stat", "widget": "stat", "data": {"metric": "sum", "value": 123, "source": "spending"}},
                {"id": "error", "title": "Error", "widget": "table", "data": {"error": payload}},
            ])
        return cards

    def test_every_widget_escapes_hostile_strings(self):
        cards = self.cards()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "views-widgets.mjs"
            path.write_text(self.script(cards))
            done = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual(len(out), len(cards))
        for index, html in enumerate(out):
            with self.subTest(card=cards[index]["id"]):
                for raw in ("<img", "<script"):
                    self.assertNotIn(raw, html)
                for name in re.findall(r"<\s*/?\s*([a-zA-Z][\w-]*)", html):
                    self.assertIn(name.lower(), self.TAGS, name)
                for tag in re.findall(r"<[a-zA-Z][^>]*>", html):
                    cleaned = re.sub(r'"[^"]*"', '""', tag)
                    self.assertNotRegex(cleaned.lower(), r"\s(href|src|on[a-z]+)\s*=")
                    for attr in re.findall(r"\s([a-zA-Z][\w:-]*)\s*=", cleaned):
                        self.assertIn(attr, self.ATTRS, tag)
                if cards[index]["id"] == "error":
                    self.assertIn('<div class="empty">', html)
                    for payload in self.PAYLOADS:
                        if "<" in payload:
                            self.assertNotIn(payload, html)
