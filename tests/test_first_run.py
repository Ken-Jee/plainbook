"""First run: with no password in the server's settings, the first visitor creates one in the app, but only
with the one-time setup code the server prints at start. Synthetic data only."""
from __future__ import annotations

import http.client
import io
import json
import re
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from moneyhub_oss import auth, cli, hubdb
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server, setup_banner

PW = "synthetic first password"
CODE_RE = re.compile(r"[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}")


class FirstRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.srv = None

    def tearDown(self):
        self.stop()
        self.tmp.cleanup()

    def cfg(self, **kw):
        base = dict(data_dir=self.data, pin=None, password=None, password_hash=None, no_auth=False,
                    bind="127.0.0.1", port=0)
        return Config(**{**base, **kw}).validate()

    def start(self, **kw):
        self.srv = make_server(self.cfg(**kw))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self.srv.app

    def stop(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv.app.hub.close()
            self.srv = None

    def req(self, method, path, body=None, cookie=None, ip_headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        h = {"Sec-Fetch-Site": "same-origin", **(ip_headers or {})}
        if body is not None:
            h["Content-Type"] = "application/json"
        if cookie:
            h["Cookie"] = cookie
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        set_cookie = r.getheader("Set-Cookie")
        c.close()
        return r.status, json.loads(raw) if raw else None, set_cookie

    def code(self):
        return auth.make_setup_code(self.data)

    def test_a_fresh_server_starts_without_a_password_and_asks_for_one(self):
        self.start()
        self.assertEqual(self.req("GET", "/api/login")[1], {"auth": "setup", "min_length": auth.MIN_PASSWORD, "signed_in": False})
        self.assertEqual(self.req("GET", "/api/connections")[0], 401, "nothing opens before a password exists")
        self.assertEqual(self.req("POST", "/api/login", {"password": PW})[:2],
                         (409, {"error": "no password yet; create one first"}))

    def test_the_first_visitor_cannot_claim_the_server_without_the_setup_code(self):
        self.start()
        code = self.code()
        for wrong in (None, "2222-2222-2222", code[:-1], code + "X"):
            status, body, cookie = self.req("POST", "/api/setup", {"code": wrong, "password": PW})
            self.assertEqual((status, body, cookie), (401, {"error": "wrong setup code"}, None), wrong)
        self.assertEqual(self.req("GET", "/api/login")[1]["auth"], "setup", "still open for the owner")
        self.assertIsNone(hubdb.get_setting(self.srv.app.hub.hub, auth.APP_PASSWORD_SETTING))

    def test_wrong_setup_codes_are_paced_per_address_and_never_lock_the_owner_out(self):
        """Review finding 6: a flood of wrong codes must not keep the owner from setting up a fresh server."""
        self.start(trusted_proxy=True, trusted_proxy_from=("127.0.0.1/32",))
        code = self.code()
        wrong = {"code": "2222-2222-2222", "password": PW}
        far = {"X-Forwarded-For": "203.0.113.5"}
        answers = [self.req("POST", "/api/setup", wrong, ip_headers=far)[0] for _ in range(11)]
        self.assertEqual(answers, [401] * 10 + [429], "paced per address")
        local = [self.req("POST", "/api/setup", wrong)[0] for _ in range(12)]
        self.assertEqual(set(local), {401}, "never paced on this computer")
        status, _, _ = self.req("POST", "/api/setup", {"code": code, "password": PW},
                                ip_headers={"X-Forwarded-For": "198.51.100.7"})
        self.assertEqual(status, 200, "no lock for everyone else")

    def test_the_owner_creates_a_password_with_the_code_and_is_signed_in(self):
        self.start()
        code = self.code()
        self.assertEqual(self.req("POST", "/api/setup", {"code": code, "password": "short"})[:2],
                         (400, {"error": f"use at least {auth.MIN_PASSWORD} characters"}))
        status, body, cookie = self.req("POST", "/api/setup", {"code": code.lower().replace("-", " "), "password": PW})
        self.assertEqual((status, body), (200, {"ok": True, "auth": "password"}))
        self.assertEqual(self.req("GET", "/api/connections", cookie=cookie.split(";")[0])[0], 200)
        self.assertEqual(self.req("GET", "/api/login")[1]["auth"], "password")
        stored = hubdb.get_setting(self.srv.app.hub.hub, auth.APP_PASSWORD_SETTING)
        self.assertTrue(stored.startswith("scrypt$") and PW not in stored, "only a salted hash is kept")
        self.assertFalse((self.data / auth.SETUP_CODE_FILE).exists(), "the code is gone once used")
        self.assertEqual(self.req("POST", "/api/setup", {"code": code, "password": "another password"})[:2],
                         (409, {"error": "a password is set already; sign in"}), "the code works once")
        self.assertEqual(self.req("POST", "/api/login", {"password": "another password"})[0], 401)
        self.assertEqual(self.req("POST", "/api/login", {"password": PW})[0], 200)
        self.stop()
        self.start()
        self.assertEqual(self.req("GET", "/api/login")[1]["auth"], "password", "kept across restarts")
        self.assertEqual(self.req("POST", "/api/login", {"password": PW})[0], 200)

    def test_a_password_in_the_server_settings_always_wins(self):
        self.start()
        self.req("POST", "/api/setup", {"code": self.code(), "password": PW})
        self.stop()
        self.start(password="synthetic env password")
        self.assertEqual(self.req("GET", "/api/login")[1]["auth"], "password")
        self.assertEqual(self.req("POST", "/api/login", {"password": PW})[0], 401, "the app's password is ignored")
        self.assertEqual(self.req("POST", "/api/login", {"password": "synthetic env password"})[0], 200)
        self.assertEqual(self.req("POST", "/api/setup", {"code": "2222-2222-2222", "password": PW})[:2],
                         (409, {"error": "a password is set already; sign in"}))
        self.assertFalse((self.data / auth.SETUP_CODE_FILE).exists())

    def test_a_settings_password_removes_the_app_one_and_signs_everyone_out(self):
        """Review finding 5: emptying the settings later must not bring back an old password made in the app."""
        self.start()
        _, _, cookie = self.req("POST", "/api/setup", {"code": self.code(), "password": PW})
        cookie = cookie.split(";")[0]
        self.assertEqual(self.req("GET", "/api/connections", cookie=cookie)[0], 200)
        self.stop()
        self.start(password="synthetic env password")
        self.assertEqual(self.req("GET", "/api/connections", cookie=cookie)[0], 401, "signed out")
        self.assertIsNone(hubdb.get_setting(self.srv.app.hub.hub, auth.APP_PASSWORD_SETTING))
        self.stop()
        self.start()
        self.assertEqual(self.req("GET", "/api/login")[1]["auth"], "setup", "no quiet fallback to the old password")
        self.assertEqual(self.req("POST", "/api/login", {"password": PW})[0], 409)

    def test_codes_are_read_as_ascii_only(self):
        code = self.code()
        lookalike = code.replace("-", "").translate(str.maketrans("0123456789", "\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19"))
        self.assertEqual(auth.normalize_code(lookalike).isascii(), True)
        self.assertEqual(auth.check_setup_code(self.data, code), True)
        if lookalike != code.replace("-", ""):
            self.assertFalse(auth.check_setup_code(self.data, lookalike))

    def test_an_empty_password_file_means_no_password_yet(self):
        """Docker needs the secret file to exist; left empty, the app asks for a password instead."""
        from moneyhub_oss.secretstore import EnvSecretStore
        empty = Path(self.tmp.name) / "moneyhub_password"
        empty.touch(); empty.chmod(0o644)  # nothing in it to protect, so its mode does not matter
        self.assertIsNone(EnvSecretStore({"MONEYHUB_PASSWORD_FILE": str(empty)}).get("MONEYHUB_PASSWORD"))
        empty.write_text("synthetic file password")
        with self.assertRaisesRegex(Exception, "chmod 600"):
            EnvSecretStore({"MONEYHUB_PASSWORD_FILE": str(empty)}).get("MONEYHUB_PASSWORD")

    def test_an_env_password_server_never_makes_a_setup_code(self):
        self.start(password="synthetic env password")
        self.assertFalse((self.data / auth.SETUP_CODE_FILE).exists())
        with mock.patch.dict("os.environ", {"MONEYHUB_DATA_DIR": str(self.data), "MONEYHUB_PASSWORD": "synthetic env password"}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["setup-code"]), 1)
        self.assertIn("no setup code is needed", out.getvalue())

    def test_the_code_is_printed_at_start_and_the_cli_makes_a_new_one(self):
        self.assertRegex(setup_banner(self.code()), CODE_RE)
        first = self.code()
        env = {"MONEYHUB_DATA_DIR": str(self.data)}
        with mock.patch.dict("os.environ", env, clear=False), redirect_stdout(io.StringIO()) as out:
            for name in ("MONEYHUB_PASSWORD", "MONEYHUB_PASSWORD_HASH", "MONEYHUB_PIN", "MONEYHUB_NO_AUTH"):
                mock.patch.dict("os.environ", {name: ""}).start()
            self.assertEqual(cli.main(["setup-code"]), 0)
        mock.patch.stopall()
        second = CODE_RE.search(out.getvalue()).group(0)
        self.assertNotIn(second, (self.data / auth.SETUP_CODE_FILE).read_text(), "only a hash is on disk")
        self.assertEqual((self.data / auth.SETUP_CODE_FILE).stat().st_mode & 0o777, 0o600)
        self.assertFalse(auth.check_setup_code(self.data, first), "a new code replaces the old one")
        self.assertTrue(auth.check_setup_code(self.data, second))


if __name__ == "__main__":
    unittest.main()
