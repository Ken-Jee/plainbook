"""The saved copy of the bank key: locked by the sync helper under a recovery code only the owner holds, and brought
back on a fresh install. Synthetic keys and codes only. The attacks are the security reviews' (a process that can
write the data folder or relay the web's requests, but not the helper's own folder)."""
from __future__ import annotations

import base64
import io
import json
import os
import secrets
import sqlite3
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

from unittest import mock

from moneyhub_oss import source as ro
from moneyhub_oss.sources import crypto, keycopy, pairing, setup
from tests.test_setup import PLAID, Helper as HelperCase, SetupEndpoint

ALPHABET = keycopy.CODE_ALPHABET


def new_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(keycopy.CODE_LEN))
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Wrapping(unittest.TestCase):
    def test_a_copy_opens_only_with_its_code_and_fingerprint(self):
        key, fp, code = crypto.TokenCipher.generate_key(), "0123456789ab", keycopy.secret(new_code())
        blob = keycopy.wrap(key, code, fp)
        self.assertNotIn(key, blob)
        self.assertEqual(keycopy.unwrap(blob, code, fp), key)
        for args in ((keycopy.secret(new_code()), fp), (code, "ba9876543210")):
            self.assertIsNone(keycopy.unwrap(blob, *args))
        self.assertIsNone(keycopy.unwrap("{bad", code, fp))
        self.assertNotEqual(blob, keycopy.wrap(key, code, fp), "fresh salt and iv each time")

    def test_the_shared_vectors_open(self):
        cases = json.loads((Path(__file__).parent / "data" / "key-copy-vectors.json").read_text())["cases"]
        for case in cases:
            self.assertEqual(keycopy.unwrap(case["blob"], keycopy.secret(case["secret"]), case["fingerprint"]), case["key"])

    def test_recovery_codes_are_read_forgivingly_but_must_be_whole(self):
        code = new_code()
        self.assertEqual(keycopy.secret(code.lower().replace("-", " ")), code.replace("-", "").encode())
        for bad in ("", code[:-1], code + "A", code.replace(code[0], "1"), "Ａ" * 28):
            with self.assertRaises(keycopy.CopyError):
                keycopy.secret(bad)
        self.assertGreaterEqual(keycopy.CODE_LEN * 5, 128, "at least 128 bits")


class Copies(HelperCase):
    def key_file(self):
        return self.root / ".config" / "plainbook" / "bank.key"

    def copy(self, helper, code, **extra):
        return self.send_key(helper, "key-copy", {"secret": code, **extra})

    def restore(self, helper, code, **extra):
        return self.send_key(helper, "key-restore", {"secret": code, **extra})

    def send_key(self, helper, source, plain):
        rid = self.request(source, dict(plain), self.info())
        with redirect_stdout(io.StringIO()) as self.out:
            self.assertEqual(helper.tick(), [], "a bank key request is not a source to sync")
        return self.result(rid)

    def code_copy(self, helper, code):
        """The first recovery code, vouched for with the pairing code from the helper's log."""
        got = self.copy(helper, code, pairing=pairing.make_code())
        self.assertEqual(got["state"], "done", got)

    def connected(self):
        with redirect_stdout(io.StringIO()):
            helper = setup.Helper(self.cfg)
        self.assertEqual(self.send(helper, "plaid", dict(PLAID))["state"], "done")
        return helper

    def reinstall(self, state_too=False):
        """The bank-key volume is gone (and with `state_too`, the helper's own folder); the data is kept."""
        self.key_file().unlink()
        if state_too:
            (self.key_file().parent / pairing.FILE).unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()) as out:
            helper = setup.Helper(self.cfg)
        self.assertIn("STOP: the bank key is missing", out.getvalue())
        return helper

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.cfg.bank_db)
        try:
            with db:
                yield db
        finally:
            db.close()

    def opens(self, code) -> bool:
        """Whether `code` opens the copy in the bank data: what someone with bank.sqlite could do offline."""
        with self.db() as db:
            got = keycopy.row(db)
        return bool(got) and keycopy.unwrap(got["blob"], keycopy.secret(code), got["fingerprint"]) is not None

    def plant(self, key, code, fp=None):
        fp = fp or crypto.TokenCipher.fingerprint(key)
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO key_copies(id,kind,fingerprint,blob,created_at) VALUES('code','code',?,?,'x')",
                       (fp, keycopy.wrap(key, keycopy.secret(code), fp)))

    def test_a_recovery_code_copy_is_kept_locked_and_listed_without_secrets(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        self.assertIsInstance(self.info()["bank_key"]["code_at"], str)
        key = self.key_file().read_text().strip()
        raw = self.cfg.bank_db.read_bytes() + json.dumps(self.info()).encode()
        for path in self.key_file().parent.glob("*.json"):
            raw += path.read_bytes()
        for secret in (key, code, code.replace("-", "")):
            self.assertNotIn(secret.encode(), raw)
        reader = ro.connect_ro(self.cfg.bank_db)
        self.assertEqual([r[0] for r in reader.execute("SELECT id FROM key_copies")], ["code"])
        with self.assertRaises(sqlite3.DatabaseError, msg="the web's read-only view can't read the wrapped key"):
            reader.execute("SELECT blob FROM key_copies").fetchall()
        reader.close()

    def test_review_A_a_forged_code_copy_through_link_is_refused(self):
        """Anything that can write link/ can seal a request; without the pairing code it can't make a copy, whatever
        else it sends (an old build's passkey answer, a passkey copy, its own code as the current one)."""
        helper = self.connected()
        evil = new_code()
        forged = ({}, {"current": evil}, {"assertion": {}}, {"assertion": None}, {"kind": "passkey", "cred": b64(os.urandom(32)),
                  "salt": b64(os.urandom(32))}, {"pairing": "2222-2222-2222"})
        for extra in forged:
            helper.tries = []
            got = self.copy(helper, evil, **extra)
            self.assertEqual(got["state"], "failed", extra)
        self.assertIsNone(self.info()["bank_key"]["code_at"])
        self.assertFalse(self.opens(evil))
        owner = new_code()
        self.code_copy(helper, owner)
        for extra in forged:
            helper.tries = []
            self.assertEqual(self.copy(helper, evil, **extra)["state"], "failed", extra)
        self.assertFalse(self.opens(evil))
        restoring = self.reinstall()
        self.assertEqual(self.restore(restoring, owner)["state"], "done", "the owner's own code still works")

    def test_review_2_a_new_code_needs_the_current_one_or_the_pairing_code(self):
        helper = self.connected()
        old, new, newer, evil = new_code(), new_code(), new_code(), new_code()
        self.code_copy(helper, old)
        got = self.copy(helper, evil)
        self.assertEqual((got["state"], got["error"]), ("failed", pairing.NEEDED))
        self.assertEqual(self.copy(helper, evil, current=new_code())["error"], setup.NOT_CURRENT)
        helper.tries = []
        # Whether a code exists is the helper's own record, not the bank data: deleting or replacing the row there
        # doesn't let anyone in without the current code or the pairing code.
        with self.db() as db:
            db.execute("DELETE FROM key_copies")
        self.assertEqual(self.copy(helper, evil)["error"], pairing.NEEDED)
        self.assertEqual(self.copy(helper, evil, current=evil)["error"], setup.NOT_CURRENT)
        self.plant(self.key_file().read_text().strip(), evil)
        self.assertEqual(self.copy(helper, new_code(), current=evil)["error"], setup.NOT_CURRENT, "a planted row isn't current")
        helper.tries = []
        self.assertEqual(self.copy(helper, new, pairing=pairing.make_code())["state"], "done", "a lost code: the pairing code")
        self.assertEqual(self.copy(helper, newer, current=new)["state"], "done")
        self.assertEqual(self.copy(helper, new_code(), current=new)["error"], setup.NOT_CURRENT, "the old one is spent")
        restoring = self.reinstall()
        got = self.restore(restoring, new)
        self.assertEqual((got["state"], got["error"]), ("failed", setup.WRONG_SECRET))
        self.assertEqual(self.restore(restoring, newer)["state"], "done")

    def test_code_copy_and_restore_on_a_fresh_helper(self):
        helper = self.connected()
        before = (self.key_file().read_text(), setup.public_key(helper.key))
        code = new_code()
        self.code_copy(helper, code)
        restoring = self.reinstall()
        self.assertNotIn("pairing code", self.out.getvalue(), "with its record, the helper needs no pairing code")
        info = self.info()
        self.assertEqual(info["bank_key"]["missing"], True)
        self.assertIsInstance(info["bank_key"]["code_at"], str)
        self.assertNotIn("fingerprint", info["bank_key"])
        refused = self.send(restoring, "plaid", dict(PLAID, current=PLAID["secret"]))
        self.assertEqual(refused["error"], "the bank key is missing: bring back your saved copy first")
        self.assertEqual(self.restore(restoring, code)["state"], "done")
        fp = crypto.TokenCipher.fingerprint(before[0].strip())
        self.assertIn(f"fingerprint {fp}", self.out.getvalue(), "the log shows the fingerprint to compare")
        self.assertEqual(self.key_file().read_text(), before[0], "the same key, back where the helper looks")
        self.assertEqual(self.key_file().stat().st_mode & 0o777, 0o600)
        self.assertEqual((restoring.restoring, setup.public_key(restoring.key)), (False, before[1]))
        info = self.info()
        self.assertEqual((info["bank_key"]["fingerprint"], info["public_key"]), (fp, before[1]))
        self.assertEqual(setup.saved(self.cfg.bank_db, "plaid")["secret"], PLAID["secret"], "saved connections open again")
        self.assertEqual(self.copy(restoring, new_code(), current=code)["state"], "done", "the code is still current")

    def test_with_the_helper_folder_lost_too_a_restore_needs_the_pairing_code(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        restoring = self.reinstall(state_too=True)
        got = self.restore(restoring, code)
        self.assertEqual((got["state"], got["error"]), ("failed", pairing.NEEDED))
        self.assertFalse(self.key_file().exists())
        self.assertEqual(self.restore(restoring, code, pairing=pairing.make_code())["state"], "done")
        self.assertIsInstance(self.info()["bank_key"]["code_at"], str, "recorded again")

    def test_review_B_a_planted_key_is_never_adopted(self):
        for state_too in (False, True):
            with self.subTest(state_too=state_too):
                self.tearDown(); self.setUp()
                self.code_copy(self.connected(), new_code())
                restoring = self.reinstall(state_too)
                evil_key, evil_code = crypto.TokenCipher.generate_key(), new_code()
                self.plant(evil_key, evil_code)
                with self.db() as db:
                    db.execute("INSERT INTO source_settings(id,kind,secret,updated_at) VALUES('!a','x',?,'x')",
                               (crypto.TokenCipher(evil_key).encrypt("{}"),))
                got = self.restore(restoring, evil_code)
                self.assertEqual(got["state"], "failed")
                if state_too:
                    self.assertEqual(got["error"], pairing.NEEDED)
                self.assertFalse(self.key_file().exists())

    def test_there_is_no_passkey_copy_or_restore_path(self):
        """Face ID only signs in. An earlier build's passkey rows and pairing record are ignored, and the rows deleted."""
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        record = self.key_file().parent / pairing.FILE
        body = json.dumps({"v": 1, "credentials": [{"cred": "x"}], "copies": {"pk-00000000000000aa": "h"}})
        with self.db() as db:
            db.execute("INSERT INTO key_copies(id,kind,fingerprint,blob,created_at) VALUES('pk-00000000000000aa','passkey',"
                       "'0123456789ab','{}','x')")
        with redirect_stdout(io.StringIO()):
            helper = setup.Helper(self.cfg)
        with self.db() as db:
            self.assertEqual(db.execute("SELECT id, kind FROM key_copies").fetchall(), [("code", "code")])
        self.assertNotIn("paired", self.info()["bank_key"])
        self.assertNotIn("copies", self.info()["bank_key"])
        record.write_text(json.dumps({"body": body, "proof": pairing.proof(self.key_file().read_text().strip().encode(), body)}))
        self.assertEqual(self.copy(helper, new_code(), assertion={"cred": "x"})["error"], pairing.NEEDED,
                         "an old record's passkey vouches for nothing")
        restoring = self.reinstall()
        got = self.restore(restoring, b64(os.urandom(32)), copy="pk-00000000000000aa", assertion={})
        self.assertEqual(got["state"], "failed")
        self.assertFalse(self.key_file().exists())

    def test_only_a_copy_the_helper_made_is_listed_and_counts_as_saved(self):
        helper = self.connected()
        self.plant(self.key_file().read_text().strip(), new_code())
        helper.heartbeat()
        self.assertIsNone(self.info()["bank_key"]["code_at"], "a planted row isn't listed")

    def test_review_3_a_restore_that_fails_partway_can_be_tried_again(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        restoring = self.reinstall()
        with mock.patch.object(pairing, "store", side_effect=OSError(28, "No space left on device")):
            got = self.restore(restoring, code)
        self.assertEqual(got["state"], "failed")
        self.assertFalse(self.key_file().exists(), "the record goes first, so nothing is half done")
        rid = self.request("key-restore", {"secret": code})
        with mock.patch.object(crypto, "write_restored", side_effect=OSError(28, "No space left on device")), \
                redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as stop:
            restoring.tick()
        self.assertEqual(stop.exception.code, 3)
        self.assertIn("restarting", out.getvalue())
        self.assertFalse(self.key_file().exists())
        with redirect_stdout(io.StringIO()):
            restoring = setup.Helper(self.cfg)  # the restart
        self.assertEqual(self.restore(restoring, code)["state"], "done", "after the restart, the code alone works")

    def test_a_restored_key_that_wont_open_restarts_the_helper_without_counting_a_try(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        restoring = self.reinstall()
        self.request("key-restore", {"secret": code})
        with mock.patch.object(restoring, "_open_key", side_effect=RuntimeError("synthetic")), \
                redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            restoring.tick()
        self.assertIn("restarting", out.getvalue())
        self.assertEqual(restoring.tries, [])
        self.assertTrue(self.key_file().exists())

    def test_wrong_codes_are_refused_and_rate_limited(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        restoring = self.reinstall()
        got = self.copy(restoring, new_code())
        self.assertEqual(got["error"], "the bank key is missing: bring back your saved copy first")
        for _ in range(setup.RESTORE_TRIES - 1):
            self.assertEqual(self.restore(restoring, new_code())["error"], setup.WRONG_SECRET)
        got = self.restore(restoring, code)
        self.assertEqual((got["state"], got["error"]), ("failed", "Too many tries. Wait 15 minutes, then try again."),
                         "every failed bank key request counts, as in Rust")
        self.assertFalse(self.key_file().exists())
        restoring.tries = [t - setup.RESTORE_WINDOW_S for t in restoring.tries]
        self.assertEqual(self.restore(restoring, code)["state"], "done")

    def test_a_replayed_restore_is_refused(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        restoring = self.reinstall()
        info = self.info()
        blob = setup.seal(info["public_key"], json.dumps({"source": "key-restore", "nonce": info["nonce"], "secret": new_code()}))
        ids = [os.urandom(16).hex() for _ in range(2)]
        for rid in ids:
            (self.link / f"setup-{rid}.json").write_text(json.dumps({"id": rid, "source": "key-restore", "sealed": blob}))
        restoring.tick()
        self.assertIn(setup.STALE, [self.result(rid)["error"] for rid in ids])
        relabelled = setup.seal(info["public_key"], json.dumps({"source": "key-copy", "nonce": info["nonce"]}))
        rid = os.urandom(16).hex()
        (self.link / f"setup-{rid}.json").write_text(json.dumps({"id": rid, "source": "key-restore", "sealed": relabelled}))
        restoring.tick()
        self.assertEqual(self.result(rid)["error"], "the sealed keys are for another source")

    def test_a_copy_of_another_install_does_not_open(self):
        helper = self.connected()
        code = new_code()
        self.code_copy(helper, code)
        fp = crypto.TokenCipher.fingerprint(self.key_file().read_text().strip())
        restoring = self.reinstall()
        self.plant(crypto.TokenCipher.generate_key(), code, fp)  # some other install's key, with this key's fingerprint
        self.assertEqual(self.restore(restoring, code)["error"], setup.WRONG_SECRET)
        self.assertFalse(self.key_file().exists())

    def test_requests_that_dont_fit_the_state_are_refused(self):
        helper = self.connected()
        self.assertEqual(self.restore(helper, new_code())["error"], "the bank key is here already; nothing to bring back")
        self.assertEqual(self.copy(helper, "not-a-code")["state"], "failed")
        with self.db() as db:
            db.execute("DELETE FROM source_settings")
        self.key_file().unlink()
        (self.key_file().parent / pairing.FILE).unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()):
            fresh = setup.Helper(self.cfg)
        self.assertFalse(fresh.restoring)

    def test_with_no_connections_a_missing_key_is_simply_made_again(self):
        with redirect_stdout(io.StringIO()):
            setup.Helper(self.cfg)
            self.key_file().unlink()
            helper = setup.Helper(self.cfg)
        self.assertFalse(helper.restoring)
        self.assertTrue(self.key_file().exists())


class Relay(SetupEndpoint):
    def test_bank_key_requests_must_be_sealed_by_the_browser(self):
        st, out = self.post({"source": "key-copy", "plain": {"secret": new_code()}})
        self.assertEqual((st, out), (400, {"error": "your browser must lock this itself; open Plainbook over https"}))
        sealed = setup.seal(self.helper()["public_key"], json.dumps({"source": "key-restore"}))
        st, out = self.post({"source": "key-restore", "sealed": sealed})
        self.assertEqual((st, out["state"]), (202, "waiting"))
        self.assertEqual(json.loads((self.link / f"setup-{out['id']}.json").read_text())["sealed"], sealed)

    def test_the_saved_copy_and_a_missing_key_are_shown_from_the_heartbeat(self):
        self.beat(bank_key={"fingerprint": "0123456789ab", "docker": False, "code_at": "2030-06-15T00:00:00+00:00",
                            "copies": [{"id": "pk-0123456789abcdef"}], "paired": ["x"]})
        got = self.helper()["bank_key"]
        self.assertEqual(got["code_at"], "2030-06-15T00:00:00+00:00")
        self.assertTrue(got["saved"], "a copy the helper lists counts as saved")
        self.assertFalse({"copies", "paired"} & set(got))
        self.beat(bank_key={"missing": True, "docker": True, "code_at": "x" * 41})
        self.assertEqual(self.helper()["bank_key"], {"fingerprint": None, "missing": True, "saved": False,
                                                     "command": "docker compose exec sync plainbook bank-key --show",
                                                     "code_at": None})


def load_tests(loader, standard, pattern):
    """Only this module's own tests: the cases it builds on already run in test_setup."""
    suite = unittest.TestSuite()
    for cls in (Wrapping, Copies, Relay):
        suite.addTests(cls(name) for name in loader.getTestCaseNames(cls) if name in cls.__dict__)
    return suite


if __name__ == "__main__":
    unittest.main()
