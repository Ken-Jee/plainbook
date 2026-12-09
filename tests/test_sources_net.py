
import http.server
import os
import ssl
import subprocess
import sys
import threading
import unittest
from pathlib import Path
import urllib.request
from unittest import mock

from moneyhub_oss.sources import net
from tests import fakeplaid
REPO = Path(__file__).resolve().parent.parent

FROZEN_HOSTS = {"sandbox": "sandbox.plaid.com", "production": "production.plaid.com"}
FROZEN_PATHS = {"/link/token/create", "/item/public_token/exchange", "/transactions/sync",
                "/accounts/get", "/item/get"}
FROZEN_SANDBOX = {"/sandbox/public_token/create"}

DENIED = ["/transactions/recurring/get", "/auth/get", "/transfer/create", "/transfer/authorization/create", "/processor/token/create",
          "/processor/stripe/bank_account_token/create", "/payment_initiation/payment/create",
          "/accounts/balance/get", "/identity/get", "/identity/match", "/item/remove",
          "/investments/holdings/get", "/liabilities/get", "/signal/evaluate", "/sandbox/transfer/simulate",
          "/sandbox/item/reset_login", "/institutions/get", "/user/create", "/item/access_token/invalidate"]
AUTH = {"client_id": fakeplaid.CLIENT_ID, "secret": fakeplaid.SECRET}


def _no_send(*a, **k):
    raise AssertionError("_send must not run for a refused request")


class Frozen(unittest.TestCase):
    def test_allowlist_is_exactly_the_five_plus_sandbox_helper(self):
        self.assertEqual(sorted(net.PLAID_PATHS), ["/accounts/get", "/item/get", "/item/public_token/exchange",
                                                   "/link/token/create", "/transactions/sync"])
        for path in ("/transactions/recurring/get", "/accounts/balance/get"):
            self.assertNotIn(path, net.PLAID_PATHS | net.SANDBOX_PATHS)
        self.assertTrue(all(p.startswith("/sandbox/") for p in net.SANDBOX_PATHS))

    def test_sets_are_the_approved_ones(self):
        self.assertEqual(net.PLAID_HOSTS, FROZEN_HOSTS)
        self.assertEqual(set(net.PLAID_PATHS), FROZEN_PATHS)
        self.assertEqual(set(net.SANDBOX_PATHS), FROZEN_SANDBOX)
        self.assertEqual(net.ONLY_PRODUCTS, ["transactions"])


@mock.patch.object(net, "_send", _no_send)
class Refusals(unittest.TestCase):
    def setUp(self):
        os.environ.pop(net.TEST_URL_ENV, None)

    def test_denied_paths_both_envs(self):
        for env in ("sandbox", "production"):
            for path in DENIED:
                with self.subTest(env=env, path=path), self.assertRaises(net.Refused):
                    net.plaid_post(env, path, {}, **AUTH)

    def test_sandbox_helper_only_in_sandbox(self):
        body = {"institution_id": "ins_109508", "initial_products": ["transactions"]}
        with self.assertRaises(net.Refused):
            net.plaid_post("production", "/sandbox/public_token/create", body, **AUTH)
        self.assertEqual(net.check_plaid_request("sandbox", "/sandbox/public_token/create", body),
                         "https://sandbox.plaid.com/sandbox/public_token/create")

    def test_malformed_paths(self):
        for path in ["/accounts/get/", "/accounts/get?x=1", "/accounts/../auth/get", "accounts/get",
                     "/ACCOUNTS/GET", "//accounts/get", "/accounts/get#", "https://evil/accounts/get", None,
                     "/accounts/get/../../transfer/create", "/transactions/sync/../transfer/create",
                     "/item/public_token/exchange/../../../transfer/create", "/accounts/get/./",
                     "/accounts/get/.", "/accounts/get.", "/item/get_x", "/item/getx", "/item/get/x",
                     "/transactions/sync/x", "/transactions/syncx", "/accounts/get_balance",
                     "/link/token/create/../../../processor/token/create", "/item/get%2f..%2ftransfer",
                     "/sandbox/public_token/create/x", "/sandbox/public_token/create_x"]:
            for env in ("sandbox", "production"):
                with self.subTest(env=env, path=path), self.assertRaises(net.Refused):
                    net.plaid_post(env, path, {}, **AUTH)

    def test_unknown_env(self):
        for env in ("development", "Sandbox", "", "evil.com"):
            with self.subTest(env=env), self.assertRaises(net.Refused):
                net.plaid_post(env, "/accounts/get", {}, **AUTH)

    def test_products_transactions_only(self):
        base = {"user": {"client_user_id": "k"}, "client_name": "x", "country_codes": ["US"], "language": "en"}
        for products in (["transactions", "auth"], ["auth"], ["transfer"], [], None, "transactions",
                         ["transactions", "identity"]):
            with self.subTest(products=products), self.assertRaises(net.Refused):
                net.plaid_post("sandbox", "/link/token/create", dict(base, products=products), **AUTH)
        for extra in net.EXTRA_PRODUCT_FIELDS:
            with self.subTest(extra=extra), self.assertRaises(net.Refused):
                net.plaid_post("sandbox", "/link/token/create",
                               dict(base, products=["transactions"], **{extra: ["auth"]}), **AUTH)
        with self.assertRaises(net.Refused):
            net.plaid_post("sandbox", "/sandbox/public_token/create",
                           {"institution_id": "i", "initial_products": ["transactions", "auth"]}, **AUTH)

    def test_update_mode_link_token_carries_no_product_and_nothing_else(self):
        base = {"user": {"client_user_id": "k"}, "client_name": "x", "country_codes": ["US"], "language": "en",
                "access_token": "access-sandbox-x"}
        url = net.check_plaid_request("sandbox", "/link/token/create", dict(base, update={"account_selection_enabled": True}))
        self.assertTrue(url.endswith("/link/token/create"))
        net.check_plaid_request("sandbox", "/link/token/create", dict(base))
        net.check_plaid_request("sandbox", "/link/token/create", dict(base, redirect_uri="https://example.test:8151/connect"))
        for bad_uri in ("http://example.test/connect", "https://example.test", "javascript:alert(1)", 5):
            with self.subTest(uri=bad_uri), self.assertRaises(net.Refused):
                net.check_plaid_request("sandbox", "/link/token/create", dict(base, redirect_uri=bad_uri))
        for bad in (dict(base, products=["transactions"]), dict(base, products=["auth"]),
                    dict(base, additional_consented_products=["auth"]), dict(base, transactions={"days_requested": 730}),
                    dict(base, update={"account_selection_enabled": "yes"}), dict(base, update={"user": True}),
                    dict(base, update={"account_selection_enabled": True, "user": True}), dict(base, update=True),
                    dict(base, account_filters={"depository": {}}), dict(base, access_token=""),
                    dict(base, webhook="https://example.com")):
            with self.subTest(bad=sorted(bad)), self.assertRaises(net.Refused):
                net.check_plaid_request("sandbox", "/link/token/create", bad)

    def test_host_is_pinned(self):
        self.assertEqual(net.plaid_base("sandbox"), "https://sandbox.plaid.com")
        self.assertEqual(net.plaid_base("production"), "https://production.plaid.com")
        bad = ["https://127.0.0.1:9", "http://evil.com:80", "http://127.0.0.2:80", "http://localhost:80",
               "http://u:p@127.0.0.1:80", "http://127.0.0.1:80/x", "http://127.0.0.1", "ftp://127.0.0.1:21"]
        for url in bad:
            with self.subTest(url=url), mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "1", net.TEST_URL_ENV: url}), \
                    self.assertRaises(net.Refused):
                net.plaid_post("sandbox", "/accounts/get", {}, **AUTH)
        with mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "1", net.TEST_URL_ENV: "http://127.0.0.1:8080"}), \
                self.assertRaises(net.Refused):
            net.plaid_post("production", "/accounts/get", {}, **AUTH)


class Transport(unittest.TestCase):

    def test_tls_verification_is_on(self):
        https = [h for h in net._OPENER.handlers if isinstance(h, urllib.request.HTTPSHandler)]
        self.assertEqual(len(https), 1)
        ctx = https[0]._context
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_no_proxy_handler(self):
        proxies = [h for h in net._OPENER.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(proxies, [])

    def test_env_proxies_are_ignored(self):
        fake = fakeplaid.FakePlaid().start()
        proxy_hits = []

        class Proxy(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                proxy_hits.append(self.path)
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_POST = do_CONNECT = do_GET

        proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            purl = f"http://127.0.0.1:{proxy.server_address[1]}"
            env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "all_proxy")}
            env.update(HTTP_PROXY=purl, HTTPS_PROXY=purl, http_proxy=purl, https_proxy=purl,
                       ALL_PROXY=purl, PYTHONPATH=str(REPO))
            code = ("import sys; from moneyhub_oss.sources import net; "
                    "print(net._send('GET', sys.argv[1] + '/ping', None, {})[0])")
            p = subprocess.run([sys.executable, "-c", code, fake.url], env=env, capture_output=True,
                               text=True, timeout=60, cwd=str(REPO))
            self.assertEqual(p.stdout.strip(), "404", p.stderr)
            self.assertEqual(proxy_hits, [])
            self.assertIn("GET /ping", fake.requests)
        finally:
            proxy.shutdown()
            proxy.server_close()
            fake.stop()


class AgainstFake(unittest.TestCase):
    def setUp(self):
        self.fake = fakeplaid.FakePlaid().start()
        self.env = mock.patch.dict(os.environ, {net.LOOPBACK_TEST_FLAG: "1", net.TEST_URL_ENV: self.fake.url})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.fake.stop()

    def test_allowed_call_and_plaid_error(self):
        r = net.plaid_post("sandbox", "/sandbox/public_token/create",
                           {"institution_id": "ins_109508", "initial_products": ["transactions"]}, **AUTH)
        self.assertTrue(r["public_token"].startswith("public-sandbox-"))
        with self.assertRaises(net.PlaidError) as cm:
            net.plaid_post("sandbox", "/accounts/get", {"access_token": "nope"},
                           client_id=fakeplaid.CLIENT_ID, secret="x" * 30)
        self.assertEqual(cm.exception.code, "INVALID_API_KEYS")
        self.assertNotIn(fakeplaid.CLIENT_ID, str(cm.exception))

    def test_redirects_refused(self):
        with self.assertRaises(net.Refused):
            net._send("GET", self.fake.url + "/redirect", None, {})

