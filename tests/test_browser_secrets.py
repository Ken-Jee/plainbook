"""Secrets kept in the app, in a real browser: the first-run password with its setup code, and a copy of the bank
key saved as a recovery code then brought back on a fresh sync helper. Synthetic data only.
Set MONEYHUB_SHOTS=<folder> to save screenshots at 390x844 in light and dark."""
from __future__ import annotations

import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from moneyhub_oss import auth
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from moneyhub_oss.sources import pairing, setup
from tests.test_browser_ux import _Server, _available, sync_playwright

SHOTS = os.environ.get("MONEYHUB_SHOTS")
CODE_RE = re.compile(r"^(?:[2-9A-HJ-NP-Z]{4}-){6}[2-9A-HJ-NP-Z]{4}$")


def shoot(page, name, scheme):
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(Path(SHOTS) / f"secrets-{name}-{scheme}.png"))


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FirstRunUI(unittest.TestCase):
    """A fresh server with no password in its settings."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        cfg = Config(bank_db=Path(self.tmp.name) / "bank.sqlite", data_dir=self.data, pin=None, password=None,
                     password_hash=None, no_auth=False, bind="127.0.0.1", port=0).validate()
        self.srv = make_server(cfg)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://localhost:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.srv.app.hub.close()
        self.tmp.cleanup()

    def test_the_first_visit_creates_the_password_with_the_setup_code(self):
        code = auth.make_setup_code(self.data)
        with sync_playwright() as p:
            for scheme in ("dark", "light"):  # dark first: the light pass creates the password
                b = p.chromium.launch(headless=True)
                page = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True,
                                     has_touch=True, color_scheme=scheme).new_page()
                page.goto(self.base + "/"); page.wait_for_selector("#first-run")
                self.assertIn("Create a password", page.inner_text("#first-run"))
                self.assertIn("plainbook setup-code", page.inner_text("#first-run"))
                shoot(page, "first-run", scheme)
                if scheme == "dark":
                    b.close()
                    continue
                page.fill("#fr-code", "2222-2222-2222"); page.fill("#fr-pw", "synthetic first password")
                page.click("#first-run [type=submit]")
                page.wait_for_function("() => document.querySelector('#login-err').textContent.length > 0")
                self.assertEqual(page.inner_text("#login-err"), "That setup code isn't right. Check your server's log.")
                page.fill("#fr-code", code.lower()); page.click("#first-run [type=submit]")
                page.wait_for_selector("#tabs", state="visible", timeout=15000)
                page.wait_for_function("() => !document.querySelector('#first-run')")
                b.close()
        self.assertEqual(self.srv.app.auth_mode, "password")


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BankKeyCopyUI(_Server):
    """A recovery code made in the page, locked by the real sync helper, then used on a fresh helper whose bank key
    is gone (a reinstall that kept the data)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cfg = cls.srv.app.hub.cfg
        cls.keys = Path(cls.tmp.name) / "keys"
        own = {"MONEYHUB_BANK_KEY_FILE": str(cls.keys / "bank.key"), "MONEYHUB_SYNC_STATE_DIR": str(cls.keys),
               "MONEYHUB_HELPER_DIR": str(Path(cls.tmp.name) / "helper"), "MONEYHUB_DATA_DIR": str(cfg.data_dir)}
        cls.env = mock.patch.dict(os.environ, own)
        cls.env.start()
        cls.cfg, cls.stop = cfg, threading.Event()
        cls.helper = [cls.start_helper()]
        st = setup.open_store(cfg.bank_db)
        try:  # a source saved in the app: the bank data now needs this bank key
            setup.save(st, cls.helper[0].cipher, "plaid", "plaid", {"client_id": "0" * 24, "secret": "synthetic", "env": "sandbox"})
        finally:
            st.close()

        def run():
            while not cls.stop.wait(0.3):
                cls.helper[0].tick()
        threading.Thread(target=run, daemon=True).start()

    @classmethod
    def start_helper(cls):
        helper = setup.Helper(cls.cfg)
        deadline = time.monotonic() + 30
        while not (Path(cls.tmp.name) / "helper" / "helper.json").exists():
            assert time.monotonic() < deadline, "the sync helper did not start"
            time.sleep(0.2)
        return helper

    @classmethod
    def tearDownClass(cls):
        cls.stop.set()
        cls.env.stop()
        super().tearDownClass()

    def test_save_a_recovery_code_then_bring_the_key_back_after_a_reinstall(self):
        key_file = self.keys / "bank.key"
        key = key_file.read_text()
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            ctx.grant_permissions(["clipboard-read", "clipboard-write"])
            page.goto(self.base + "/#/connections"); page.wait_for_selector(".card.bank-key")
            self.assertIn("Save a copy of your bank key", page.inner_text(".card.bank-key"))
            page.click(".card.bank-key"); page.wait_for_selector("#bk-code")
            self.assertNotIn("Face ID", page.inner_text("#sheet-root"), "Face ID only signs in")
            shoot(page, "save-copy", "light")
            self.dark(p, "save-copy", "#bk-code")
            page.click("#bk-code"); page.wait_for_selector("#bk-code-out", timeout=30000)
            code = page.input_value("#bk-code-out")
            self.assertRegex(code, CODE_RE)
            shoot(page, "recovery-code", "light")
            page.click("#bk-copy")
            self.assertEqual(page.evaluate("navigator.clipboard.readText()"), code)
            self.assertTrue(page.is_disabled("#bk-done"), "nothing is sent until the owner says they kept it")
            self.assertIsNone(self.helper[0].code_at(), "the code isn't sent before the tick")
            page.fill("#bk-proof", "2222-2222-2222"); page.check("#bk-kept"); page.click("#bk-done")
            page.wait_for_selector(".sheet-notice:has-text(\"That pairing code isn't right\")", timeout=30000)
            self.assertIsNone(self.helper[0].code_at())
            self.helper[0].tries = []
            page.fill("#bk-proof", pairing.make_code()); page.click("#bk-done")
            page.wait_for_function("() => !document.querySelector('.card.bank-key')", timeout=30000)
            for path in Path(self.tmp.name).rglob("*"):
                if path.is_file():
                    raw = path.read_bytes()
                    self.assertNotIn(code.replace("-", "").encode(), raw, path)
                    self.assertNotIn(code.encode(), raw, path)

            key_file.unlink()  # a reinstall that lost the bank-key volume
            self.helper[0] = self.start_helper()
            self.assertTrue(self.helper[0].restoring)
            page.goto(self.base + "/#/more"); page.goto(self.base + "/#/connections")
            page.wait_for_selector(".card.bank-key.restore", timeout=15000)
            self.assertIn("Bring back your bank key", page.inner_text(".card.bank-key"))
            page.click(".card.bank-key"); page.wait_for_selector("#rk-code")
            shoot(page, "restore", "light")
            self.dark(p, "restore", "#rk-code")
            wrong = "-".join(["2222"] * 7)
            page.fill("#rk-code", wrong); page.click("#rk-form [type=submit]")
            page.wait_for_selector(".sheet-notice:has-text(\"That code didn't open your bank key\")", timeout=30000)
            self.assertFalse(key_file.exists())
            (self.keys / pairing.FILE).unlink()  # the helper's own folder was lost too: it needs the pairing code
            page.fill("#rk-code", code.lower()); page.click("#rk-form [type=submit]")
            page.wait_for_selector("#rk-pair", state="visible", timeout=30000)
            self.assertFalse(key_file.exists())
            self.helper[0].tries = []
            page.fill("#rk-pair", pairing.make_code()); page.click("#rk-form [type=submit]")
            fp = setup.crypto.TokenCipher.fingerprint(key.strip())
            page.wait_for_selector(f"#toast.show:has-text('Your bank key is back: fingerprint {fp}')", timeout=30000)
            self.assertEqual(key_file.read_text(), key)
            page.wait_for_function("() => !document.querySelector('.card.bank-key.restore')", timeout=15000)
            self.assertEqual(errors, [])
            b.close()

    def dark(self, p, name, wait):
        """The same sheet in dark mode, for the screenshots."""
        if not SHOTS:
            return
        b, ctx, page, errors = self.page(p, scheme="dark")
        page.goto(self.base + "/#/connections"); page.wait_for_selector(".card.bank-key")
        page.click(".card.bank-key"); page.wait_for_selector(wait)
        shoot(page, name, "dark")
        b.close()


def load_tests(loader, standard, pattern):
    suite = unittest.TestSuite()
    for cls in (FirstRunUI, BankKeyCopyUI):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    return suite


if __name__ == "__main__":
    unittest.main()
