from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, fixture, hubdb, notifier, plugins, secretstore, sources, syncer
from moneyhub_oss.agents import scopes
from moneyhub_oss.config import Config


class SecretStore(unittest.TestCase):
    def test_env_value_wins_and_empty_is_none(self):
        s = secretstore.EnvSecretStore({"A": "one", "B": "", "C_FILE": "/nonexistent"})
        self.assertEqual(s.get("A"), "one")
        self.assertIsNone(s.get("B"))
        self.assertIsNone(s.get("MISSING"))

    def test_file_form_reads_a_private_file_and_trims_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "pin"
            p.write_text("  4321\n")
            os.chmod(p, 0o600)
            self.assertEqual(secretstore.EnvSecretStore({"PIN_FILE": str(p)}).get("PIN"), "4321")
            self.assertEqual(secretstore.EnvSecretStore({"PIN": "direct", "PIN_FILE": str(p)}).get("PIN"), "direct")
            p.write_text("\n")
            self.assertIsNone(secretstore.EnvSecretStore({"PIN_FILE": str(p)}).get("PIN"))

    def test_a_group_or_world_readable_file_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "pin"
            p.write_text("1234")
            for mode in (0o640, 0o604, 0o660, 0o644):
                os.chmod(p, mode)
                with self.subTest(mode=oct(mode)), self.assertRaises(secretstore.SecretError) as cm:
                    secretstore.EnvSecretStore({"PIN_FILE": str(p)}).get("PIN")
                self.assertNotIn("1234", str(cm.exception))
            with self.assertRaises(secretstore.SecretError):
                secretstore.EnvSecretStore({"PIN_FILE": str(Path(d) / "gone")}).get("PIN")

    def test_default_store_reads_the_process_environment(self):
        with mock.patch.dict(os.environ, {"MONEYHUB_TEST_SECRET": "s3"}):
            self.assertEqual(secretstore.default_store().get("MONEYHUB_TEST_SECRET"), "s3")

    def test_config_takes_the_pin_through_the_store(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "pin"
            p.write_text("2468\n")
            os.chmod(p, 0o600)
            with mock.patch.dict(os.environ, {"MONEYHUB_PIN_FILE": str(p), "MONEYHUB_DATA_DIR": d}, clear=False):
                os.environ.pop("MONEYHUB_PIN", None)
                cfg = Config()
            self.assertEqual(cfg.pin, "2468")
            self.assertEqual(cfg.data_dir, Path(d))
            self.assertEqual(cfg.bank_db, Path(d) / "bank.sqlite")


class Notifiers(unittest.TestCase):
    def test_null_notifier_sends_nothing(self):
        self.assertFalse(notifier.NullNotifier().send("t", "b"))
        self.assertEqual(notifier.from_config(Config(notifier="none")).name, "none")
        self.assertEqual(notifier.from_config(Config()).name, "none")

    def test_webhook_posts_json_to_one_https_url(self):
        seen = []

        def post(url, data, headers, timeout):
            seen.append((url, json.loads(data), headers, timeout))
            return 204
        n = notifier.WebhookNotifier("https://hooks.example.test/x", post=post, timeout=3)
        self.assertTrue(n.send("Title", "Body", "#/home"))
        url, payload, headers, timeout = seen[0]
        self.assertEqual((url, payload, timeout), ("https://hooks.example.test/x", {"title": "Title", "body": "Body", "url": "#/home"}, 3))
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_webhook_refuses_non_https_and_reports_failures_without_raising(self):
        for bad in ("http://hooks.example.test/x", "ftp://x/y", "", "https://"):
            with self.subTest(url=bad), self.assertRaises(notifier.NotifierError):
                notifier.WebhookNotifier(bad)
        n = notifier.WebhookNotifier("https://hooks.example.test/x", post=lambda *a: 500)
        self.assertFalse(n.send("t", "b"))
        self.assertTrue(n.retry)
        n = notifier.WebhookNotifier("https://hooks.example.test/x", post=lambda *a: 404)
        self.assertFalse(n.send("t", "b"))
        self.assertFalse(n.retry)

        def down(*a):
            raise OSError("unreachable")
        n = notifier.WebhookNotifier("https://hooks.example.test/x", post=down)
        self.assertFalse(n.send("t", "b"))
        self.assertTrue(n.retry)

    def test_webhook_does_not_follow_redirects(self):
        import http.server
        import threading
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status = notifier._http_post(f"http://127.0.0.1:{srv.server_address[1]}/hook", b"{}", {}, 5)
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual((status, hits), (302, ["/hook"]))

    def test_from_config_picks_by_name_and_takes_secrets_from_the_store(self):
        store = secretstore.EnvSecretStore({"MONEYHUB_NOTIFY_WEBHOOK_URL": "https://hooks.example.test/x"})
        n = notifier.from_config(Config(notifier="webhook"), secrets=store, post=lambda *a: 200)
        self.assertEqual((n.name, n.url), ("webhook", "https://hooks.example.test/x"))
        with self.assertRaises(notifier.NotifierError):
            notifier.from_config(Config(notifier="webhook"), secrets=secretstore.EnvSecretStore({}))
        with self.assertRaises(notifier.NotifierError):
            notifier.from_config(Config(notifier="webpush"))
        with tempfile.TemporaryDirectory() as d:
            conn = hubdb.open_hub(Path(d) / "hub.sqlite")
            wp = notifier.from_config(Config(notifier="webpush"), conn=conn, key="k", secrets=secretstore.EnvSecretStore({}))
            self.assertEqual(wp.name, "webpush")
            conn.close()
        with self.assertRaises(notifier.NotifierError):
            notifier.from_config(Config(notifier="smoke-signals"))

    def test_deliver_through_a_webhook_marks_events_sent_without_any_subscription(self):
        from datetime import datetime, timedelta, timezone
        from moneyhub_oss import notify
        from moneyhub_oss.api import Hub
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            fixture.build(root / "bank.sqlite")
            cfg = Config(data_dir=root / "hub", bank_db=root / "bank.sqlite", pin=None, no_auth=True, notifier="webhook")
            hub = Hub(cfg)
            try:
                now = datetime(2030, 6, 20, 12, 0, tzinfo=timezone.utc)
                hub.hub.execute("INSERT INTO push_events(key, kind, title, body, body_private, url, created_at, not_before, expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                ("test:x", "test", "Hello", "World", "World", "#/home", now.isoformat(), now.isoformat(), (now + timedelta(hours=1)).isoformat()))
                sent = []
                nt = notifier.WebhookNotifier("https://hooks.example.test/x", post=lambda url, data, h, t: sent.append(json.loads(data)) or 200)
                res = notify.deliver(hub, now, notifier=nt)
                self.assertEqual((res["sent"], res["status"]), (1, "ok"))
                self.assertEqual(sent, [{"title": "Hello", "body": "World", "url": "#/home"}])
                res = notify.run(hub, now=now, phase="deliver", notifier=notifier.NullNotifier())
                self.assertEqual(res["sent"], 0)
            finally:
                hub.close()

    def test_no_notifier_means_a_clear_status_and_events_wait(self):
        from datetime import datetime, timedelta, timezone
        from moneyhub_oss import notify
        from moneyhub_oss.api import Hub
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            fixture.build(root / "bank.sqlite")
            hub = Hub(Config(data_dir=root / "hub", bank_db=root / "bank.sqlite", pin=None, no_auth=True))
            try:
                now = datetime(2030, 6, 20, 12, 0, tzinfo=timezone.utc)
                hub.hub.execute("INSERT INTO push_events(key, kind, title, body, body_private, url, created_at, not_before, expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                ("test:y", "test", "t", "b", "b", "#/home", now.isoformat(), now.isoformat(), (now + timedelta(hours=1)).isoformat()))
                res = notify.deliver(hub, now)
                self.assertEqual((res["sent"], res["held"]), (0, 1))
                self.assertIn("MONEYHUB_NOTIFIER", res["status"])
                self.assertEqual(hub.hub.execute("SELECT state FROM push_events").fetchone()[0], "queued")
            finally:
                hub.close()


class BankSources(unittest.TestCase):
    def test_registry_names_and_unconfigured_sources(self):
        self.assertEqual(sources.get("demo").name, "demo")
        for name in ("plaid", "simplefin", "file"):
            with self.subTest(name=name), self.assertRaises(sources.SourceNotConfigured):
                sources.get(name).sync(Config())
        for bad in (None, "", "nope"):
            with self.subTest(name=bad), self.assertRaises(sources.SourceNotConfigured):
                sources.get(bad)
        self.assertIn("no bank source configured", str(self.nosource()))

    @staticmethod
    def nosource():
        try:
            sources.get(None)
        except sources.SourceNotConfigured as e:
            return e

    def test_demo_rebuilds_the_synthetic_store_and_only_that(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(data_dir=Path(d), pin=None, no_auth=True)
            counts = sources.get("demo").sync(cfg)
            self.assertGreater(counts["added"], 100)
            self.assertTrue(cfg.bank_db.is_file())
            sources.get("demo").sync(cfg)
            cfg.bank_db.write_bytes(b"not a fixture")
            with self.assertRaises(SystemExit):
                sources.get("demo").sync(cfg)
            self.assertEqual(cfg.bank_db.read_bytes(), b"not a fixture")

    def test_sync_command_runs_the_configured_source_and_says_so_when_there_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"MONEYHUB_DATA_DIR": d, "MONEYHUB_BANK_DB": str(Path(d) / "bank.sqlite")}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                os.environ.pop("MONEYHUB_BANK_SOURCE", None)
                self.assertEqual(cli.main(["sync"]), 1)
            self.assertIn("no bank source configured", out.getvalue())
            self.assertFalse((Path(d) / "bank.sqlite").exists())
            out = io.StringIO()
            with mock.patch.dict(os.environ, {**env, "MONEYHUB_BANK_SOURCE": "demo"}), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["sync"]), 0)
            self.assertTrue((Path(d) / "bank.sqlite").is_file())
            res = json.loads(out.getvalue().split(" ", 1)[1])
            self.assertEqual(res["state"], "done")
            out = io.StringIO()
            with mock.patch.dict(os.environ, {**env, "MONEYHUB_BANK_SOURCE": "plaid"}), contextlib.redirect_stdout(out):
                os.remove(Path(d) / "hub.sqlite")
                self.assertEqual(cli.main(["sync"]), 1)
            self.assertEqual(json.loads(out.getvalue().split(" ", 1)[1])["state"], "failed")

    def test_demo_command_builds_and_serves_a_synthetic_store(self):
        served = []
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": d}), mock.patch("moneyhub_oss.server.serve", lambda cfg: served.append(cfg)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                os.environ.pop("MONEYHUB_PIN", None)
                self.assertEqual(cli.main(["demo"]), 0)
            cfg = served[0]
            self.assertEqual((cfg.data_dir, cfg.bank_db), (Path(d) / "demo", Path(d) / "demo" / "bank.sqlite"))
            self.assertTrue(cfg.bank_db.is_file() and cfg.hub_db.is_file())
            self.assertEqual((cfg.bind, cfg.port, cfg.pin), ("127.0.0.1", 8151, "demo"))
            self.assertIn("demo", out.getvalue())
            self.assertEqual(stat.S_IMODE(cfg.hub_db.stat().st_mode), 0o600)

    def test_default_command_is_serve(self):
        served = []
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": d, "MONEYHUB_NO_AUTH": "1"}), \
                    mock.patch("moneyhub_oss.server.serve", lambda cfg: served.append(cfg)):
                self.assertEqual(cli.main([]), 0)
        self.assertEqual(served[0].port, 8151)
        self.assertEqual(served[0].bind, "127.0.0.1")


class ServerSeam(unittest.TestCase):
    def test_importing_the_server_never_loads_the_bank_cipher(self):
        code = ("import sys; import moneyhub_oss.server; "
                "bad = sorted(m for m in sys.modules if m in "
                "('moneyhub_oss.sources.crypto', 'moneyhub_oss.sources.plaid_source', "
                "'moneyhub_oss.sources.linkjob', 'moneyhub_oss.sources.simplefin', 'cryptography.fernet')); "
                "print(bad, file=sys.stderr); sys.exit(1 if bad else 0)")
        root = Path(__file__).resolve().parent.parent
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=root)
        self.assertEqual(out.returncode, 0, out.stderr)


class Plugins(unittest.TestCase):
    def make(self, d: Path, name: str, body: str) -> None:
        (d / f"{name}.py").write_text(textwrap.dedent(body))

    def test_register_adds_commands_and_read_only_routes_and_errors_are_reported(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.make(root, "mhp_good", '''
                def register(registry):
                    registry.add_command("hello", lambda argv, cfg: print("hi", *argv) or 0, "say hi")
                    registry.add_route("stats", lambda view, query: {"n": len(view.data()["txns"]), "q": query.get("x")})
            ''')
            self.make(root, "mhp_boom", '''
                def register(registry):
                    registry.add_command("half", lambda a, c: 0)
                    raise RuntimeError("cannot start")
            ''')
            self.make(root, "mhp_noreg", "X = 1\n")
            self.make(root, "mhp_clash", '''
                def register(registry):
                    registry.add_command("serve", lambda a, c: 0)
            ''')
            self.make(root, "mhp_exit", "raise SystemExit(3)\n")
            sys.path.insert(0, d)
            try:
                reg = plugins.load("mhp_good, mhp_boom,mhp_noreg,mhp_clash,mhp_exit,not-a-module,mhp_missing", reserved=("serve", "sync"))
            finally:
                sys.path.remove(d)
                for m in [m for m in sys.modules if m.startswith("mhp_")]:
                    del sys.modules[m]
            self.assertEqual(reg.loaded, ["mhp_good"])
            self.assertEqual(sorted(reg.commands), ["hello"])
            self.assertEqual(sorted(reg.routes), ["stats"])
            self.assertEqual(len(reg.errors), 6)
            self.assertTrue(any("mhp_boom" in e and "RuntimeError" in e for e in reg.errors))
            self.assertTrue(any("mhp_clash" in e for e in reg.errors))
            self.assertTrue(any("mhp_missing" in e for e in reg.errors))
            self.assertEqual(reg.describe()["errors"], reg.errors)

    def test_duplicate_names_between_plugins_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for n in ("mhp_a", "mhp_b"):
                self.make(root, n, 'def register(r):\n    r.add_command("same", lambda a, c: 0)\n')
            sys.path.insert(0, d)
            try:
                reg = plugins.load("mhp_a,mhp_b")
            finally:
                sys.path.remove(d)
                for m in [m for m in sys.modules if m.startswith("mhp_")]:
                    del sys.modules[m]
            self.assertEqual((reg.loaded, list(reg.commands)), (["mhp_a"], ["same"]))
            self.assertEqual(len(reg.errors), 1)

    def test_a_broken_plugin_never_stops_the_hub_and_routes_are_served_read_only(self):
        from moneyhub_oss.api import Hub
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.make(root, "mhp_route", '''
                def register(registry):
                    registry.add_route("stats", lambda view, query: {"n": len(view.data()["txns"])})
                    registry.add_route("bad", lambda view, query: 1 / 0)
            ''')
            fixture.build(root / "bank.sqlite")
            sys.path.insert(0, d)
            try:
                hub = Hub(Config(data_dir=root / "hub", bank_db=root / "bank.sqlite", pin=None, no_auth=True, plugins="mhp_route,mhp_nothere"))
            finally:
                sys.path.remove(d)
                for m in [m for m in sys.modules if m.startswith("mhp_")]:
                    del sys.modules[m]
            try:
                st, listing = hub.handle("GET", "/api/plugins", {}, None)
                self.assertEqual((st, listing["loaded"], listing["routes"]), (200, ["mhp_route"], ["bad", "stats"]))
                self.assertEqual(len(listing["errors"]), 1)
                st, out = hub.handle("GET", "/api/plugins/stats", {}, None)
                self.assertEqual(st, 200)
                self.assertGreater(out["n"], 100)
                self.assertEqual(hub.handle("GET", "/api/plugins/bad", {}, None)[0], 502)
                self.assertEqual(hub.handle("GET", "/api/plugins/none", {}, None)[0], 404)
                self.assertEqual(hub.handle("POST", "/api/plugins/stats", {}, {})[0], 404)
                self.assertEqual(hub.handle("GET", "/api/meta", {}, None)[0], 200)
            finally:
                hub.close()

    def test_plugin_commands_run_from_the_cli(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.make(root, "mhp_cmd", '''
                def register(registry):
                    registry.add_command("hello", lambda argv, cfg: print("hello", *argv) or 7, "say hello")
            ''')
            sys.path.insert(0, d)
            out = io.StringIO()
            try:
                with mock.patch.dict(os.environ, {"MONEYHUB_PLUGINS": "mhp_cmd", "MONEYHUB_DATA_DIR": d}), contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main(["hello", "--flag", "x"]), 7)
            finally:
                sys.path.remove(d)
                for m in [m for m in sys.modules if m.startswith("mhp_")]:
                    del sys.modules[m]
            self.assertEqual(out.getvalue().strip(), "hello --flag x")


class AgentScopes(unittest.TestCase):
    def test_vocabulary(self):
        self.assertEqual(scopes.DATA_TYPES, ("accounts", "balances", "transactions", "receipts", "documents", "bills", "budgets", "views"))
        self.assertEqual(scopes.MODES, ("read", "write"))

    def test_everything_is_denied_by_default(self):
        for dt in scopes.DATA_TYPES:
            for mode in scopes.MODES:
                with self.subTest(data_type=dt, mode=mode):
                    self.assertFalse(scopes.allows(scopes.Grant(), dt, mode))
                    self.assertFalse(scopes.allows(None, dt, mode))

    def test_a_grant_allows_only_what_it_names(self):
        g = scopes.Grant.of(("transactions", "read"), ("bills", "read"), ("bills", "write"))
        self.assertTrue(scopes.allows(g, "transactions", "read"))
        self.assertFalse(scopes.allows(g, "transactions", "write"))
        self.assertTrue(scopes.allows(g, "bills", "write"))
        self.assertFalse(scopes.allows(g, "accounts", "read"))
        self.assertFalse(scopes.allows(g, "transactions", "delete"))
        self.assertFalse(scopes.allows(g, "secrets", "read"))
        self.assertEqual(replace(g, allowed=frozenset()).allowed, frozenset())

    def test_the_views_scope_follows_the_grant(self):
        g = scopes.Grant.of(*[(dt, m) for dt in scopes.DATA_TYPES for m in scopes.MODES])
        self.assertTrue(scopes.allows(g, "views", "read"))
        self.assertTrue(scopes.allows(g, "views", "write"))
        self.assertFalse(scopes.allows(scopes.Grant.of(("transactions", "read")), "views", "read"))
        self.assertFalse(scopes.allows(scopes.Grant.of(("views", "read")), "views", "write"))
        self.assertTrue(scopes.allows(g, "receipts", "write"))


class Logos(unittest.TestCase):
    def test_fetching_is_off_unless_the_switch_is_set(self):
        from moneyhub_oss import logos
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MONEYHUB_LOGOS", None)
            self.assertFalse(logos.enabled())
            os.environ["MONEYHUB_LOGOS"] = "0"
            self.assertFalse(logos.enabled())
            os.environ["MONEYHUB_LOGOS"] = "1"
            self.assertTrue(logos.enabled())


if __name__ == "__main__":
    unittest.main()
