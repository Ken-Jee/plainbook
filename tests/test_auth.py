from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from moneyhub_oss import auth, hubdb
from moneyhub_oss.config import Config

PW = "correct horse battery"


class Passwords(unittest.TestCase):
    def test_hash_and_verify_round_trip(self):
        encoded = auth.hash_password(PW)
        self.assertTrue(encoded.startswith(f"scrypt${auth.SCRYPT_N}${auth.SCRYPT_R}${auth.SCRYPT_P}$"))
        self.assertNotIn(PW, encoded)
        self.assertTrue(auth.verify_password(PW, encoded))
        self.assertFalse(auth.verify_password(PW + "x", encoded))
        self.assertFalse(auth.verify_password("", encoded))
        self.assertFalse(auth.verify_password(PW, encoded[:-4] + "AAAA"))
        self.assertFalse(auth.verify_password(PW, None))

    def test_every_hash_gets_its_own_salt(self):
        a, b = auth.hash_password(PW), auth.hash_password(PW)
        self.assertNotEqual(a, b)
        self.assertTrue(auth.verify_password(PW, a) and auth.verify_password(PW, b))
        salt = b"\x00" * 16
        self.assertEqual(auth.hash_password(PW, salt=salt), auth.hash_password(PW, salt=salt))

    def test_a_malformed_verifier_is_refused_not_crashed(self):
        for bad in ("", "plain", "scrypt$16384$8$1$only-five", "scrypt$1$8$1$YQ==$YQ==",
                    "scrypt$16385$8$1$YQ==$YQ==", "scrypt$16384$0$1$YQ==$YQ==", "scrypt$x$8$1$YQ==$YQ==",
                    "scrypt$16384$8$1$!!!$YQ==", "bcrypt$16384$8$1$YQ==$YQ=="):
            with self.assertRaises(ValueError, msg=bad):
                auth.parse_verifier(bad)
            self.assertFalse(auth.verify_password(PW, bad), bad)

    def test_check_runs_even_when_no_verifier_is_set(self):
        self.assertFalse(auth.check(PW, None))

    def test_the_pin_goes_through_the_same_scrypt_verifier_as_a_password(self):
        encoded = auth.pin_digest("4242")
        self.assertTrue(encoded.startswith(f"scrypt${auth.SCRYPT_N}${auth.SCRYPT_R}${auth.SCRYPT_P}$"))
        self.assertNotIn("4242", encoded)
        self.assertTrue(auth.check_pin("4242", encoded))
        self.assertFalse(auth.check_pin("4243", encoded))
        self.assertFalse(auth.check_pin("4242", None))
        self.assertNotEqual(auth.pin_digest("4242"), auth.pin_digest("4242"), "every PIN gets its own salt")
        self.assertFalse(auth.check_pin("4242", hashlib.sha256(b"4242").hexdigest()),
                         "a plain digest of the PIN is not a verifier")


class Modes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self, **kw):
        base = dict(data_dir=self.data, pin=None, password=None, password_hash=None, no_auth=False)
        return Config(**{**base, **kw})

    def test_mode_follows_what_is_configured(self):
        self.assertEqual(auth.mode(self.cfg(no_auth=True)), "off")
        self.assertEqual(auth.mode(self.cfg(pin="4242")), "pin")
        self.assertEqual(auth.mode(self.cfg(password=PW)), "password")
        self.assertEqual(auth.mode(self.cfg(password_hash=auth.hash_password(PW))), "password")

    def test_a_configured_hash_wins_over_a_plaintext_password(self):
        stored = auth.hash_password("a different one")
        cfg = self.cfg(password=PW, password_hash=stored)
        encoded = auth.verifier(cfg)
        self.assertEqual(encoded, stored)
        self.assertTrue(auth.check("a different one", encoded))
        self.assertFalse(auth.check(PW, encoded))

    def test_a_plaintext_password_becomes_a_salted_verifier(self):
        cfg = self.cfg(password=PW)
        first, second = auth.verifier(cfg), auth.verifier(cfg)
        self.assertNotEqual(first, second)
        self.assertTrue(auth.check(PW, first))
        self.assertFalse(auth.check("nope", first))

    def test_password_short_and_bad_hash_are_refused_at_startup(self):
        with self.assertRaises(SystemExit):
            self.cfg(password="seven77").validate()
        with self.assertRaises(SystemExit):
            self.cfg(password_hash="nonsense").validate()
        self.assertTrue(self.cfg().validate(), "no password set: the first visit creates one")
        self.assertTrue(self.cfg(password=PW).validate())
        self.assertTrue(self.cfg(pin="4242").validate())
        self.assertTrue(self.cfg(no_auth=True).validate())


class Lockout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = hubdb.open_hub(self.root / "hub" / "hub.sqlite")
        self.clock = [1_000_000.0]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def lock(self) -> auth.Lockout:
        return auth.Lockout(self.conn, now=lambda: self.clock[0])

    def test_five_failures_lock_and_the_lock_expires(self):
        lock = self.lock()
        ip = "192.0.2.9"
        self.assertEqual(lock.retry_after(ip), 0)
        for _ in range(auth.LOCKOUT_LIMIT - 1):
            self.assertEqual(lock.fail(ip), 0)
        self.assertEqual(lock.retry_after(ip), 0)
        self.assertEqual(lock.fail(ip), int(auth.LOCKOUT_BASE_S))
        self.assertGreater(lock.retry_after(ip), 0)
        self.clock[0] += auth.LOCKOUT_BASE_S + 1
        self.assertEqual(lock.retry_after(ip), 0)

    def test_a_lock_saved_while_the_clock_was_a_year_ahead_does_not_keep_the_owner_out(self):
        lock = self.lock()
        self.clock[0] += 365 * 86400
        for _ in range(12):
            lock.fail("192.0.2.9")
        self.assertEqual(lock.retry_after("192.0.2.9"), int(auth.LOCKOUT_CAP_S))
        self.clock[0] -= 365 * 86400
        self.assertEqual(lock.retry_after("192.0.2.9"), 0)

    def test_the_delay_doubles_up_to_the_cap(self):
        lock = self.lock()
        ip = "192.0.2.10"
        waits = []
        for _ in range(auth.LOCKOUT_LIMIT + 6):
            self.clock[0] += auth.LOCKOUT_CAP_S + 1
            waits.append(lock.fail(ip))
        self.assertEqual(waits[auth.LOCKOUT_LIMIT - 1:], [int(auth.LOCKOUT_BASE_S), 60, 120, 240, 480,
                                                          int(auth.LOCKOUT_CAP_S), int(auth.LOCKOUT_CAP_S)])

    def test_a_quiet_hour_starts_the_count_again(self):
        lock = self.lock()
        ip = "192.0.2.11"
        for _ in range(auth.LOCKOUT_LIMIT - 1):
            lock.fail(ip)
        self.clock[0] += auth.LOCKOUT_RESET_S + 1
        self.assertEqual(lock.fail(ip), 0, "the old failures are forgotten after an hour")
        self.assertEqual(lock.retry_after(ip), 0)

    def test_success_clears_and_the_lock_survives_a_restart(self):
        lock = self.lock()
        ip = "192.0.2.12"
        for _ in range(auth.LOCKOUT_LIMIT):
            lock.fail(ip)
        self.assertGreater(self.lock().retry_after(ip), 0, "a fresh process reads the lock from the store")
        lock.clear(ip)
        self.assertEqual(lock.retry_after(ip), 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM login_attempts").fetchone()[0], 0)

    def test_addresses_are_counted_apart(self):
        lock = self.lock()
        for _ in range(auth.LOCKOUT_LIMIT):
            lock.fail("198.51.100.1")
        self.assertGreater(lock.retry_after("198.51.100.1"), 0)
        self.assertEqual(lock.retry_after("198.51.100.2"), 0)


if __name__ == "__main__":
    unittest.main()
