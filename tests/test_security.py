from __future__ import annotations

import contextlib
import email.message
import http.client
import io
import json
import os
import tempfile
import threading
import socket
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from moneyhub_oss import fixture, hubdb
from moneyhub_oss.config import Config
from moneyhub_oss.server import Handler, make_server, warn_origins

AS_OF = date(2030, 6, 15)
PW = "correct horse battery"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


class SignedIn(unittest.TestCase):
    receipts = False

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.money = root / "money.sqlite"
        fixture.build(cls.money, AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cls.cfg = Config(bank_db=cls.money, data_dir=root / "hub", pin=None, password=PW, no_auth=False,
                         bind="127.0.0.1", port=0, bank_source="demo", receipts=cls.receipts, receipts_min_free_mb=1)
        cls.srv = make_server(cls.cfg)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def setUp(self):
        self.srv.app.limiter.hits.clear()
        self.srv.app.lockout.reset()
        self.cookie = self.login()

    def login(self) -> str:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/login", body=json.dumps({"password": PW}),
                  headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 200)
        cookie = r.getheader("Set-Cookie").split(";")[0]
        c.close()
        return cookie

    def req(self, method, path, body=None, headers=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {}
        if cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, {k.lower(): v for k, v in r.getheaders()}

    def post_json(self, path, headers=None):
        return self.req("POST", path, body=json.dumps({}), headers={"Content-Type": "application/json", **(headers or {})})


class PasswordLogin(SignedIn):
    def test_the_login_screen_asks_for_the_right_credential(self):
        st, data, _ = self.req("GET", "/api/login", cookie=False)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["auth"], "password")

    def test_wrong_password_is_refused_and_the_right_one_signs_in(self):
        st, _, _ = self.req("POST", "/api/login", body=json.dumps({"password": "not it at all"}),
                            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}, cookie=False)
        self.assertEqual(st, 401)
        st, _, h = self.req("POST", "/api/login", body=json.dumps({"pin": PW}),
                            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}, cookie=False)
        self.assertEqual(st, 200, "an older client that still posts `pin` keeps working")
        self.assertIn("HttpOnly", h["set-cookie"])
        self.assertNotIn("Secure", h["set-cookie"])
        self.assertEqual(self.req("GET", "/api/meta")[0], 200)
        self.assertEqual(self.req("GET", "/api/meta", cookie=False)[0], 401)

    def test_a_bearer_token_still_does_not_open_the_api(self):
        st, _, _ = self.req("GET", "/api/meta", headers={"Authorization": "Bearer nope"}, cookie=False)
        self.assertEqual(st, 401)


class LoginCsrf(SignedIn):
    def post_login(self, headers, password="wrong"):
        return self.req("POST", "/api/login", body=json.dumps({"password": password}),
                        headers=headers, cookie=False)

    def test_a_cross_site_page_cannot_drive_the_login(self):
        for site in ("cross-site", "same-site", "Cross-Site"):
            self.assertEqual(self.post_login({"Content-Type": "application/json", "Sec-Fetch-Site": site})[0], 403, site)
        self.assertEqual(self.post_login({"Content-Type": "application/json", "Sec-Fetch-Site": "none"})[0], 401)
        self.assertEqual(self.post_login({"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}, PW)[0], 200)

    def test_a_non_json_login_body_is_refused(self):
        self.assertEqual(self.post_login({"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.post_login({"Content-Type": "application/x-www-form-urlencoded"})[0], 415)
        self.assertEqual(self.post_login({})[0], 415, "no content type at all")
        self.assertEqual(self.post_login({"Content-Type": "application/json"})[0], 401)

    def test_a_command_line_login_with_no_fetch_metadata_still_works(self):
        self.assertEqual(self.post_login({"Content-Type": "application/json"}, PW)[0], 200)

    def test_six_cross_site_posts_cannot_lock_out_a_same_origin_login(self):
        for _ in range(6):
            self.assertEqual(self.post_login({"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"})[0], 403)
        with self.srv.app.hub.lock:
            self.assertEqual(hubdb.rows(self.srv.app.hub.hub, "SELECT * FROM login_attempts"), [])
        self.assertEqual(self.post_login({"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}, PW)[0], 200)


class RefusalLog(SignedIn):
    def captured(self, fn) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            fn()
        return buf.getvalue()

    def test_a_refused_write_is_logged_with_the_method_the_path_and_the_reason(self):
        line = self.captured(lambda: self.post_json("/api/nothing", {"Sec-Fetch-Site": "cross-site"}))
        self.assertTrue(line.startswith("plainbook: refused POST /api/nothing:"), line)
        self.assertIn("another site", line)

    def test_the_log_carries_the_origin_host_and_nothing_else_from_the_headers(self):
        line = self.captured(lambda: self.post_json("/api/nothing", {"Referer": "https://evil.example/private/page"}))
        self.assertIn("evil.example", line)
        self.assertNotIn("private", line)
        self.assertNotIn("https://", line)
        self.assertNotIn("Referer", line)

    def test_a_refused_request_cannot_put_control_codes_in_the_log(self):
        def ask():
            with socket.create_connection(("127.0.0.1", self.port), timeout=10) as c:
                c.sendall(f"POST /api/no\x1b[2Jthing HTTP/1.1\r\nHost: localhost\r\nCookie: {self.cookie}\r\nSec-Fetch-Site: cross-site\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{{}}".encode())
                c.recv(4096)
        line = self.captured(ask)
        self.assertIn("refused POST /api/no[2Jthing", line)
        self.assertNotIn("\x1b", line)

    def test_a_refused_sign_in_is_logged_too(self):
        line = self.captured(lambda: self.post_json("/api/login", {"Sec-Fetch-Site": "cross-site"}))
        self.assertTrue(line.startswith("plainbook: refused POST /api/login:"), line)
        self.assertIn("another site", line)

    def test_a_sign_in_with_a_body_that_is_not_json_is_logged_as_such(self):
        line = self.captured(lambda: self.req("POST", "/api/login", body="password=secret",
                                              headers={"Content-Type": "text/plain"}, cookie=False))
        self.assertTrue(line.startswith("plainbook: refused POST /api/login:"), line)
        self.assertIn("not json", line)
        self.assertNotIn("secret", line)

    def test_a_refused_write_does_not_stop_the_next_one_from_being_logged(self):
        self.captured(lambda: self.post_json("/api/nothing", {"Sec-Fetch-Site": "cross-site"}))
        line = self.captured(lambda: self.post_json("/api/nothing", {"Sec-Fetch-Site": "cross-site"}))
        self.assertTrue(line.startswith("plainbook: refused POST /api/nothing:"), line)


class Csrf(SignedIn):
    def test_writes_need_proof_of_a_same_origin_client(self):
        cases = [
            ({"Sec-Fetch-Site": "cross-site"}, 403),
            ({"Sec-Fetch-Site": "same-site"}, 403),
            ({}, 403),
            ({"Origin": "https://evil.example"}, 403),
            ({"Origin": "null"}, 403),
            ({"Referer": "https://evil.example/x"}, 403),
            ({"Sec-Fetch-Site": "same-origin"}, 404),
            ({"Sec-Fetch-Site": "none"}, 404),
            ({"Origin": f"http://127.0.0.1:{self.port}"}, 404),
            ({"Referer": f"http://127.0.0.1:{self.port}/#/home"}, 404),
            ({"Sec-Fetch-Site": "same-origin", "Origin": "https://evil.example"}, 404),
        ]
        for headers, want in cases:
            self.assertEqual(self.post_json("/api/nothing", headers)[0], want, headers)

    def test_reads_need_no_origin_proof(self):
        self.assertEqual(self.req("GET", "/api/nothing", headers={})[0], 404)

    def test_logout_is_a_write_too(self):
        self.assertEqual(self.post_json("/api/logout", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.post_json("/api/logout", {})[0], 403)
        st, _, h = self.post_json("/api/logout", {"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=0", h["set-cookie"])

    def test_a_public_origin_can_be_allowlisted_for_a_proxy(self):
        self.cfg.origins = ("https://hub.example",)
        try:
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "https://hub.example"})[0], 404)
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "https://hub.example.evil"})[0], 403)
        finally:
            self.cfg.origins = ()

    def test_an_allowlisted_origin_is_matched_on_the_scheme_as_well(self):
        self.cfg.origins = ("https://hub.example",)
        try:
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "http://hub.example"})[0], 403,
                             "a plain http page is not the https origin")
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "https://hub.example"})[0], 404)
            self.assertEqual(self.post_json("/api/nothing", {"Referer": "https://hub.example/page"})[0], 404)
        finally:
            self.cfg.origins = ()

    def test_an_allowlist_entry_without_a_scheme_never_matches(self):
        self.cfg.origins = ("hub.example",)
        try:
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "https://hub.example"})[0], 403)
        finally:
            self.cfg.origins = ()

    def test_a_protocol_relative_origin_does_not_match_an_empty_entry(self):
        self.cfg.origins = ("hub.example",)
        try:
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "//evil.com"})[0], 403)
        finally:
            self.cfg.origins = ()

    def test_a_cross_site_origin_behind_a_proxy_is_still_refused(self):
        self.cfg.origins = ("https://hub.example",)
        try:
            self.assertEqual(self.post_json("/api/nothing", {"Origin": "https://elsewhere.example"})[0], 403)
        finally:
            self.cfg.origins = ()


class OriginList(unittest.TestCase):
    def test_a_scheme_less_entry_warns_once_at_startup(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            warn_origins(("hub.example", "https://ok.example", "http://other.example"))
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("MONEYHUB_ORIGINS", lines[0])
        self.assertIn("hub.example", lines[0])
        self.assertIn("no scheme", lines[0])


class TrustedProxy(SignedIn):
    def attempt(self, headers):
        return self.req("POST", "/api/login", body=json.dumps({"password": "wrong"}),
                        headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", **headers}, cookie=False)

    def client_ip(self, peer, xff=None):
        headers = email.message.Message()
        if xff is not None:
            headers["X-Forwarded-For"] = xff
        fake = SimpleNamespace(client_address=(peer, 40000), headers=headers, app=self.srv.app)
        return Handler._client_ip(fake)

    def client_ip_many(self, peer, values):
        headers = email.message.Message()
        for value in values:
            headers["X-Forwarded-For"] = value
        fake = SimpleNamespace(client_address=(peer, 40000), headers=headers, app=self.srv.app)
        return Handler._client_ip(fake)

    def keys(self) -> list[str]:
        with self.srv.app.hub.lock:
            return sorted(r["ip"] for r in hubdb.rows(self.srv.app.hub.hub, "SELECT ip FROM login_attempts"))

    def test_off_by_default_the_peer_address_is_the_key(self):
        self.srv.app.cfg.trusted_proxy = False
        self.attempt({"X-Forwarded-For": "203.0.113.7"})
        self.assertEqual(self.keys(), ["127.0.0.1"])

    def test_on_behind_a_loopback_proxy_the_last_forwarded_hop_is_the_key(self):
        self.srv.app.cfg.trusted_proxy = True
        try:
            self.attempt({"X-Forwarded-For": "203.0.113.7"})
            self.attempt({"X-Forwarded-For": "198.51.100.4, 203.0.113.7"})
            self.assertEqual(self.keys(), ["203.0.113.7"])
        finally:
            self.srv.app.cfg.trusted_proxy = False

    def test_on_without_a_forwarded_header_the_peer_is_still_the_key(self):
        self.srv.app.cfg.trusted_proxy = True
        try:
            self.attempt({})
            self.assertEqual(self.keys(), ["127.0.0.1"])
        finally:
            self.srv.app.cfg.trusted_proxy = False

    def test_the_compose_gateway_is_not_trusted_by_default(self):
        cfg = self.srv.app.cfg
        cfg.trusted_proxy = True
        try:
            self.assertEqual(self.client_ip("172.17.0.1", "203.0.113.7"), "172.17.0.1")
        finally:
            cfg.trusted_proxy = False

    def test_the_compose_gateway_can_be_trusted_explicitly(self):
        cfg = self.srv.app.cfg
        old = cfg.trusted_proxy_from
        cfg.trusted_proxy = True
        cfg.trusted_proxy_from = ("172.17.0.1/32",)
        try:
            self.assertEqual(self.client_ip("172.17.0.1", "203.0.113.7"), "203.0.113.7")
            self.assertEqual(self.client_ip("172.17.0.2", "203.0.113.7"), "172.17.0.2")
        finally:
            cfg.trusted_proxy = False
            cfg.trusted_proxy_from = old

    def test_a_mapped_peer_matches_a_plain_gateway(self):
        cfg = self.srv.app.cfg
        old = cfg.trusted_proxy_from
        cfg.trusted_proxy = True
        cfg.trusted_proxy_from = ("172.17.0.1/32",)
        try:
            self.assertEqual(self.client_ip("172.17.0.1", "203.0.113.7"), "203.0.113.7")
            self.assertEqual(self.client_ip("::ffff:172.17.0.1", "203.0.113.7"), "203.0.113.7")
            self.assertEqual(self.client_ip("::ffff:172.17.0.2", "203.0.113.7"), "::ffff:172.17.0.2")
        finally:
            cfg.trusted_proxy = False
            cfg.trusted_proxy_from = old

    def test_two_forwarded_headers_take_the_last_value(self):
        self.srv.app.cfg.trusted_proxy = True
        try:
            self.assertEqual(self.client_ip_many("127.0.0.1", ["198.51.100.4", "203.0.113.7"]), "203.0.113.7")
        finally:
            self.srv.app.cfg.trusted_proxy = False

    def test_a_garbage_hop_falls_back_to_the_peer(self):
        self.srv.app.cfg.trusted_proxy = True
        try:
            self.assertEqual(self.client_ip("127.0.0.1", "198.51.100.4, not-an-address"), "127.0.0.1")
            self.assertEqual(self.client_ip("127.0.0.1", "198.51.100.4,"), "127.0.0.1")
        finally:
            self.srv.app.cfg.trusted_proxy = False

    def test_a_very_long_hop_is_dropped_whole(self):
        self.srv.app.cfg.trusted_proxy = True
        try:
            self.assertEqual(self.client_ip("127.0.0.1", "x" * 3000), "127.0.0.1")
        finally:
            self.srv.app.cfg.trusted_proxy = False


class UploadCsrf(SignedIn):
    receipts = True

    def upload(self, headers):
        return self.req("POST", "/api/receipts/upload", body=JPEG, headers={"Content-Type": "image/jpeg", **headers})

    def test_an_old_browser_without_fetch_metadata_can_still_upload(self):
        self.assertEqual(self.upload({})[0], 403, "no Origin, no Sec-Fetch-Site: refused")
        st, data, _ = self.upload({"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 201, data)
        self.assertEqual(self.upload({"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.upload({"Sec-Fetch-Site": "none"})[0], 403, "an upload is stricter than other writes")
        self.assertEqual(self.upload({"Sec-Fetch-Site": "same-origin"})[0], 201)


class BruteForce(SignedIn):
    def attempt(self, password):
        st, _, h = self.req("POST", "/api/login", body=json.dumps({"password": password}),
                            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}, cookie=False)
        return st, h

    def test_five_wrong_passwords_lock_the_address_even_for_the_right_one(self):
        self.srv.app.limiter.hits.clear()
        for i in range(5):
            st, _ = self.attempt("wrong")
            self.assertIn(st, (401, 429), i)
        st, h = self.attempt(PW)
        self.assertEqual(st, 429, "the correct password does not end a lockout")
        self.assertGreater(int(h["retry-after"]), 0)
        with self.srv.app.hub.lock:
            row = hubdb.rows(self.srv.app.hub.hub, "SELECT * FROM login_attempts")
        self.assertEqual([r["failures"] for r in row], [5])

    def test_a_success_before_the_limit_clears_the_count(self):
        for _ in range(3):
            self.attempt("wrong")
        self.assertEqual(self.attempt(PW)[0], 200)
        with self.srv.app.hub.lock:
            self.assertEqual(hubdb.rows(self.srv.app.hub.hub, "SELECT * FROM login_attempts"), [])

    def test_the_burst_limiter_still_answers_429(self):
        self.srv.app.lockout.reset()
        codes = [self.attempt("wrong")[0] for _ in range(9)]
        self.assertIn(429, codes)


class SignInOff(SignedIn):
    def setUp(self):
        self.srv.app.cfg.no_auth = True
        self.addCleanup(setattr, self.srv.app.cfg, "no_auth", False)

    def test_only_direct_local_requests_are_answered(self):
        for host in ("127.0.0.1:8151", "localhost", "LOCALHOST:8151", "[::1]:8151"):
            self.assertEqual(self.req("GET", "/api/accounts", headers={"Host": host}, cookie=False)[0], 200, host)
        refused = [{"Host": h} for h in ("evil.example", "evil.example:8151", "localhost.evil.example", "192.0.2.9:8151", "")]
        refused.append({"Host": "localhost", "X-Forwarded-For": "192.0.2.1"})
        for headers in refused:
            for path in ("/api/accounts", "/logos/0123456789abcdef.png", "/"):
                self.assertEqual(self.req("GET", path, headers=headers, cookie=False)[0], 403, (headers, path))
        same = {"Host": "evil.example", "Origin": "http://evil.example", "Content-Type": "application/json"}
        self.assertEqual(self.req("POST", "/api/goals", "{}", same, cookie=False)[0], 403)
        self.assertEqual(self.req("GET", "/api/health", headers={"Host": "evil.example"}, cookie=False)[0], 200)


if __name__ == "__main__":
    unittest.main()
