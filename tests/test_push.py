from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from moneyhub_oss import cli, engine, fixture, notify, webpush
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
except ImportError:  # pragma: no cover
    ec = None

ROOT = Path(__file__).resolve().parent.parent
AS_OF = date(2030, 6, 23)
TZ = timezone(timedelta(hours=-5))
APPLE = "https://web.push.apple.com/QGsynthetic-device-token"


def at(day: date, hour: int, minute: int = 5) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


USERINFO = "user@"


class FakePush:

    def __init__(self):
        self.devices: dict[str, tuple] = {}
        self.status: dict[str, int] = {}
        self.calls: list[dict] = []

    def device(self, endpoint: str = APPLE) -> dict:
        ua = ec.generate_private_key(ec.SECP256R1())
        auth = webpush.b64u(os.urandom(16))
        self.devices[endpoint] = (ua, auth)
        return {"endpoint": endpoint, "keys": {"p256dh": webpush.b64u(webpush._point(ua.public_key())), "auth": auth}}

    def __call__(self, host, port, path, headers, body):
        endpoint = f"https://{host}{path}"
        ua, auth = self.devices[endpoint]
        self.calls.append({"endpoint": endpoint, "host": host, "port": port, "headers": headers,
                           "payload": json.loads(webpush.decrypt(body, ua, auth))})
        return self.status.get(endpoint, 201)

    def kinds(self) -> list[str]:
        return [c["payload"]["tag"] for c in self.calls]


@unittest.skipIf(ec is None, "cryptography not installed")
class Rfc8291AndVapid(unittest.TestCase):
    AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
    AS_PUBLIC = "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8"
    UA_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
    UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
    SALT = "DGv6ra1nlYgDCS1FRnbzlw"
    AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
    PLAINTEXT = "When I grow up, I want to be a watermelon"
    BODY = ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6"
            "cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def key(self, b64):
        return ec.derive_private_key(int.from_bytes(webpush.b64u_dec(b64), "big"), ec.SECP256R1())

    def test_encryption_matches_the_rfc_8291_test_vector(self):
        self.assertEqual(webpush.public_from_private(self.AS_PRIVATE), self.AS_PUBLIC)
        self.assertEqual(webpush.public_from_private(self.UA_PRIVATE), self.UA_PUBLIC)
        body = webpush.encrypt(self.PLAINTEXT.encode(), self.UA_PUBLIC, self.AUTH, as_private=self.key(self.AS_PRIVATE),
                               salt=webpush.b64u_dec(self.SALT))
        self.assertEqual(webpush.b64u(body), self.BODY)
        self.assertEqual(webpush.decrypt(webpush.b64u_dec(self.BODY), self.key(self.UA_PRIVATE), self.AUTH).decode(), self.PLAINTEXT)

    def test_padding_and_fresh_salt_and_key_per_message(self):
        a = webpush.encrypt(b"x", self.UA_PUBLIC, self.AUTH, pad_to=256)
        b = webpush.encrypt(b"x", self.UA_PUBLIC, self.AUTH, pad_to=256)
        self.assertNotEqual(a[:16], b[:16])
        self.assertNotEqual(a[21:86], b[21:86])
        self.assertEqual(len(a), 86 + 257 + 16)
        self.assertEqual(webpush.decrypt(a, self.key(self.UA_PRIVATE), self.AUTH), b"x")
        with self.assertRaises(ValueError):
            webpush.encrypt(b"x" * 4100, self.UA_PUBLIC, self.AUTH)

    def test_vapid_header_is_a_valid_es256_jwt_for_the_endpoint_origin(self):
        priv, pub = webpush.generate_key()
        self.assertTrue(webpush.valid_public_key(pub))
        h = webpush.vapid_header(APPLE, priv, "https://example.invalid/", now=1_900_000_000)
        m = re.fullmatch(r"vapid t=([\w-]+)\.([\w-]+)\.([\w-]+), k=([\w-]+)", h)
        self.assertTrue(m, h)
        self.assertEqual(m.group(4), pub)
        self.assertEqual(json.loads(webpush.b64u_dec(m.group(1))), {"typ": "JWT", "alg": "ES256"})
        claims = json.loads(webpush.b64u_dec(m.group(2)))
        self.assertEqual(claims, {"aud": "https://web.push.apple.com", "exp": 1_900_000_000 + 12 * 3600, "sub": "https://example.invalid/"})
        sig = webpush.b64u_dec(m.group(3))
        self.assertEqual(len(sig), 64)
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), webpush.b64u_dec(pub))
        der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
        key.verify(der, f"{m.group(1)}.{m.group(2)}".encode(), ec.ECDSA(hashes.SHA256()))

    def test_bad_keys_are_unavailable_not_a_crash(self):
        for bad in ("", "not base64 !", webpush.b64u(b"\x00" * 31), webpush.b64u(b"\xff" * 32)):
            with self.assertRaises(webpush.PushUnavailable):
                webpush.public_from_private(bad)


class PushKeyCommand(unittest.TestCase):
    def run_cli(self, *args, **env):
        out, err = io.StringIO(), io.StringIO()
        keep = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        with mock.patch.dict(os.environ, {**keep, "MONEYHUB_DATA_DIR": self.dir, **env}, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["push-key", *args])
        return code, out.getvalue(), err.getvalue()

    def test_generate_makes_a_working_key_and_never_a_second_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.dir = str(Path(tmp) / "data")
            code, out, err = self.run_cli("--generate")
            self.assertEqual(code, 0, err)
            lines = dict(ln.split("=", 1) for ln in out.splitlines() if ln and not ln.startswith("#"))
            self.assertEqual((list(lines), lines["MONEYHUB_NOTIFIER"]), (["MONEYHUB_NOTIFIER", "MONEYHUB_VAPID_KEY"], "webpush"))
            key = lines["MONEYHUB_VAPID_KEY"]
            self.assertEqual(notify.public_key(Path(self.dir)), webpush.public_from_private(key))
            self.assertNotIn(key, err)
            self.assertIn("plainbook restart", err)
            for env in ({}, {"MONEYHUB_VAPID_KEY": key}):
                code, out, err = self.run_cli("--generate", **env)
                self.assertEqual((code, out), (1, ""), "nothing may be added to the settings file")
                self.assertIn("STOP: ", err)
            self.assertEqual(notify.public_key(Path(self.dir)), webpush.public_from_private(key))
            self.assertEqual(self.run_cli("--write-public", MONEYHUB_VAPID_KEY=key)[0], 0)
            self.assertNotIn("replaces", err)

    def test_generate_says_what_it_replaces_and_what_went_wrong(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.dir = str(Path(tmp) / "data")
            self.assertIn("replaces MONEYHUB_NOTIFIER=webhook", self.run_cli("--generate", MONEYHUB_NOTIFIER="webhook")[2])
            self.dir = str(Path(tmp) / "other")
            with mock.patch.object(notify, "write_public_key", side_effect=OSError(28, "No space left on device")):
                code, _, err = self.run_cli("--generate")
            self.assertEqual(code, 1)
            self.assertIn("--write-public", err)


class Allowlist(unittest.TestCase):
    def test_only_https_on_a_known_push_service(self):
        for ok in (APPLE, "https://fcm.googleapis.com/fcm/send/abc", "https://updates.push.services.mozilla.com/wpush/v2/x",
                   "https://api.push.apple.com/3/device/x", "https://wns2-par02p.notify.windows.com/w/?token=x"):
            self.assertEqual(webpush.check_endpoint(ok)[1], 443, ok)
        for bad in ("http://web.push.apple.com/x", "https://web.push.apple.com.evil.example/x", "https://evilweb.push.apple.com.example/x",
                    "https://example.com/x", f"https://{USERINFO}web.push.apple.com/x", "https://web.push.apple.com:8443/x",
                    "https://127.0.0.1/x", "https://[::1]/x", "https://localhost/x", "https://push.apple.com/x", "",
                    "https://web.push.apple.com/x\r\nHost: evil", "ftp://web.push.apple.com/x", "https:///x", 42):
            with self.assertRaises(webpush.EndpointRefused, msg=repr(bad)):
                webpush.check_endpoint(bad)

    def test_send_refuses_before_encrypting_and_never_reaches_the_transport(self):
        called = []
        sub = {"endpoint": "https://evil.example/x", "p256dh": "A" * 87, "auth": "A" * 22}
        with self.assertRaises(webpush.EndpointRefused):
            webpush.send(sub, {"t": 1}, "irrelevant", transport=lambda *a: called.append(a) or 201)
        self.assertEqual(called, [])

    def test_a_known_host_that_resolves_to_a_private_address_is_refused(self):
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            with self.assertRaises(webpush.EndpointRefused):
                webpush.check_resolves_public("web.push.apple.com")
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("17.188.143.1", 443))]):
            webpush.check_resolves_public("web.push.apple.com")

    def test_the_real_transport_connects_only_to_the_checked_host(self):
        conns = []

        class Conn:
            def __init__(self, host, port, timeout, context):
                conns.append((host, port))

            def request(self, method, path, body, headers):
                conns.append((method, path))

            def getresponse(self):
                return mock.Mock(status=201, read=lambda n: b"")

            def close(self):
                pass
        with mock.patch("http.client.HTTPSConnection", Conn), mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("17.188.143.1", 443))]):
            self.assertEqual(webpush.https_transport("web.push.apple.com", 443, "/QG", {}, b""), 201)
        self.assertEqual(conns, [("web.push.apple.com", 443), ("POST", "/QG")])


def _hub_env(root: Path, as_of: date = AS_OF):
    os.environ["MONEYHUB_TODAY"] = as_of.isoformat()
    c = fixture.build(root / "money.sqlite", as_of)
    cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, notifier="webpush")
    return cfg, c


@unittest.skipIf(ec is None, "cryptography not installed")
class SenderJob(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg, c = _hub_env(self.root)
        self.hub = Hub(self.cfg)
        fixture.seed_hub(self.hub, c["payday_anchor"])
        self.money = (self.root / "money.sqlite").read_bytes()
        self.key, self.pub = webpush.generate_key()
        notify.write_public_key(self.cfg.data_dir, self.pub)
        self.fake = FakePush()
        st, _ = self.hub.handle("POST", "/api/push/subscribe", {}, {"subscription": self.fake.device(), "device": "iPhone"})
        self.assertEqual(st, 200)

    def tearDown(self):
        self.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def run_at(self, when: datetime, key="default", **kw):
        return notify.run(self.hub, now=when, key=self.key if key == "default" else key, transport=self.fake, **kw)

    def charge(self, tid, dollars, name="ZAPPY SHOES", merchant="Zappy", day=AS_OF, **kw):
        fixture.add_charge(self.root / "money.sqlite", tid, day, dollars, name, merchant, "GENERAL_MERCHANDISE",
                           "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES", **kw)
        self.hub._bump()

    def test_bill_tomorrow_and_recap_once_each(self):
        r = self.run_at(at(AS_OF, 19))
        self.assertEqual((r["sent"], r["status"]), (2, "ok"))
        self.assertEqual(self.fake.kinds(), ["bill", "recap"])
        bill = self.fake.calls[0]["payload"]
        self.assertEqual(bill["title"], "Bill tomorrow")
        self.assertIn("City Water Utility", bill["body"])
        self.assertEqual(bill["url"], "#/home?sheet=how-safe")
        self.assertEqual(self.fake.calls[0]["headers"]["Content-Encoding"], "aes128gcm")
        self.assertTrue(self.fake.calls[0]["headers"]["Authorization"].startswith("vapid t="))
        self.assertLessEqual(int(self.fake.calls[0]["headers"]["TTL"]), 3 * 3600)
        for when in (at(AS_OF, 19, 30), at(AS_OF, 21)):
            self.assertEqual(self.run_at(when)["sent"], 0)
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(self.money, (self.root / "money.sqlite").read_bytes())

    def test_no_bill_or_recap_outside_their_windows(self):
        self.run_at(at(AS_OF, 9))
        self.run_at(at(AS_OF, 17, 30))
        self.assertEqual(self.fake.kinds(), ["recap"])
        self.run_at(at(AS_OF - timedelta(days=1), 19))
        self.assertEqual(self.fake.kinds(), ["recap"])

    def test_unusual_charge_once_even_when_the_pending_row_posts(self):
        self.charge("syn_pend_1", 212.40, pending=1)
        self.assertEqual(self.run_at(at(AS_OF, 9))["sent"], 1)
        p = self.fake.calls[0]["payload"]
        self.assertEqual((p["title"], p["tag"]), ("Unusual charge", "unusual"))
        self.assertIn("$212", p["body"])
        self.assertIn("(pending)", p["body"])
        self.charge("syn_post_1", 212.40, pending=0, pending_id="syn_pend_1")
        self.assertEqual(self.run_at(at(AS_OF, 15))["sent"], 0)
        self.assertEqual(len(self.fake.calls), 1)

    def test_routine_and_expected_charges_are_not_unusual(self):
        self.charge("syn_small", 40.00)
        self.run_at(at(AS_OF, 9))
        self.assertEqual(self.fake.calls, [])
        d = self.hub.data()
        everything = self.hub.unusual(d, "2000-01-01")
        self.assertEqual([u for u in everything if u["merchant_key"] == "riverbend apartments"], [])
        for i, day in enumerate((AS_OF - timedelta(days=60), AS_OF - timedelta(days=40), AS_OF - timedelta(days=20), AS_OF)):
            self.charge(f"syn_costbox_{i}", 180.00 + i, name="COSTBOX WHOLESALE #88", merchant="Costbox", day=day)
        d = self.hub.data()
        ids = {u["id"] for u in self.hub.unusual(d, "2000-01-01")}
        self.assertIn("syn_costbox_0", ids)
        self.assertNotIn("syn_costbox_3", ids)

    def test_daily_cap_of_three_and_the_rest_wait_for_tomorrow(self):
        for i in range(5):
            self.charge(f"syn_big_{i}", 300 + i, name=f"BIGBUY STORE {i}", merchant=f"Bigbuy {i}")
        r = self.run_at(at(AS_OF, 9))
        self.assertEqual((r["sent"], r["held"]), (3, 2))
        self.assertEqual(self.run_at(at(AS_OF, 15))["sent"], 0)
        self.assertEqual(self.run_at(at(AS_OF + timedelta(days=1), 7))["sent"], 2)
        self.assertEqual(len(self.fake.calls), 5)
        self.assertEqual(len({c["payload"]["body"] for c in self.fake.calls}), 5)

    def test_quiet_hours_hold_until_morning(self):
        self.charge("syn_night", 480.00, day=AS_OF)
        for when in (at(AS_OF, 22, 0), at(AS_OF, 23, 50), at(AS_OF + timedelta(days=1), 3), at(AS_OF + timedelta(days=1), 6, 59)):
            r = self.run_at(when)
            self.assertEqual(r["sent"], 0, when)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.run_at(at(AS_OF + timedelta(days=1), 7, 5))["sent"], 1)
        self.assertEqual(self.fake.kinds(), ["unusual"])

    def test_a_bill_notice_that_cannot_go_out_by_22_expires(self):
        self.run_at(at(AS_OF, 19), key=None)
        self.assertEqual(self.fake.calls, [])
        r = self.run_at(at(AS_OF, 22, 30))
        self.assertGreaterEqual(r["expired"], 2)
        self.run_at(at(AS_OF + timedelta(days=1), 7, 5))
        self.assertEqual(self.fake.calls, [])

    def test_410_and_404_drop_the_subscription(self):
        other = "https://fcm.googleapis.com/fcm/send/synthetic"
        self.hub.handle("POST", "/api/push/subscribe", {}, {"subscription": self.fake.device(other)})
        self.fake.status[APPLE] = 410
        self.fake.status[other] = 404
        r = self.run_at(at(AS_OF, 19))
        self.assertEqual(r["dropped"], 2)
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM push_subscriptions").fetchone()[0], 0)
        self.assertEqual(r["sent"], 0)
        self.assertEqual(self.hub.handle("GET", "/api/push", {}, None)[1]["devices"], [])

    def test_server_errors_retry_then_give_up(self):
        self.fake.status[APPLE] = 503
        self.charge("syn_retry", 260.00)
        self.assertEqual(self.run_at(at(AS_OF, 9))["held"], 1)
        self.assertEqual(self.run_at(at(AS_OF, 10))["held"], 1)
        self.assertEqual(self.run_at(at(AS_OF, 11))["failed"], 1)
        self.assertEqual(self.run_at(at(AS_OF, 12))["sent"], 0)
        self.assertEqual(len(self.fake.calls), 3)
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM push_subscriptions").fetchone()[0], 1)

    def test_a_row_outside_the_allowlist_is_never_contacted_and_is_dropped(self):
        dev = self.fake.device("https://evil.example/collect")
        self.hub.hub.execute("INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, created_at) VALUES(?,?,?,?,?)",
                             (dev["endpoint"], dev["keys"]["p256dh"], dev["keys"]["auth"], self.pub, "x"))
        self.run_at(at(AS_OF, 19))
        self.assertTrue(self.fake.calls)
        self.assertEqual({c["host"] for c in self.fake.calls}, {"web.push.apple.com"})
        self.assertIsNone(self.hub.hub.execute("SELECT 1 FROM push_subscriptions WHERE endpoint LIKE '%evil%'").fetchone())

    def test_no_key_sends_nothing_keeps_the_events_and_says_why(self):
        r = self.run_at(at(AS_OF, 19), key=None)
        self.assertEqual(r["sent"], 0)
        self.assertTrue(r["status"].startswith("no key"))
        self.assertEqual(self.fake.calls, [])
        st = self.hub.handle("GET", "/api/push", {}, None)[1]
        self.assertTrue(st["last_run"]["status"].startswith("no key"))
        self.assertEqual(st["queued"], 2)
        self.assertEqual(self.run_at(at(AS_OF, 19, 30))["sent"], 2)
        r = self.run_at(at(AS_OF, 20), key="not-a-key")
        self.assertEqual(r["status"], "ok")
        self.charge("syn_badkey", 333.00)
        self.assertTrue(self.run_at(at(AS_OF, 20, 30), key="not-a-key")["status"].startswith("bad key"))

    def test_a_new_key_drops_devices_made_with_the_old_one(self):
        key2, pub2 = webpush.generate_key()
        r = notify.run(self.hub, now=at(AS_OF, 19), key=key2, transport=self.fake)
        self.assertEqual((r["sent"], r["dropped"]), (0, 1))
        self.assertIn("key changed", r["status"])
        self.assertEqual(notify.public_key(self.cfg.data_dir), pub2)

    def test_switches_and_amounts_off(self):
        self.hub.handle("PUT", "/api/push/prefs", {}, {"recap": False, "amounts": False})
        self.run_at(at(AS_OF, 19))
        self.assertEqual(self.fake.kinds(), ["bill"])
        body = self.fake.calls[0]["payload"]["body"]
        self.assertNotIn("$", body)
        self.assertFalse(re.search(r"\d", body), body)
        self.assertIn("City Water Utility", body)
        self.hub.handle("PUT", "/api/push/prefs", {}, {"unusual": False})
        self.charge("syn_off", 999.00)
        self.run_at(at(AS_OF + timedelta(days=1), 9))
        self.assertEqual(self.fake.kinds(), ["bill"])
        self.assertEqual(self.hub.handle("PUT", "/api/push/prefs", {}, {"recap": "yes"})[0], 400)
        self.assertEqual(self.hub.handle("PUT", "/api/push/prefs", {}, {"nope": True})[0], 400)

    def test_send_a_test_goes_out_even_at_night_and_does_not_count(self):
        st, body = self.hub.handle("POST", "/api/push/test", {}, {})
        self.assertEqual(st, 202)
        self.assertTrue((self.cfg.data_dir / notify.MARKER).exists())
        self.assertEqual(self.hub.handle("POST", "/api/push/test", {}, {})[0], 409)
        self.run_at(at(AS_OF, 23, 30))
        self.assertEqual(self.fake.kinds(), ["test"])
        self.assertFalse((self.cfg.data_dir / notify.MARKER).exists())
        for i in range(3):
            self.charge(f"syn_t{i}", 400 + i, name=f"BIGBUY STORE {i}", merchant=f"Bigbuy {i}")
        self.assertEqual(self.run_at(at(AS_OF + timedelta(days=1), 9))["sent"], 3)

    def _mark_tomorrows_water(self, action: str) -> str:
        home = self.hub.handle("GET", "/api/home", {}, None)[1]
        water = next(b for b in home["tomorrow"]["bills"] if b["merchant"] == "City Water Utility")
        st, _ = self.hub.handle("POST", "/api/feedback", {}, {"target": "series", "id": water["series_key"], "action": action})
        self.assertEqual(st, 201)
        return water["series_key"]

    def _assert_not_tomorrows_bill(self, key: str):
        home = self.hub.handle("GET", "/api/home", {}, None)[1]
        self.assertEqual([b for b in home["tomorrow"]["bills"] if b.get("series_key") == key], [])
        self.assertNotIn(key, [b.get("series_key") for b in home["safe"]["bills"]])
        self.assertEqual(home["tomorrow"]["bills"], [])
        self.assertIsNone(home["tomorrow"]["cash_after_cents"])
        self.assertIsNone(notify.compose_bill(home))
        self.run_at(at(AS_OF, 19))
        self.assertNotIn("bill", self.fake.kinds())
        self.assertIsNone(self.hub.hub.execute("SELECT 1 FROM push_events WHERE key LIKE 'bill:%'").fetchone())

    def test_a_bill_marked_cancelled_is_not_tomorrows_bill_on_home_or_in_the_push(self):
        self._assert_not_tomorrows_bill(self._mark_tomorrows_water("cancelled"))

    def test_a_bill_marked_not_a_bill_is_not_tomorrows_bill_on_home_or_in_the_push(self):
        self._assert_not_tomorrows_bill(self._mark_tomorrows_water("not_bill"))

    def test_a_cancelled_plan_that_charged_again_is_tomorrows_bill_again(self):
        key = self._mark_tomorrows_water("cancelled")
        self.hub.hub.execute("UPDATE recurring_marks SET cancelled_on='2030-05-10' WHERE series_key=?", (key,))
        self.hub._bump()
        home = self.hub.handle("GET", "/api/home", {}, None)[1]
        self.assertIn(key, [b.get("series_key") for b in home["tomorrow"]["bills"]])
        self.assertIn(key, [b.get("series_key") for b in home["safe"]["bills"]])
        self.run_at(at(AS_OF, 19))
        self.assertIn("bill", self.fake.kinds())
        self.assertIn("City Water Utility", self.fake.calls[self.fake.kinds().index("bill")]["payload"]["body"])

    def test_a_dns_failure_retries_and_keeps_the_device(self):
        import socket
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror(-3, "Temporary failure in name resolution")):
            r = notify.run(self.hub, now=at(AS_OF, 19), key=self.key, transport=None)
        self.assertEqual((r["sent"], r["dropped"]), (0, 0))
        self.assertGreaterEqual(r["held"], 1)
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM push_subscriptions").fetchone()[0], 1)
        self.assertEqual(self.run_at(at(AS_OF, 19, 30))["sent"], 2)

    def test_the_summary_carries_counts_only(self):
        self.charge("syn_sum", 512.34)
        r = self.run_at(at(AS_OF, 19))
        text = json.dumps(r) + (self.hub.hub.execute("SELECT value FROM settings WHERE key='push.last_run'").fetchone()[0])
        for leak in ("$", "Zappy", "Water", "512", "web.push.apple.com", self.key):
            self.assertNotIn(leak, text)


class CryptographyMissing(unittest.TestCase):
    SCRIPT = r"""
import sys, json, os, tempfile, threading, http.client
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
class Block:
    def find_spec(self, name, path=None, target=None):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("blocked for the test")
sys.meta_path.insert(0, Block())
from moneyhub_oss import fixture, notify, webpush
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from moneyhub_oss.api import Hub
root = Path(tempfile.mkdtemp())
os.environ["MONEYHUB_TODAY"] = "2030-06-23"
fixture.build(root / "money.sqlite", date(2030, 6, 23))
cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, notifier="webpush")
srv = make_server(cfg)
threading.Thread(target=srv.serve_forever, daemon=True).start()
pub = "B" + "A" * 86
notify.write_public_key(cfg.data_dir, "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
out = {"available": webpush.available()}
def req(m, p, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    c.request(m, p, body=json.dumps(body) if body is not None else None, headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    r = c.getresponse(); d = r.read(); c.close(); return r.status
out["home"] = req("GET", "/api/home")
out["push"] = req("GET", "/api/push")
sub = {"endpoint": "https://web.push.apple.com/QGx", "keys": {"p256dh": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4", "auth": "BTBZMqHH6r4Tts7J_aSIgg"}}
out["subscribe"] = req("POST", "/api/push/subscribe", {"subscription": sub})
hub = Hub(cfg)
sent = []
r = notify.run(hub, now=datetime(2030, 6, 23, 19, 5, tzinfo=timezone(timedelta(hours=-5))), key="yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw", transport=lambda *a: sent.append(a) or 201)
out["run"] = {k: r[k] for k in ("sent", "held", "status")}
out["calls"] = len(sent)
print(json.dumps(out))
"""

    def test_unavailable_and_nothing_else_breaks(self):
        r = subprocess.run([sys.executable, "-c", self.SCRIPT], cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out["available"], [False, "the Python package 'cryptography' is not installed"])
        self.assertEqual((out["home"], out["push"], out["subscribe"]), (200, 200, 200))
        self.assertEqual(out["run"]["sent"], 0)
        self.assertGreater(out["run"]["held"], 0)
        self.assertTrue(out["run"]["status"].startswith("unavailable"))
        self.assertEqual(out["calls"], 0)


@unittest.skipIf(ec is None, "cryptography not installed")
class TruthAgainstTheApi(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg, c = _hub_env(cls.root)
        fixture.add_charge(cls.root / "money.sqlite", "syn_truth_big", AS_OF, 212.40, "MEGAMART ONLINE", "Megamart", "GENERAL_MERCHANDISE",
                           "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES", pending=1)
        fixture.add_charge(cls.root / "money.sqlite", "syn_truth_share", AS_OF - timedelta(days=1), 120.00, "CINEPLEX 14", "Cineplex",
                           "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT")
        cls.srv = make_server(cls.cfg)
        fixture.seed_hub(cls.srv.app.hub, c["payday_anchor"])
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.key, pub = webpush.generate_key()
        notify.write_public_key(cls.cfg.data_dir, pub)
        cls.fake = FakePush()
        assert cls.req("POST", "/api/push/subscribe", {"subscription": cls.fake.device(), "device": "iPhone"})[0] == 200
        cls.sender = Hub(cls.cfg)
        cls.result = notify.run(cls.sender, now=at(AS_OF, 19), key=cls.key, transport=cls.fake)
        cls.sent = {c["payload"]["tag"]: c["payload"] for c in cls.fake.calls}
        cls.events = {e["kind"]: e for e in (dict(r) for r in cls.sender.hub.execute("SELECT * FROM push_events"))}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        cls.sender.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    @classmethod
    def req(cls, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=30)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def test_three_kinds_went_out_within_the_cap(self):
        self.assertEqual(self.result["status"], "ok")
        self.assertEqual(sorted(self.sent), ["bill", "recap", "unusual"])
        self.assertEqual(self.result["sent"], 3)
        self.assertGreaterEqual(self.result["held"], 1)

    def test_bill_tomorrow_equals_home_and_the_how_safe_sheet(self):
        _, home = self.req("GET", "/api/home")
        tm, safe = home["tomorrow"], home["safe"]
        ev = notify.compose_bill(self.sender.home())
        self.assertEqual(ev["figures"]["amounts"], [b["amount_cents"] for b in tm["bills"]])
        self.assertEqual(ev["figures"]["cash_after_cents"], tm["cash_after_cents"])
        self.assertEqual(tm["cash_after_cents"], safe["available_cents"] - sum(b["amount_cents"] for b in safe["bills"] if b["date"] <= tm["date"]))
        body = self.sent["bill"]["body"]
        self.assertIn(f"{tm['bills'][0]['merchant']} {notify.money(tm['bills'][0]['amount_cents'])}", body)
        self.assertIn(f"Cash after: {notify.money(tm['cash_after_cents'])}", body)
        self.assertEqual(tm["date"], (AS_OF + timedelta(days=1)).isoformat())

    def test_unusual_charge_equals_the_transaction_and_its_category(self):
        u = self.sent["unusual"]
        self.assertIn("Megamart", u["body"])
        _, t = self.req("GET", "/api/transactions/syn_truth_big")
        self.assertIn(notify.money(-t["amount_cents"]), u["body"])
        self.assertTrue(u["url"] in ("#/checks", f"#/activity?merchant={quote(t['merchant_key'], safe='')}&txn=syn_truth_big"), u["url"])
        _, checks = self.req("GET", "/api/checks")
        self.assertEqual(u["url"] == "#/checks", f"merchant:{t['merchant_key']}" in {i["key"] for i in checks["items"]})
        d = self.sender.data()
        share = next(x for x in self.sender.unusual(d, "2030-06-20") if x["id"] == "syn_truth_share")
        self.assertEqual(share["why"], "share")
        _, cat = self.req("GET", "/api/category/" + quote(share["category"], safe=""))
        self.assertEqual(share["typical_cents"], cat["node"]["typical_cents"])
        ev = notify.compose_unusual(share, cat["node"]["label"], False)
        self.assertIn(f"more than half of a typical month of {cat['node']['label']} ({notify.money(cat['node']['typical_cents'])})", ev["body"])
        self.assertEqual(ev["figures"]["amount_cents"], self.req("GET", "/api/transactions/syn_truth_share")[1]["amount_cents"])
        _, home = self.req("GET", "/api/home?since=2000-01-01T00:00:00")
        self.assertTrue({"syn_truth_big", "syn_truth_share"} <= {x["id"] for x in home["changed"]["unusual"]})

    def test_recap_equals_activity_spend_home_and_checks(self):
        r = self.sent["recap"]
        _, home = self.req("GET", "/api/home")
        wk = home["week"]
        self.assertEqual((wk["from"], wk["to"]), ("2030-06-17", "2030-06-23"))
        _, act = self.req("GET", f"/api/transactions?from={wk['from']}&to={wk['to']}&limit=500")
        self.assertEqual(act["spend_cents"], wk["spent_cents"])
        self.assertEqual(r["url"], f"#/activity?from={wk['from']}&to={wk['to']}")
        self.assertIn(f"This week {notify.money(act['spend_cents'])} spent.", r["body"])
        m = home["month"]
        self.assertIn(f"on pace for ~{notify.money(m['projection_cents'])} vs typical {notify.money(m['typical_cents'])} (estimate)", r["body"])
        _, checks = self.req("GET", "/api/checks")
        self.assertIn(f" {checks['count']} things to confirm.", r["body"])
        self.assertNotIn("credit", r["body"].lower())
        _, spend = self.req("GET", "/api/spend")
        self.assertEqual((spend["totals"]["projection_cents"], spend["totals"]["typical_cents"]), (m["projection_cents"], m["typical_cents"]))

    def test_every_notification_links_to_an_app_page(self):
        for p in self.sent.values():
            self.assertTrue(p["url"].startswith("#/"), p["url"])


class PushRoutes(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg, _ = _hub_env(cls.root)
        cls.cfg.pin, cls.cfg.no_auth = "4242", False
        cls.srv = make_server(cls.cfg)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.money = (cls.root / "money.sqlite").read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}
        if cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data[:1] in (b"{", b"[") else data)

    def setUp(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("POST", "/api/login", body=json.dumps({"pin": "4242"}), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        self.cookie = r.getheader("Set-Cookie").split(";")[0]
        c.close()

    def tearDown(self):
        self.assertEqual((self.root / "money.sqlite").read_bytes(), self.money, "money store changed")

    SUB = {"endpoint": APPLE, "keys": {"p256dh": Rfc8291AndVapid.UA_PUBLIC, "auth": Rfc8291AndVapid.AUTH}}

    def test_not_set_up_until_the_public_key_exists(self):
        (self.cfg.data_dir / notify.PUBLIC_FILE).unlink(missing_ok=True)
        st, body = self.req("GET", "/api/push")
        self.assertEqual((st, body["ready"], body["public_key"]), (200, False, None))
        self.assertIn("push-key --generate", body["reason"])
        self.assertEqual(self.req("POST", "/api/push/subscribe", {"subscription": self.SUB})[0], 409)
        notify.write_public_key(self.cfg.data_dir, Rfc8291AndVapid.AS_PUBLIC)
        st, body = self.req("GET", "/api/push")
        self.assertEqual((body["ready"], body["public_key"]), (True, Rfc8291AndVapid.AS_PUBLIC))

    def test_auth_csrf_and_body_guards_on_every_push_route(self):
        notify.write_public_key(self.cfg.data_dir, Rfc8291AndVapid.AS_PUBLIC)
        routes = [("GET", "/api/push", None), ("POST", "/api/push/subscribe", {"subscription": self.SUB}),
                  ("POST", "/api/push/unsubscribe", {"endpoint": APPLE}), ("PUT", "/api/push/prefs", {"bill": True}), ("POST", "/api/push/test", {})]
        for m, p, b in routes:
            self.assertEqual(self.req(m, p, b, cookie=False)[0], 401, p)
            self.assertEqual(self.req(m, p, b, headers={"Cookie": "mh_session=1.2.3"}, cookie=False)[0], 401, p)
            if m != "GET":
                self.assertEqual(self.req(m, p, b, headers={"Sec-Fetch-Site": "cross-site"})[0], 403, p)
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
                c.request(m, p, body="endpoint=x", headers={"Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "same-origin", "Cookie": self.cookie})
                self.assertEqual(c.getresponse().status, 415, p)
                c.close()
        for bad in ({"subscription": "x"}, {"subscription": {"endpoint": APPLE}}, {"subscription": {"endpoint": "https://evil.example/x", "keys": self.SUB["keys"]}},
                    {"subscription": {"endpoint": "http://web.push.apple.com/x", "keys": self.SUB["keys"]}},
                    {"subscription": {"endpoint": APPLE, "keys": {"p256dh": "short", "auth": self.SUB["keys"]["auth"]}}},
                    {"subscription": {"endpoint": APPLE, "keys": {"p256dh": self.SUB["keys"]["p256dh"], "auth": 12}}},
                    {"subscription": {"endpoint": ["x"], "keys": self.SUB["keys"]}}):
            self.assertEqual(self.req("POST", "/api/push/subscribe", bad)[0], 400, bad)
        self.assertEqual(self.req("POST", "/api/push/unsubscribe", {})[0], 400)
        self.assertEqual(self.req("POST", "/api/push/test", {})[0], 409)

    def test_subscribe_list_and_unsubscribe_and_a_bounded_list(self):
        notify.write_public_key(self.cfg.data_dir, Rfc8291AndVapid.AS_PUBLIC)
        st, body = self.req("POST", "/api/push/subscribe", {"subscription": self.SUB, "device": "iPhone"})
        self.assertEqual((st, [d["endpoint"] for d in body["devices"]], body["devices"][0]["service"]), (200, [APPLE], "web.push.apple.com"))
        self.req("POST", "/api/push/subscribe", {"subscription": self.SUB, "device": "iPhone"})
        self.assertEqual(len(self.req("GET", "/api/push")[1]["devices"]), 1)
        for i in range(notify.MAX_SUBSCRIPTIONS + 2):
            self.req("POST", "/api/push/subscribe", {"subscription": {**self.SUB, "endpoint": f"{APPLE}-{i}"}})
        self.assertEqual(len(self.req("GET", "/api/push")[1]["devices"]), notify.MAX_SUBSCRIPTIONS)
        for d in self.req("GET", "/api/push")[1]["devices"]:
            self.req("POST", "/api/push/unsubscribe", {"endpoint": d["endpoint"]})
        self.assertEqual(self.req("GET", "/api/push")[1]["devices"], [])

    def test_every_push_write_route_leaves_bank_data_untouched(self):
        notify.write_public_key(self.cfg.data_dir, Rfc8291AndVapid.AS_PUBLIC)
        (self.cfg.data_dir / notify.MARKER).unlink(missing_ok=True)
        with mock.patch.object(notify, "TEST_COOLDOWN", timedelta(0)):
            for m, path, body in [("POST", "/api/push/subscribe", {"subscription": self.SUB, "device": "iPhone"}),
                                  ("PUT", "/api/push/prefs", {"recap": False, "amounts": False}),
                                  ("POST", "/api/push/test", {}),
                                  ("PUT", "/api/push/prefs", {"recap": True, "amounts": True}),
                                  ("POST", "/api/push/unsubscribe", {"endpoint": APPLE})]:
                st, payload = self.req(m, path, body)
                self.assertLess(st, 300, (m, path, payload))
                self.assertEqual((self.root / "money.sqlite").read_bytes(), self.money, f"{m} {path} touched the bank data")
        (self.cfg.data_dir / notify.MARKER).unlink(missing_ok=True)

    def test_route_templates_keep_their_shape(self):
        from moneyhub_oss.server import route_template
        for p in ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/prefs", "/api/push/test"):
            self.assertEqual(route_template(p), p)

    def test_the_service_worker_shows_and_routes_pushes_and_still_never_caches_the_api(self):
        st, sw = self.req("GET", "/sw.js", cookie=False)
        self.assertEqual(st, 200)
        sw = sw.decode()
        self.assertIn('url.pathname.startsWith("/api/")) return;', sw)
        for needle in ('addEventListener("push"', "showNotification", 'addEventListener("notificationclick"', "openWindow", 'startsWith("#/")'):
            self.assertIn(needle, sw)
        self.assertNotIn("caches.open(CACHE).then((c) => c.put(", sw.split('addEventListener("push"')[1])


class EngineFigures(unittest.TestCase):
    D = date(2030, 6, 23)

    def safe(self):
        return {"available_cents": 100000, "bills": [
            {"merchant": "Late", "date": "2030-06-20", "amount_cents": 5000, "series_key": "late|out"},
            {"merchant": "Power", "date": "2030-06-24", "amount_cents": 13000, "series_key": "power|out"},
            {"merchant": "Phone", "date": "2030-06-24", "amount_cents": 8500, "series_key": "phone|out"},
            {"merchant": "Rent", "date": "2030-07-01", "amount_cents": 155000, "series_key": "rent|out"}]}

    def test_cash_after_counts_every_bill_up_to_that_day(self):
        self.assertEqual(engine.cash_after(self.safe(), "2030-06-24"), 100000 - 5000 - 13000 - 8500)
        self.assertEqual(engine.cash_after(self.safe(), "2030-06-21"), 95000)

    def test_bills_on_a_day_detected_listed_card_and_elsewhere(self):
        rec = [{"active": True, "kind": "bill", "next_expected": "2030-06-24", "late": False, "merchant": "Power", "merchant_key": "power",
                "series_key": "power|out", "typical_cents": 13000, "variable": True, "occurrences": 9},
               {"active": True, "kind": "subscription", "next_expected": "2030-06-24", "late": True, "merchant": "Late again", "merchant_key": "x",
                "series_key": "x|out", "typical_cents": 999, "variable": False},
               {"active": True, "kind": "income", "next_expected": "2030-06-24", "late": False, "merchant": "Pay", "merchant_key": "pay",
                "series_key": "pay|in", "typical_cents": 180000, "variable": False}]
        listed = [{"id": 1, "label": "Water", "due_day": 24, "amount_cents": 15600, "active": 1, "matched": False, "paid_from": None, "variable": 1},
                  {"id": 2, "label": "Renters", "due_day": 24, "amount_cents": 1800, "active": 1, "matched": False, "paid_from": "card"},
                  {"id": 3, "label": "Gym", "due_day": 24, "amount_cents": 3000, "active": 1, "matched": False, "paid_from": "elsewhere"},
                  {"id": 4, "label": "Phone list", "due_day": 24, "amount_cents": 8500, "active": 1, "matched": True, "series_key": "phone|out"},
                  {"id": 5, "label": "Other day", "due_day": 25, "amount_cents": 700, "active": 1, "matched": False}]
        r = engine.bills_on(date(2030, 6, 24), self.D, rec, listed, self.safe())
        self.assertEqual([(b["merchant"], b["estimate"], b["card"]) for b in r["bills"]], [("Power", False, False), ("Water", True, False), ("Renters", True, True)])
        self.assertEqual(r["total_cents"], 13000 + 15600)
        self.assertEqual(r["cash_after_cents"], 100000 - 5000 - 13000 - 8500 - 15600)
        self.assertTrue(r["estimate"])
        self.assertIsNone(engine.bills_on(date(2030, 6, 26), self.D, rec, listed, self.safe())["cash_after_cents"])

    def test_spend_between_nets_refunds_counts_pending_and_skips_income_and_transfers(self):
        t = lambda d, c, cat, pend=0: {"date": d, "amount_cents": c, "category": cat, "pending": pend}
        rows = [t("2030-06-17", -5000, "groceries"), t("2030-06-18", 1200, "groceries"), t("2030-06-23", -800, "dining.restaurants", 1),
                t("2030-06-19", 180000, "income.pay"), t("2030-06-19", -10000, "transfer"), t("2030-06-16", -999, "groceries"), t("2030-06-24", -999, "groceries")]
        r = engine.spend_between(rows, date(2030, 6, 17), date(2030, 6, 23))
        self.assertEqual((r["spent_cents"], r["count"]), (5000 - 1200 + 800, 3))

    def test_unusual_rule(self):
        nodes = {"discretionary": {"depth": 0, "parent_id": None, "typical_cents": 90000},
                 "fun": {"depth": 1, "parent_id": "discretionary", "typical_cents": 8000},
                 "fun.events": {"depth": 2, "parent_id": "fun", "typical_cents": 1500},
                 "rent": {"depth": 1, "parent_id": "bills", "typical_cents": 155000},
                 "dining": {"depth": 1, "parent_id": "discretionary", "typical_cents": 60000},
                 "dining.restaurants": {"depth": 2, "parent_id": "dining", "typical_cents": 40000}}
        rec = [{"kind": "bill", "merchant_key": "riverbend", "typical_cents": 155000}]

        def t(tid, cents, cat, key, d="2030-06-22", pend=0, ptid=None):
            return {"transaction_id": tid, "amount_cents": -cents, "category": cat, "merchant_key": key, "merchant": key.title(), "date": d,
                    "pending": pend, "pending_transaction_id": ptid, "confirmed": True}
        rows = [t("a", 155000, "rent", "riverbend"), t("b", 310000, "rent", "riverbend"), t("c", 4500, "fun.events", "cinema"),
                t("d", 6000, "fun.events", "arcade"), t("e", 4100, "dining.restaurants", "sushi"), t("f", 16000, "dining.restaurants", "steakhouse"),
                t("g", 3000, "fun.events", "old", d="2030-06-01"), t("h", 9000, "dining.restaurants", "steakhouse", d="2030-06-23", pend=1, ptid="pend-h")]
        rows += [t(f"cb{i}", 17000, "dining.restaurants", "costly", d=f"2030-0{3 + i}-10") for i in range(3)] + [t("cb_now", 18000, "dining.restaurants", "costly")]
        got = {u["id"]: u for u in engine.unusual_charges(rows, nodes, rec, "2030-06-20", self.D)}
        self.assertNotIn("a", got)
        self.assertEqual(got["b"]["why"], "big")
        self.assertNotIn("c", got)
        self.assertEqual((got["d"]["why"], got["d"]["category"], got["d"]["typical_cents"]), ("share", "fun", 8000))
        self.assertNotIn("e", got)
        self.assertEqual(got["f"]["why"], "big")
        self.assertNotIn("g", got)
        self.assertNotIn("h", got)
        self.assertNotIn("cb_now", got)
        self.assertEqual(engine.unusual_charges([t("p", 20000, "dining", "x", ptid="first")], nodes, [], "2030-06-01", self.D)[0]["event_id"], "first")


if __name__ == "__main__":
    unittest.main()
