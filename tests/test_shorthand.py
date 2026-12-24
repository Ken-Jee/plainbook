from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import unittest
from datetime import date, timedelta
from pathlib import Path

from moneyhub_oss import fixture, migrations
from moneyhub_oss.agents import query as query_mod
from moneyhub_oss.agents import scopes, tools
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.shorthand import COMMANDS, _clean

AS_OF = date(2030, 6, 15)
ROOT = Path(__file__).resolve().parents[1]
STAMP = "2030-06-15T06:31:00+00:00"


def seed_owner(hub, bank: Path) -> dict:
    conn = sqlite3.connect(bank)
    try:
        coffee = conn.execute("SELECT transaction_id FROM transactions WHERE merchant_name='Bean There' "
                              "ORDER BY date DESC, transaction_id LIMIT 1").fetchone()[0]
        costbox = conn.execute("SELECT transaction_id FROM transactions WHERE merchant_name='Costbox' AND amount_cents > 0 "
                               "ORDER BY date DESC, transaction_id LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    label = "Bean There\u202e Coffee\x1b[31m\u061c\ufeff\u2066\x85"
    hub.hub.execute("INSERT INTO txn_overrides(transaction_id, category, merchant_label, note, updated_at) VALUES(?,?,?,?,?)",
                    (coffee, "dining.coffee", label, "owner note", STAMP))
    hub.hub.execute("INSERT INTO rules(pattern, field, category, label, created_at) VALUES(?,?,?,?,?)",
                    ("freshmart", "any", "groceries", "Neighbourhood Grocer", STAMP))
    rid = hub.hub.execute("INSERT INTO receipts(created_at, updated_at, status, source, store, total_cents) VALUES(?,?,?,?,?,?)",
                          (STAMP, STAMP, "decoded", "camera", "costbox", 12000)).lastrowid
    hub.hub.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, category, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?)", (rid, costbox, "linked", "groceries", STAMP, STAMP))
    hub.hub.commit()
    return {"coffee": coffee, "costbox": costbox, "receipt": rid, "label": label}


def check_due_like_the_app(command: list[str]) -> None:
    """`short due` gives the days the app gives: a late bill, a moved one on its new day and no skipped one. Used for both programs."""
    from unittest import mock
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fixture.seed_hub(hub := Hub(Config(bank_db=root / "bank.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bank_source="demo")),
                         fixture.build(root / "bank.sqlite", AS_OF)["payday_anchor"])
        env = {**os.environ, "MONEYHUB_DATA_DIR": str(root / "hub"), "MONEYHUB_BANK_DB": str(root / "bank.sqlite"), "PYTHONPATH": str(ROOT)}

        def app_on(day: date) -> list:
            with mock.patch.dict(os.environ, MONEYHUB_TODAY=day.isoformat()):
                hub._cache = None
                bills = {b["id"] for b in query_mod.Query(hub, scopes.Grant.of(*(scopes.Scope(k, "read", redaction="full")
                                                          for k in ("accounts", "balances", "transactions", "bills")))).list_bills()["bills"]}
                return [o for o in hub.data()["projection"]["occurrences"] if (o["key"] if "|" in o["key"] else o["bill_id"]) in bills]

        def short_on(day: date) -> dict:
            out = subprocess.run([*command, "short", "due", "14", "--json"], cwd=ROOT, env={**env, "MONEYHUB_TODAY": day.isoformat()},
                                 capture_output=True, text=True, timeout=60)
            assert out.returncode == 0, out.stderr
            return {b["id"]: (b["due_on"], b["amount_cents"], b.get("late")) for b in json.loads(out.stdout)["bills"]}

        def first(app: list, end: date) -> dict:
            rows: dict = {}
            for o in app:
                rows.setdefault(o["key"] if "|" in o["key"] else o["bill_id"], (o["date"], o["amount_cents"], o["late"]))
            return {k: v for k, v in rows.items() if v[0] <= end.isoformat()}
        moved, skipped = [o for o in app_on(AS_OF) if o["source"] == "detected" and o["cadence"] == "monthly" and AS_OF.isoformat() < o["date"] < "2030-06-29"][:2]
        for o, field, value in ((moved, "day", (date.fromisoformat(moved["date"]) + timedelta(days=9)).isoformat()), (moved, "amount", "4321"), (skipped, "skip", "1")):
            hub.hub.execute("INSERT INTO series_rules(series_key, field, value, scope, from_date, created_at) VALUES(?,?,?,'one',?,?)",
                            (o["key"], field, value, o["orig_date"], STAMP))
        hub.hub.commit()
        days = [AS_OF + timedelta(days=n) for n in range(0, 24, 3)]
        wanted = [first(app_on(day), day + timedelta(days=14)) for day in days]
        hub.close()
        subprocess.run([*command, "migrate"], cwd=ROOT, env=env, check=True, capture_output=True, timeout=60)  # the Rust program's store is newer
        seen = []
        for day, want in zip(days, wanted):
            got = short_on(day)
            assert {k: got.get(k) for k in want} == want, (day, want, got)
            seen += [v[2] for v in got.values()] + [("moved", v[1]) for k, v in got.items() if k == moved["key"]]
            assert skipped["key"] not in got or got[skipped["key"]][0] > skipped["date"], (day, got)
        assert True in seen and ("moved", 4321) in seen, seen


class ShorthandTest(unittest.TestCase):
    def test_due_gives_the_days_the_app_gives(self):
        check_due_like_the_app([sys.executable, "-m", "moneyhub_oss"])

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.bank = cls.root / "bank.sqlite"
        counts = fixture.build(cls.bank, AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cfg = Config(bank_db=cls.bank, data_dir=cls.root / "hub", pin=None, no_auth=True, bank_source="demo")
        cls.hub = Hub(cfg)
        fixture.seed_hub(cls.hub, counts["payday_anchor"])
        cls.owner = seed_owner(cls.hub, cls.bank)
        ends = (AS_OF + timedelta(days=3)).isoformat()
        cls.hub.hub.execute("UPDATE bills SET state='confirmed', trial_state='confirmed', trial_ends_on=? WHERE label='Notewise'",
                            (ends,))
        cls.hub.hub.commit()
        cls.env = os.environ.copy()
        cls.env["MONEYHUB_DATA_DIR"] = str(cls.root / "hub")
        cls.env["MONEYHUB_BANK_DB"] = str(cls.bank)
        cls.env["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cls.env["PYTHONPATH"] = str(ROOT) + (os.pathsep + cls.env["PYTHONPATH"] if cls.env.get("PYTHONPATH") else "")
        cls.grant = scopes.Grant.of(*(scopes.Scope(name, "read", redaction="full") for name in
                                      ("accounts", "balances", "transactions", "bills")))

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def run_short(self, *args, env=None):
        return subprocess.run([sys.executable, "-m", "moneyhub_oss", "short", *args], cwd=ROOT,
                              env=env or self.env, capture_output=True, text=True, timeout=60)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "moneyhub_oss", *args], cwd=ROOT, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def payload(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def agent(self, name, args):
        return tools.invoke(self.hub, self.grant, name, args)[1][0]

    def test_bal_table_and_agent_json(self):
        result = self.run_short("bal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ACCOUNT", result.stdout)
        self.assertIn("Basic Checking", result.stdout)
        self.assertIn("Net worth", result.stdout)
        self.assertEqual(self.payload(self.run_short("bal", "--json")), self.agent("get_balances", {}))

    def test_spent_table_and_agent_json(self):
        table = self.run_short("spent", "2030-05")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("CATEGORY", table.stdout)
        self.assertIn("Spent $", table.stdout)
        self.assertEqual(self.payload(self.run_short("spent", "2030-05", "--json")),
                         self.agent("spending_summary", {"period": "2030-05"}))
        week = self.payload(self.run_short("spent", "week", "--json"))
        self.assertEqual(week["period"], "this_week")
        self.assertEqual(week["from"], "2030-06-10")
        self.assertEqual(week["to"], "2030-06-15")
        self.assertEqual(week, query_mod.Query(self.hub, self.grant).spending_summary("this_week"))

    def test_cats_table_and_agent_json(self):
        table = self.run_short("cats", "2030-05")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("PATH", table.stdout)
        self.assertEqual(self.payload(self.run_short("cats", "2030-05", "--json")),
                         self.agent("spending_summary", {"period": "2030-05"}))

    def test_due_table_and_json(self):
        table = self.run_short("due", "7")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("DUE", table.stdout)
        self.assertIn("Cellwave Wireless", table.stdout)
        body = self.payload(self.run_short("due", "7", "--json"))
        self.assertGreaterEqual(body["count"], 1)
        self.assertEqual(body["from"], AS_OF.isoformat())
        expected = {bill["id"]: bill for bill in self.agent("list_bills", {})["bills"]}
        window = [(AS_OF + timedelta(days=n)).isoformat() for n in range(8)]
        for item in body["bills"]:
            self.assertIn(item["due_on"], window)
            for key, value in expected[item["id"]].items():
                self.assertEqual(item[key], value)

    def test_list_bills_matches_the_apps_bills(self):
        app = self.hub.recurring()
        body = self.agent("list_bills", {})
        bank = sorted(r["series_key"] for r in app["series"]
                      if r["kind"] in ("bill", "debt_payment") and r["active"] and r["counted"])
        self.assertEqual(sorted(b["id"] for b in body["bills"] if b["origin"] == "bank"), bank)
        self.assertTrue(any(b["origin"] == "list" for b in body["bills"]))
        self.assertEqual(body["monthly_cents"], app["summary"]["bills_total"]["monthly_cents"], "the agent sees the app's one bills total")
        for b in body["bills"]:
            self.assertTrue(b["cadence"] and b["next_date"], b)

    def test_subs_table_and_agent_json(self):
        table = self.run_short("subs")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("SUBSCRIPTION", table.stdout)
        self.assertIn("Streamflix", table.stdout)
        self.assertEqual(self.payload(self.run_short("subs", "--json")), self.agent("list_subscriptions", {}))

    def test_txn_table_and_agent_json(self):
        table = self.run_short("txn", "coffee", "--limit", "3")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("MERCHANT", table.stdout)
        self.assertIn("Bean There", table.stdout)
        self.assertEqual(self.payload(self.run_short("txn", "coffee", "--limit", "3", "--json")),
                         self.agent("search_transactions", {"query": "coffee", "limit": 3}))
        self.assertEqual(self.payload(self.run_short("txn", "--limit=3", "coffee", "--json")),
                         self.agent("search_transactions", {"query": "coffee", "limit": 3}))

    def test_owner_state_commands_exit_zero(self):
        for args in (("txn", "coffee", "--limit", "5"), ("spent", "2030-05"), ("subs",), ("cats", "2030-05")):
            result = self.run_short(*args)
            self.assertEqual(result.returncode, 0, (args, result.stderr))

    def test_owner_overlays_reach_the_cli(self):
        body = self.payload(self.run_short("txn", "coffee", "--json"))
        hit = next(item for item in body["items"] if item["id"] == self.owner["coffee"])
        self.assertEqual(hit["untrusted"]["merchant"], self.owner["label"])
        self.assertEqual(hit["category"], "dining.coffee")

    def test_bidi_and_ansi_controls_are_stripped(self):
        for code in (0x200B, 0x200F, 0x202A, 0x202E, 0x2066, 0x2069):
            self.assertNotIn(chr(code), _clean(f"a{chr(code)}b"))
        table = self.run_short("txn", "coffee")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertNotIn("\x1b", table.stdout)
        self.assertNotIn("\u202e", table.stdout)
        self.assertIn("[31m", table.stdout)
        result = self.run_short("txn", "coffee", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())
        self.assertIn("\\u202e", result.stdout)
        self.assertIn("\\u001b", result.stdout)
        body = json.loads(result.stdout)
        hit = next(item for item in body["items"] if item["id"] == self.owner["coffee"])
        self.assertEqual(hit["untrusted"]["merchant"], self.owner["label"])

    def test_control_category_labels_never_reach_the_table(self):
        table = self.run_short("txn", "coffee")
        self.assertEqual(table.returncode, 0, table.stderr)
        for ch in ("\u061c", "\ufeff", "\u202e", "\u2066", "\x1b", "\x85"):
            self.assertNotIn(ch, table.stdout, hex(ord(ch)))
        self.assertNotIn("\x1b[31m", table.stdout)
        self.assertIn("Bean There Coffee[31m", table.stdout)
        result = self.run_short("txn", "coffee", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())
        for code in (0x061C, 0xFEFF, 0x202E, 0x2066, 0x001B, 0x0085):
            self.assertIn(f"\\u{code:04x}", result.stdout)
        body = json.loads(result.stdout)
        hit = next(item for item in body["items"] if item["id"] == self.owner["coffee"])
        self.assertEqual(hit["untrusted"]["merchant"], self.owner["label"])

    def test_line_and_paragraph_separators_are_stripped(self):
        for code, category in ((0x2028, "Zl"), (0x2029, "Zp")):
            char = chr(code)
            self.assertEqual(unicodedata.category(char), category)
            self.assertEqual(_clean(f"a{char}b"), "ab")
            self.assertEqual(_clean(f"a{char}{char}b"), "ab")
        self.assertEqual(_clean("a\tb"), "a b")

    def test_trial_table_and_json(self):
        table = self.run_short("trial")
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("Notewise", table.stdout)
        self.assertIn("upcoming", table.stdout)
        body = self.payload(self.run_short("trial", "--json"))
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["trials"][0]["label"], "Notewise")
        self.assertEqual(body["trials"][0]["days_left"], 3)

    def test_exit_codes(self):
        empty = self.root / "empty"
        empty.mkdir(exist_ok=True)
        env = dict(self.env)
        env["MONEYHUB_DATA_DIR"] = str(empty)
        env["MONEYHUB_BANK_DB"] = str(empty / "bank.sqlite")
        missing = self.run_short("bal", env=env)
        self.assertEqual(missing.returncode, 3)
        self.assertIn("no store", missing.stderr)
        self.assertEqual(len(missing.stderr.strip().splitlines()), 1)
        for args in (("txn",), ("spent", "nope"), ("bal", "extra"), ("txn", "coffee", "--limit", "0"),
                     ("due", "many"), ("subs", "extra")):
            self.assertEqual(self.run_short(*args).returncode, 2, args)
        self.assertEqual(self.run_short("wat").returncode, 2)

    def test_store_file_is_never_written(self):
        store = Path(self.env["MONEYHUB_DATA_DIR"]) / "hub.sqlite"
        before = store.stat().st_mtime_ns
        for args in (("bal",), ("spent", "2030-05"), ("due", "7"), ("subs",), ("txn", "coffee"),
                     ("cats", "2030-05"), ("trial",)):
            result = self.run_short(*args)
            self.assertEqual(result.returncode, 0, (args, result.stderr))
            self.assertEqual(store.stat().st_mtime_ns, before, args)

    def _bare_store(self, name: str, target: int | None = None) -> tuple[Path, Path]:
        root = self.root / name
        root.mkdir()
        path = root / "hub.sqlite"
        conn = migrations.open_store(path)
        try:
            migrations.apply(conn, target=target)
        finally:
            conn.close()
        return root, path

    def test_empty_taxonomy_hints_migrate(self):
        root, path = self._bare_store("empty-taxonomy")
        conn = migrations.open_store(path)
        try:
            conn.execute("DELETE FROM taxonomy")
        finally:
            conn.close()
        env = dict(self.env)
        env["MONEYHUB_DATA_DIR"] = str(root)
        before = path.stat().st_mtime_ns
        result = self.run_short("bal", env=env)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1, result.stderr)
        self.assertIn("plainbook migrate", result.stderr)
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_old_store_hints_migrate(self):
        root, path = self._bare_store("old-store", target=1)
        env = dict(self.env)
        env["MONEYHUB_DATA_DIR"] = str(root)
        before = path.stat().st_mtime_ns
        result = self.run_short("bal", env=env)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1, result.stderr)
        self.assertIn("plainbook migrate", result.stderr)
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_no_ansi_when_piped(self):
        for args in (("bal",), ("spent",), ("due",), ("subs",), ("txn", "coffee"), ("cats",), ("trial",)):
            result = self.run_short(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("\x1b[", result.stdout)
            self.assertNotIn("\x1b[", result.stderr)

    def test_import_does_not_import_server(self):
        code = "import sys, moneyhub_oss.shorthand; print('moneyhub_oss.server' in sys.modules)"
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False")

    def test_cold_bal_under_generous_bound(self):
        code = "from moneyhub_oss.shorthand import bal; raise SystemExit(bal([]))"
        start = time.perf_counter()
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env, capture_output=True,
                                text=True, timeout=60)
        elapsed = time.perf_counter() - start
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 1.5, f"cold bal took {elapsed * 1000:.0f} ms")

    def test_cli_short_and_aliases(self):
        self.assertEqual(self.run_cli("short", "bal", "--json").returncode, 0)
        aliases = self.run_cli("aliases")
        self.assertEqual(aliases.returncode, 0, aliases.stderr)
        for name in COMMANDS:
            self.assertIn(f"alias {name}='plainbook short {name}'", aliases.stdout)

    def test_pyproject_entry_points(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        scripts = data["project"]["scripts"]
        self.assertEqual(scripts["moneyhub"], "moneyhub_oss.cli:main")
        for name in COMMANDS:
            self.assertEqual(scripts[name], f"moneyhub_oss.shorthand:{name}")

    def test_entry_points_resolve_and_run(self):
        scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
        for name, target in scripts.items():
            module, attr = target.split(":")
            self.assertTrue(callable(getattr(importlib.import_module(module), attr)), name)
        result = self.run_cli("short", "bal", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.agent("get_balances", {}))
        code = "from moneyhub_oss.shorthand import bal; raise SystemExit(bal(['--json']))"
        direct = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertEqual(json.loads(direct.stdout), self.agent("get_balances", {}))


if __name__ == "__main__":
    unittest.main()
