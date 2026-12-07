from __future__ import annotations

import base64
import hashlib
import unittest

from moneyhub_oss.secretstore import EnvSecretStore
from moneyhub_oss.sources import crypto

KEY = base64.urlsafe_b64encode(hashlib.sha256(b"moneyhub-oss synthetic bank key").digest()).decode()


class TokenCipher(unittest.TestCase):
    def test_round_trip_and_prefix(self):
        c = crypto.TokenCipher(KEY)
        blob = c.encrypt("access-production-0f1e2d3c-4b5a-6978-8a9b-acbdcedf0123")
        self.assertTrue(blob.startswith(crypto.PREFIX))
        self.assertNotIn("access-production", blob)
        self.assertEqual(c.decrypt(blob), "access-production-0f1e2d3c-4b5a-6978-8a9b-acbdcedf0123")
        self.assertNotEqual(c.encrypt("x"), c.encrypt("x"))

    def test_a_key_is_generated_and_its_fingerprint_is_not_the_key(self):
        key = crypto.TokenCipher.generate_key()
        self.assertEqual(len(crypto.TokenCipher(key).decrypt(crypto.TokenCipher(key).encrypt("t"))), 1)
        fp = crypto.TokenCipher.fingerprint(key)
        self.assertEqual(len(fp), 12)
        self.assertNotIn(fp, key)

    def test_plaintext_and_other_keys_are_refused(self):
        c = crypto.TokenCipher(KEY)
        for bad in ("plaid-access-token-synthetic", "", "fernet:1:not-a-token", None, 7):
            with self.subTest(bad=bad), self.assertRaises(crypto.TokenError):
                c.decrypt(bad)
        other = crypto.TokenCipher(crypto.TokenCipher.generate_key())
        with self.assertRaises(crypto.TokenError) as cm:
            other.decrypt(c.encrypt("secret-value"))
        self.assertNotIn("secret-value", str(cm.exception))
        with self.assertRaises(crypto.TokenError):
            c.encrypt("")

    def test_a_bad_key_is_refused(self):
        for bad in ("short", "", 12, "!!!!"):
            with self.subTest(bad=bad), self.assertRaises(crypto.TokenError):
                crypto.TokenCipher(bad)

    def test_rewrap_changes_the_blob_not_the_value(self):
        c = crypto.TokenCipher(KEY)
        blob = c.encrypt("tok")
        self.assertNotEqual(c.rewrap(blob), blob)
        self.assertEqual(c.decrypt(c.rewrap(blob)), "tok")

    def test_from_secrets_needs_the_key_and_never_prints_it(self):
        with self.assertRaises(crypto.TokenKeyMissing) as cm:
            crypto.from_secrets(store=EnvSecretStore({}))
        self.assertIn(crypto.KEY_NAME, str(cm.exception))
        self.assertEqual(crypto.from_secrets(store=EnvSecretStore({crypto.KEY_NAME: KEY})).decrypt(
            crypto.TokenCipher(KEY).encrypt("t")), "t")

    def test_from_secrets_takes_the_file_form(self):
        import os
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bank-key"
            p.write_text(KEY + "\n")
            os.chmod(p, 0o600)
            store = EnvSecretStore({crypto.KEY_NAME + "_FILE": str(p)})
            self.assertEqual(crypto.from_secrets(store=store).decrypt(crypto.TokenCipher(KEY).encrypt("t")), "t")


if __name__ == "__main__":
    unittest.main()
