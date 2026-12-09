from __future__ import annotations

import copy
import json
import os
import random
import tempfile
import unittest
import unittest.mock
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture, hubdb
from moneyhub_oss.agents import audit, mcp as agent_mcp, query as query_mod, scopes, tokens, tools as agent_tools
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.views import queries, schema, store

from .agent_state import seed_owner_state

AS_OF = date(2030, 6, 15)


def _plain_card(card_id="one", title="One", widget="stat", query=None, options=None):
    card = {"id": card_id, "title": title, "widget": widget}
    if query is not None:
        card["query"] = query
    if options is not None:
        card["options"] = options
    return card


def _plain_layout(cards=None, page_title="Home", page_id="home"):
    return {"version": 1, "pages": [{"id": page_id, "title": page_title, "cards": cards or [ _plain_card(query={"source": "spending"}) ]}]}


class ViewsCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.money_db = Path(cls.tmp.name) / "money.sqlite"
        fixture.build(cls.money_db, AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def setUp(self):
        self.local = tempfile.TemporaryDirectory()
        self.root = Path(self.local.name)
        cfg = Config(bank_db=self.money_db, data_dir=self.root / "hub", pin=None, no_auth=True, port=0,
                     bank_source="demo")
        self.hub = Hub(cfg)
        self.owner = seed_owner_state(self.hub, self.money_db)

    def tearDown(self):
        self.hub.close()
        self.local.cleanup()

    def issue(self, *specs):
        return tokens.issue(self.hub.hub, "views test", list(specs))

    def grant(self, token):
        return {"id": token["id"], "scopes": token["scopes"]}

    def call(self, token, name, args=None):
        return agent_mcp.call_tool(self.hub, self.grant(token), name, args or {})

    def audit(self, tool=None):
        rows = hubdb.rows(self.hub.hub, "SELECT * FROM agent_audit ORDER BY id")
        return [row for row in rows if tool is None or row["tool"] == tool]


class SchemaTests(ViewsCase):
    def test_the_default_home_passes_its_own_schema(self):
        layout = schema.normalise(store.DEFAULT_HOME)
        self.assertEqual(layout["version"], 1)
        self.assertEqual(layout["pages"][0]["id"], "home")
        for card in layout["pages"][0]["cards"]:
            self.assertIn(card["widget"], schema.WIDGETS)

    def test_random_invalid_layouts_are_rejected_not_crashes(self):
        valid = _plain_layout()
        bad_inputs = [None, [], "x", 7, {}, {"version": 1}, {"version": 2, "pages": []},
                      {"version": True, "pages": []}, {"version": 1, "pages": {}},
                      {"version": 1, "pages": [], "extra": 1}]
        cases = [copy.deepcopy(valid) for _ in range(12)]
        cases[0]["version"] = 2
        cases[1]["pages"] = []
        cases[2]["pages"][0]["id"] = "Home"
        cases[3]["pages"][0]["title"] = "x" * 81
        cases[4]["pages"][0]["cards"] = [copy.deepcopy(valid["pages"][0]["cards"][0]) for _ in range(31)]
        cases[5]["pages"][0]["cards"][0]["widget"] = "pie"
        cases[6]["pages"][0]["cards"][0]["id"] = "One"
        cases[7]["pages"][0]["cards"][0]["title"] = "x" * 81
        cases[8]["pages"][0]["cards"][0]["query"] = {}
        cases[9]["pages"][0]["cards"][0]["query"]["extra"] = 1
        cases[10]["pages"][0]["cards"][0]["title"] = "<b>bold</b>"
        cases[11]["pages"][0]["extra"] = 1
        for value in bad_inputs + cases:
            with self.subTest(value=value):
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(value)
        rng = random.Random(19)
        for _ in range(200):
            junk = {
                "version": rng.choice([0, 1, 2, "1", True, None, [], {}]),
                "pages": rng.choice([None, [], {}, "x", [{"id": rng.choice([1, "Bad", "home"]), "title": rng.choice([None, "", "<x>"]), "cards": rng.choice([None, {}, "x"])}]]),
            }
            with self.assertRaises(schema.SchemaError):
                schema.normalise(junk)

    def test_markup_links_and_scripts_are_refused(self):
        bad = ["<b>hi</b>", "javascript:alert(1)", "http://example.test", "HTTPS://EXAMPLE.TEST", "JavaScript:run()"]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(page_title=value))
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(cards=[_plain_card(title=value, query={"source": "spending"})]))
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(cards=[_plain_card(widget="note", title="Note",
                                                                     options={"text": value})]))

    def test_invisible_and_control_characters_are_refused(self):
        bad = ["\u202e", "\u200b", "a\u200bb", "\x85", "\u2066x\u2069", "\u200f", "\u200b" * 3]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(page_title="Title" + value))
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(page_title=value))
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(cards=[_plain_card(title="Card" + value, query={"source": "spending"})]))
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(cards=[_plain_card(widget="note", title="Note",
                                                                     options={"text": "text" + value})]))
        for value in ("\n\n", " \n ", "\u00a0\u00a0", ""):
            with self.subTest(value=value):
                with self.assertRaises(schema.SchemaError):
                    schema.normalise(_plain_layout(cards=[_plain_card(widget="note", title="Note",
                                                                     options={"text": value})]))
        with self.assertRaises(schema.SchemaError):
            schema.normalise(_plain_layout(page_title="\u00a0\u00a0"))
        kept = schema.normalise(_plain_layout(cards=[_plain_card(widget="note", title="Note",
                                                                options={"text": "line one\nline two"})]))
        self.assertEqual(kept["pages"][0]["cards"][0]["options"]["text"], "line one\nline two")
        self.assertEqual(schema.normalise(_plain_layout(page_title="Café ✓"))["pages"][0]["title"], "Café ✓")

    def test_title_and_note_limits(self):
        self.assertEqual(schema.normalise(_plain_layout(page_title="x" * 80))["pages"][0]["title"], "x" * 80)
        with self.assertRaises(schema.SchemaError):
            schema.normalise(_plain_layout(page_title="x" * 81))
        note = _plain_layout(cards=[_plain_card(widget="note", title="Note", options={"text": "x" * 2000})])
        self.assertEqual(schema.normalise(note)["pages"][0]["cards"][0]["options"]["text"], "x" * 2000)
        too_long = _plain_layout(cards=[_plain_card(widget="note", title="Note", options={"text": "x" * 2001})])
        with self.assertRaises(schema.SchemaError):
            schema.normalise(too_long)

    def test_unknown_keys_and_wrong_types_are_refused_everywhere(self):
        cases = [_plain_layout()]
        cases[0]["extra"] = 1
        page_extra = _plain_layout()
        page_extra["pages"][0]["extra"] = 1
        card_extra = _plain_layout()
        card_extra["pages"][0]["cards"][0]["extra"] = 1
        note_query = _plain_layout(cards=[_plain_card(widget="note", title="Note", query={"source": "spending"},
                                                     options={"text": "hello"})])
        note_option = _plain_layout(cards=[_plain_card(widget="note", title="Note", options={"text": "hi", "x": 1})])
        for value in [cases[0], page_extra, card_extra, note_query, note_option]:
            with self.assertRaises(schema.SchemaError):
                schema.normalise(value)

    def test_page_and_card_caps(self):
        cards = [_plain_card(f"c-{i}", f"Card {i}", query={"source": "spending"}) for i in range(30)]
        self.assertEqual(len(schema.normalise(_plain_layout(cards=cards))["pages"][0]["cards"]), 30)
        cards.append(_plain_card("c-30", "Card 30", query={"source": "spending"}))
        with self.assertRaises(schema.SchemaError):
            schema.normalise(_plain_layout(cards=cards))
        pages = [{"id": f"p-{i}", "title": f"Page {i}", "cards": []} for i in range(10)]
        self.assertEqual(len(schema.normalise({"version": 1, "pages": pages})["pages"]), 10)
        pages.append({"id": "p-10", "title": "Page 10", "cards": []})
        with self.assertRaises(schema.SchemaError):
            schema.normalise({"version": 1, "pages": pages})


class QueryTests(ViewsCase):
    def test_unknown_keys_and_bad_values_are_refused(self):
        bad = [
            {"source": "nope"},
            {"source": "transactions", "extra": 1},
            {"source": "transactions", "filter": {"nope": "x"}},
            {"source": "transactions", "filter": {"from": "2030-13-01"}},
            {"source": "transactions", "filter": {"from": "2030-06-10", "to": "2030-06-01"}},
            {"source": "transactions", "group": "year"},
            {"source": "transactions", "metric": "median"},
            {"source": "transactions", "limit": 0},
            {"source": "transactions", "limit": True},
            {"source": "transactions", "limit": 501},
            {"source": "spending", "filter": {"account": "acc_chk_synthetic"}},
            {"source": "spending", "group": "month"},
            {"source": "spending", "filter": {"from": "2030-06-01"}},
            {"source": "balances", "group": "category"},
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(queries.QueryError):
                    queries.normalise(value)
        self.assertEqual(queries.normalise({"source": "transactions"})["metric"], "sum")

    def test_an_account_outside_the_grant_is_denied(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", accounts=(fixture.CHK,), redaction="full"))
        q = query_mod.Query(self.hub, grant)
        with self.assertRaises(query_mod.AgentDenied):
            queries.run(q, {"source": "transactions", "filter": {"account": fixture.CARD}})
        self.assertEqual(queries.run(q, {"source": "transactions", "filter": {"account": fixture.CHK}})["source"],
                         "transactions")

    def test_dates_outside_the_window_are_clipped(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", accounts=(fixture.CHK,),
                                             date_from="2030-06-01", date_to="2030-06-30"))
        q = query_mod.Query(self.hub, grant)
        found = queries.run(q, {"source": "transactions", "filter": {"from": "1999-01-01", "to": "2099-12-31"},
                                "limit": 500})
        self.assertGreater(found["count"], 0)
        for row in found["rows"]:
            self.assertGreaterEqual(row["date"], "2030-06-01")
            self.assertLessEqual(row["date"], "2030-06-30")

    def test_a_masked_account_cannot_be_a_filter(self):
        masked_grant = scopes.Grant.of(scopes.Scope("transactions", "read"))
        masked_query = query_mod.Query(self.hub, masked_grant)
        found = queries.run(masked_query, {"source": "transactions", "limit": 5})
        masked = found["rows"][0]["account_id"]
        self.assertTrue(masked.startswith("****"))
        with self.assertRaises(query_mod.AgentDenied) as caught:
            queries.run(masked_query, {"source": "transactions", "filter": {"account": masked}})
        self.assertEqual(str(caught.exception), "an account filter requires a full-redaction grant")
        full = query_mod.Query(self.hub, scopes.Grant.of(scopes.Scope("transactions", "read", redaction="full")))
        with self.assertRaises(query_mod.AgentInputError):
            queries.run(full, {"source": "transactions", "filter": {"account": masked}})

    def test_any_account_filter_on_a_masked_grant_gets_the_agent_message(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read"), scopes.Scope("balances", "read"))
        q = query_mod.Query(self.hub, grant)
        cases = [
            {"source": "transactions", "filter": {"account": fixture.CHK}},
            {"source": "transactions", "filter": {"account": "acc_missing_synthetic"}},
            {"source": "transactions", "filter": {"account": "****etic"}},
            {"source": "balances", "filter": {"account": fixture.CARD}},
        ]
        for query in cases:
            with self.subTest(query=query):
                with self.assertRaises(query_mod.AgentDenied) as caught:
                    queries.run(q, query)
                self.assertEqual(str(caught.exception), "an account filter requires a full-redaction grant")

    def test_dsl_dates_are_strict_iso_days(self):
        good = ["2030-06-01", "2000-02-29", "2030-12-31"]
        bad = ["20300601", "2030-W14-1", "2030-6-1", "+2030-06-01", "2030-02-30", "٢٠٣٠-٠٦-٠١",
               "2030-06-01T00:00", " 2030-06-01", "2030-06-01 "]
        for value in good:
            with self.subTest(value=value):
                spec = queries.normalise({"source": "transactions", "filter": {"from": value}})
                self.assertEqual(spec["filter"]["from"], value)
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(queries.QueryError):
                    queries.normalise({"source": "transactions", "filter": {"from": value}})
                with self.assertRaises(queries.QueryError):
                    queries.normalise({"source": "transactions", "filter": {"to": value}})

    def test_transaction_totals_cover_the_whole_window_at_every_limit(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read"))
        q = query_mod.Query(self.hub, grant)
        exact = {"source": "transactions", "filter": {"category": "dining.restaurants"}}
        found = {limit: queries.run(q, dict(exact, limit=limit)) for limit in (5, 50, 500)}
        counts = {limit: row["count"] for limit, row in found.items()}
        values = {limit: row["value"] for limit, row in found.items()}
        self.assertEqual(len(set(counts.values())), 1)
        self.assertEqual(len(set(values.values())), 1)
        self.assertGreater(counts[500], 50)
        self.assertLessEqual(counts[500], 500)
        self.assertEqual([len(found[limit]["rows"]) for limit in (5, 50, 500)], [5, 50, counts[500]])
        self.assertEqual([found[limit]["truncated"] for limit in (5, 50, 500)], [True, True, False])
        self.assertEqual(found[500]["value"], sum(row["amount_cents"] for row in found[500]["rows"]))
        wide = {limit: queries.run(q, {"source": "transactions", "filter": {"category": "dining"}, "metric": "count",
                                       "limit": limit}) for limit in (5, 50, 500)}
        self.assertEqual(len({row["count"] for row in wide.values()}), 1)
        self.assertEqual({row["value"] for row in wide.values()}, {wide[500]["count"]})
        self.assertGreaterEqual(wide[500]["count"], counts[500])
        self.assertGreater(wide[500]["count"], 500)
        self.assertTrue(wide[500]["truncated"])

    def test_a_card_with_every_row_outside_the_grant_renders_empty(self):
        grant = scopes.Grant.of(
            scopes.Scope("transactions", "read", date_from="2040-01-01", date_to="2040-12-31"),
            scopes.Scope("bills", "read", date_from="2040-01-01", date_to="2040-12-31"))
        q = query_mod.Query(self.hub, grant)
        layout = _plain_layout(cards=[
            _plain_card("recent", "Recent", "table", {"source": "transactions", "limit": 10}),
            _plain_card("bills", "Bills", "list", {"source": "bills", "limit": 10}),
        ])
        rendered = queries.render(q, layout)
        for card in rendered["pages"][0]["cards"]:
            with self.subTest(card=card["id"]):
                self.assertNotIn("error", card["data"])
                self.assertEqual(card["data"]["count"], 0)
                self.assertEqual(card["data"]["rows"], [])

    def test_one_bad_card_is_contained_and_audited(self):
        token = self.issue(("views", "read"), ("views", "write"), ("transactions", "read"))
        layout = _plain_layout(cards=[
            _plain_card("good", "Good", "table", {"source": "transactions", "limit": 3}),
            _plain_card("bad", "Bad", "table", {"source": "transactions", "filter": {"account": fixture.CHK}}),
            _plain_card("note", "Note", "note", options={"text": "Plain note"}),
        ])
        self.assertEqual(self.call(token, "set_view", {"id": "home", "layout": layout}).status, 200)
        out = self.call(token, "render_view_data", {"id": "home"})
        self.assertEqual(out.status, 200, out.message)
        cards = {card["id"]: card for card in out.payload["result"]["pages"][0]["cards"]}
        self.assertEqual(cards["good"]["data"]["source"], "transactions")
        self.assertEqual(cards["note"]["data"], {"text": "Plain note"})
        self.assertEqual(cards["bad"]["data"], {"error": "this card could not be rendered"})
        rows = self.audit("render_view_data")
        self.assertEqual([row["allowed"] for row in rows], [0, 1])
        self.assertTrue(all(row["token_id"] == token["id"] for row in rows))
        self.assertTrue(audit.verify_chain(self.hub.hub))

    def test_an_unexpected_card_error_is_contained_with_a_generic_message(self):
        token = self.issue(("views", "read"), ("views", "write"))
        layout = _plain_layout(cards=[_plain_card("boom", "Boom", "table", {"source": "transactions"})])
        self.assertEqual(self.call(token, "set_view", {"id": "home", "layout": layout}).status, 200)
        with unittest.mock.patch.object(queries, "_transactions", side_effect=RuntimeError("private detail")):
            out = self.call(token, "render_view_data", {"id": "home"})
        self.assertEqual(out.status, 200, out.message)
        data = out.payload["result"]["pages"][0]["cards"][0]["data"]
        self.assertEqual(data, {"error": "this card could not be rendered"})
        self.assertNotIn("private detail", json.dumps(out.payload))
        rows = self.audit("render_view_data")
        self.assertEqual(rows[-2]["allowed"], 0)
        self.assertTrue(audit.verify_chain(self.hub.hub))

    def test_a_card_outside_the_data_grant_is_denied(self):
        q = query_mod.Query(self.hub, scopes.Grant.of(("views", "read")))
        with self.assertRaises(query_mod.AgentDenied):
            queries.run(q, {"source": "transactions"})

    def test_grouping_and_metrics_are_consistent(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", accounts=(fixture.CHK,)))
        q = query_mod.Query(self.hub, grant)
        found = queries.run(q, {"source": "transactions", "group": "month", "limit": 500})
        self.assertEqual(sum(group["value"] for group in found["groups"]), found["value"])
        counted = queries.run(q, {"source": "transactions", "group": "month", "metric": "count", "limit": 500})
        self.assertEqual(sum(group["count"] for group in counted["groups"]), counted["count"])
        self.assertEqual(counted["value"], counted["count"])

    def test_spending_accepts_a_whole_month(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read"))
        q = query_mod.Query(self.hub, grant)
        found = queries.run(q, {"source": "spending", "filter": {"from": "2030-05-01", "to": "2030-05-31"},
                                "group": "category"})
        self.assertEqual(found["source"], "spending")
        self.assertGreater(found["count"], 0)
        self.assertTrue(found["groups"])

    def test_spending_count_is_matching_transactions_with_category_filters(self):
        q = query_mod.Query(self.hub, scopes.Grant.of(scopes.Scope("transactions", "read")))
        summary = q.spending_summary()
        counted = queries.run(q, {"source": "spending", "metric": "count"})
        self.assertEqual(counted["value"], summary["transaction_count"])
        self.assertNotEqual(counted["value"], summary["total_cents"])
        category = summary["by_category"][0]["category"]
        rows = q._rows(None, summary["from"], summary["to"], None, None, "transactions")
        expected = sum(1 for row in rows if row["amount_cents"] <= 0 and query_mod.engine.is_spend(row)
                       and q.tax.ancestors(q.tax.normalise(row.get("category") or "other"))[0] == category)
        self.assertGreater(expected, 1)
        filtered = queries.run(q, {"source": "spending", "metric": "count", "filter": {"category": category}})
        self.assertEqual(filtered["value"], expected)
        self.assertEqual(filtered["count"], expected)
        self.assertEqual(queries.run(q, {"source": "spending", "metric": "sum"})["value"], summary["total_cents"])
        self.assertEqual(queries.run(q, {"source": "spending", "metric": "count", "filter": {"category": "absent"}})["value"], 0)


class StoreTests(ViewsCase):
    def test_default_home_is_seeded_and_sane(self):
        view = store.get(self.hub.hub)
        self.assertEqual((view["id"], view["name"], view["revision"]), ("home", "Home", 1))
        self.assertEqual(view["layout"], schema.normalise(store.DEFAULT_HOME))
        self.assertEqual(len(store.revisions(self.hub.hub)), 1)

    def test_every_save_is_a_new_revision_and_undo_walks_back(self):
        first = _plain_layout(cards=[_plain_card(title="First", query={"source": "spending"})])
        second = _plain_layout(cards=[_plain_card(title="Second", query={"source": "spending"})])
        saved = store.save(self.hub.hub, "home", first)
        self.assertEqual(saved["revision"], 2)
        saved = store.save(self.hub.hub, "home", second)
        self.assertEqual(saved["revision"], 3)
        self.assertEqual(store.get(self.hub.hub)["layout"]["pages"][0]["cards"][0]["title"], "Second")
        undone = store.undo(self.hub.hub)
        self.assertEqual(undone["revision"], 2)
        self.assertEqual(store.get(self.hub.hub)["layout"]["pages"][0]["cards"][0]["title"], "First")
        undone = store.undo(self.hub.hub)
        self.assertEqual(undone["revision"], 1)
        with self.assertRaises(store.StoreError):
            store.undo(self.hub.hub)
        self.assertEqual(len(store.revisions(self.hub.hub)), 3)

    def test_undo_follows_the_parent_when_a_save_follows_an_undo(self):
        first = _plain_layout(cards=[_plain_card(title="First", query={"source": "spending"})])
        second = _plain_layout(cards=[_plain_card(title="Second", query={"source": "spending"})])
        third = _plain_layout(cards=[_plain_card(title="Third", query={"source": "spending"})])
        store.save(self.hub.hub, "home", first)
        store.save(self.hub.hub, "home", second)
        self.assertEqual(store.undo(self.hub.hub)["revision"], 2)
        saved = store.save(self.hub.hub, "home", third)
        self.assertEqual(saved["revision"], 4)
        undone = store.undo(self.hub.hub)
        self.assertEqual(undone["revision"], 2)
        self.assertEqual(store.get(self.hub.hub)["layout"]["pages"][0]["cards"][0]["title"], "First")
        self.assertEqual(store.undo(self.hub.hub)["revision"], 1)
        self.assertEqual(len(store.revisions(self.hub.hub)), 4)

    def test_reset_restores_the_built_in_default(self):
        store.save(self.hub.hub, "home",
                   _plain_layout(cards=[_plain_card(title="Custom", query={"source": "spending"})]))
        saved = store.reset(self.hub.hub)
        self.assertEqual(saved["revision"], 3)
        self.assertEqual(store.get(self.hub.hub)["layout"], schema.normalise(store.DEFAULT_HOME))
        self.assertEqual(len(store.revisions(self.hub.hub)), 3)

    def test_an_invalid_layout_is_not_saved(self):
        with self.assertRaises(schema.SchemaError):
            store.save(self.hub.hub, "home", {"version": 2, "pages": []})
        self.assertEqual(store.get(self.hub.hub)["revision"], 1)
        self.assertEqual(len(store.revisions(self.hub.hub)), 1)

    def test_a_custom_view_without_history_cannot_undo(self):
        store.save(self.hub.hub, "custom", _plain_layout(page_id="custom"))
        self.assertEqual(store.get(self.hub.hub, "custom")["revision"], 1)
        with self.assertRaises(store.StoreError):
            store.undo(self.hub.hub, "custom")

    def test_stored_garbage_is_refused_on_read(self):
        store.get(self.hub.hub)
        self.hub.hub.execute("UPDATE views SET layout_json='not json' WHERE id='home'")
        with self.assertRaises(store.StoreError):
            store.get(self.hub.hub)

    def test_a_store_holds_at_most_twenty_views(self):
        for i in range(19):
            store.save(self.hub.hub, f"view-{i}", _plain_layout(page_id=f"page-{i}"))
        self.assertEqual(len(store.list(self.hub.hub)), 20)
        with self.assertRaises(store.StoreLimit) as caught:
            store.save(self.hub.hub, "overflow", _plain_layout(page_id="overflow"))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(store.list(self.hub.hub)), 20)
        self.assertEqual(store.get(self.hub.hub, "view-18")["revision"], 1)

    def test_a_view_keeps_fifty_revisions_and_the_default(self):
        for i in range(55):
            store.save(self.hub.hub, "home", _plain_layout(page_title=f"Home {i}"))
        rows = store.revisions(self.hub.hub)
        revisions = [row["revision"] for row in rows]
        self.assertEqual(len(rows), 50)
        self.assertEqual(revisions, sorted(revisions))
        self.assertIn(1, revisions)
        current = store.get(self.hub.hub)["revision"]
        self.assertEqual(current, 56)
        self.assertIn(current, revisions)
        self.assertEqual(len(store.revisions(self.hub.hub)), 50)

    def test_only_home_has_a_default(self):
        with self.assertRaises(store.StoreError):
            store.reset(self.hub.hub, "custom")


class ToolTests(ViewsCase):
    def _searchable_layout(self):
        return _plain_layout(cards=[
            _plain_card("spend", "This month", "stat", {"source": "spending", "metric": "sum"}),
            _plain_card("net", "Net worth", "stat", {"source": "balances", "metric": "sum"}),
            _plain_card("bills", "Coming up", "list", {"source": "bills", "limit": 6}),
            _plain_card("recent", "Recent", "table", {"source": "transactions", "limit": 5}),
            _plain_card("note", "Note", "note", options={"text": "Plain note"}),
        ])

    def test_get_set_and_render_through_the_tool_table(self):
        token = self.issue(("views", "read"), ("views", "write"), ("transactions", "read"),
                           ("balances", "read"), ("bills", "read"))
        out = self.call(token, "set_view", {"id": "home", "layout": self._searchable_layout()})
        self.assertEqual(out.status, 200, out.message)
        self.assertEqual(out.payload["undo"], 2)
        self.assertEqual(out.payload["result"]["undo_id"], 2)
        got = self.call(token, "get_view", {"id": "home"})
        self.assertEqual(got.status, 200)
        self.assertEqual(got.payload["result"]["revision"], 2)
        newest = store.revisions(self.hub.hub)[-1]
        self.assertEqual((newest["revision"], newest["token_id"], newest["by"]),
                         (2, token["id"], f"token:{token['id']}"))
        rendered = self.call(token, "render_view_data", {"id": "home"})
        self.assertEqual(rendered.status, 200, rendered.message)
        cards = rendered.payload["result"]["pages"][0]["cards"]
        self.assertEqual([card["id"] for card in cards], ["spend", "net", "bills", "recent", "note"])
        self.assertEqual(cards[-1]["data"], {"text": "Plain note"})
        self.assertNotIn("html", json.dumps(rendered.payload["result"]).lower())
        self.assertTrue(all(isinstance(card["data"], dict) for card in cards))

    def test_a_masked_token_sees_no_full_account_id_in_a_saved_layout(self):
        layout = _plain_layout(cards=[
            _plain_card("spend", "Spend", "table", {"source": "transactions", "filter": {"account": fixture.CHK}}),
            _plain_card("worth", "Worth", "stat", {"source": "balances", "filter": {"account": fixture.CARD}}),
        ])
        store.save(self.hub.hub, "shared", layout, "Shared", by="test")
        masked = self.issue(("views", "read"),
                            scopes.Scope("transactions", "read", accounts=(fixture.CHK,), redaction="masked"))
        got = self.call(masked, "get_view", {"id": "shared"})
        self.assertEqual(got.status, 200, got.message)
        text = json.dumps(got.payload)
        self.assertNotIn(fixture.CHK, text)
        self.assertNotIn(fixture.CARD, text)
        filters = [card["query"]["filter"]["account"] for card in got.payload["result"]["layout"]["pages"][0]["cards"]]
        q = query_mod.Query(self.hub, scopes.Grant.of(scopes.Scope("transactions", "read")))
        self.assertEqual(filters, [q.masked_id(fixture.CHK), q.masked_id(fixture.CARD)])
        self.assertNotEqual(filters[0], filters[1])
        full = self.issue(("views", "read"),
                          scopes.Scope("transactions", "read", accounts=(fixture.CHK,), redaction="full"),
                          scopes.Scope("balances", "read", accounts=(fixture.CARD,), redaction="full"))
        got = self.call(full, "get_view", {"id": "shared"})
        self.assertEqual(got.status, 200, got.message)
        filters = [card["query"]["filter"]["account"] for card in got.payload["result"]["layout"]["pages"][0]["cards"]]
        self.assertEqual(filters, [fixture.CHK, fixture.CARD])

    def test_the_default_home_renders_for_a_broad_grant(self):
        token = self.issue(("views", "read"), ("transactions", "read"), ("balances", "read"), ("bills", "read"))
        out = self.call(token, "render_view_data", {"id": "home"})
        self.assertEqual(out.status, 200, out.message)
        cards = out.payload["result"]["pages"][0]["cards"]
        self.assertEqual([card["id"] for card in cards],
                         ["this-month", "net-worth", "coming-up", "by-category", "recent"])
        self.assertEqual(cards[1]["data"]["source"], "balances")
        self.assertEqual(cards[0]["data"]["source"], "spending")

    def test_every_default_home_card_works_get_set_and_render_with_owner_state(self):
        self.assertTrue(self.owner["transaction_id"])
        self.assertGreaterEqual(self.hub.hub.execute("SELECT count(*) FROM txn_overrides").fetchone()[0], 1)
        self.assertGreaterEqual(self.hub.hub.execute("SELECT count(*) FROM rules").fetchone()[0], 1)
        self.assertGreaterEqual(self.hub.hub.execute("SELECT count(*) FROM receipt_links").fetchone()[0], 1)
        token = self.issue(("views", "read"), ("views", "write"), ("transactions", "read"),
                           ("balances", "read"), ("bills", "read"))
        got = self.call(token, "get_view", {"id": "home"})
        self.assertEqual(got.status, 200, got.message)
        self.assertEqual(got.payload["result"]["revision"], 1)
        saved = self.call(token, "set_view", {"id": "home", "layout": store.DEFAULT_HOME})
        self.assertEqual(saved.status, 200, saved.message)
        self.assertEqual(saved.payload["result"]["view"]["revision"], 2)
        got = self.call(token, "get_view", {"id": "home"})
        self.assertEqual(got.payload["result"]["layout"], schema.normalise(store.DEFAULT_HOME))
        rendered = self.call(token, "render_view_data", {"id": "home"})
        self.assertEqual(rendered.status, 200, rendered.message)
        cards = rendered.payload["result"]["pages"][0]["cards"]
        self.assertEqual([card["id"] for card in cards],
                         ["this-month", "net-worth", "coming-up", "by-category", "recent"])
        for card in cards:
            with self.subTest(card=card["id"]):
                self.assertIsInstance(card["data"], dict)
                self.assertNotIn("error", card["data"])
                self.assertIn("source", card["data"])

    def test_a_token_without_views_write_cannot_set_view(self):
        token = self.issue(("views", "read"), ("transactions", "read"))
        out = self.call(token, "set_view", {"id": "home", "layout": self._searchable_layout()})
        self.assertEqual(out.status, 403)
        rows = self.audit("set_view")
        self.assertEqual((len(rows), rows[-1]["allowed"], rows[-1]["token_id"]), (1, 0, token["id"]))
        self.assertEqual(store.get(self.hub.hub)["revision"], 1)

    def test_a_token_without_views_read_cannot_get_or_render(self):
        token = self.issue(("transactions", "read"))
        self.assertEqual(self.call(token, "get_view", {}).status, 403)
        self.assertEqual(self.call(token, "render_view_data", {}).status, 403)

    def test_a_card_outside_the_grant_is_contained_and_audited(self):
        token = self.issue(("views", "read"), ("views", "write"),
                           scopes.Scope("transactions", "read", accounts=(fixture.CHK,), redaction="full"))
        layout = _plain_layout(cards=[_plain_card("bad", "Bad", "table",
                                                  {"source": "transactions", "filter": {"account": fixture.CARD}})])
        self.assertEqual(self.call(token, "set_view", {"layout": layout}).status, 200)
        out = self.call(token, "render_view_data", {"id": "home"})
        self.assertEqual(out.status, 200)
        self.assertEqual(out.payload["result"]["pages"][0]["cards"][0]["data"],
                         {"error": "this card could not be rendered"})
        rows = self.audit("render_view_data")
        self.assertEqual([row["allowed"] for row in rows], [0, 1])
        self.assertEqual(rows[0]["token_id"], token["id"])

    def test_writes_are_audited_and_the_chain_verifies(self):
        token = self.issue(("views", "read"), ("views", "write"), ("transactions", "read"))
        self.assertEqual(self.call(token, "set_view", {"layout": self._searchable_layout()}).status, 200)
        self.assertEqual(self.call(token, "get_view", {}).status, 200)
        rows = self.audit()
        by_tool = {row["tool"]: row for row in rows}
        self.assertEqual((by_tool["set_view"]["data_type"], by_tool["set_view"]["mode"]), ("views", "write"))
        self.assertEqual((by_tool["set_view"]["allowed"], by_tool["set_view"]["rows"]), (1, 1))
        self.assertEqual(by_tool["set_view"]["write_ref"], "2")
        self.assertEqual(by_tool["get_view"]["mode"], "read")
        self.assertTrue(audit.verify_chain(self.hub.hub))

    def test_set_view_answers_409_when_the_store_is_full(self):
        token = self.issue(("views", "read"), ("views", "write"))
        for i in range(19):
            out = self.call(token, "set_view", {"id": f"view-{i}", "layout": _plain_layout(page_id=f"page-{i}")})
            self.assertEqual(out.status, 200, out.message)
        out = self.call(token, "set_view", {"id": "overflow", "layout": _plain_layout(page_id="overflow")})
        self.assertEqual(out.status, 409)
        self.assertEqual(len(store.list(self.hub.hub)), 20)

    def test_a_failed_audit_row_rolls_the_save_back(self):
        token = self.issue(("views", "read"), ("views", "write"))
        with unittest.mock.patch.object(audit, "record", side_effect=RuntimeError("audit down")):
            out = self.call(token, "set_view", {"layout": self._searchable_layout()})
        self.assertEqual(out.status, 500)
        self.assertEqual(store.get(self.hub.hub)["revision"], 1)
        self.assertEqual(len(store.revisions(self.hub.hub)), 1)
        self.assertEqual(hubdb.rows(self.hub.hub, "SELECT * FROM views WHERE id='home'")[0]["revision"], 1)

    def test_markup_is_refused_by_set_view_and_leaves_the_revision_alone(self):
        token = self.issue(("views", "read"), ("views", "write"))
        layout = _plain_layout(cards=[_plain_card("x", "<script>alert(1)</script>", query={"source": "spending"})])
        out = self.call(token, "set_view", {"layout": layout})
        self.assertEqual(out.status, 400)
        self.assertEqual(store.get(self.hub.hub)["revision"], 1)
        rows = self.audit("set_view")
        self.assertEqual(rows[-1]["allowed"], 1)

    def test_tools_are_listed_only_with_their_grant(self):
        views = tokens.issue(self.hub.hub, "reader", [("views", "read")])
        names = {tool.name for tool in agent_tools.listed(views["scopes"])}
        self.assertEqual(names, {"get_view", "render_view_data"})
        both = tokens.issue(self.hub.hub, "writer", [("views", "read"), ("views", "write")])
        names = {tool.name for tool in agent_tools.listed(both["scopes"])}
        self.assertEqual(names, {"get_view", "render_view_data", "set_view"})
