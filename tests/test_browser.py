from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture, notify
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from tests.test_browser_ux import NOTICE

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


def _launch(p):
    if os.environ.get("MONEYHUB_SMOKE_ENGINE") == "webkit":
        exe = os.environ.get("MONEYHUB_WEBKIT_EXEC")
        return p.webkit.launch(executable_path=exe) if exe else p.webkit.launch()
    return p.chromium.launch(headless=True)


def _browser_available() -> bool:
    if sync_playwright is None:
        return False
    try:
        with sync_playwright() as p:
            b = _launch(p)
            b.close()
        return True
    except Exception:
        return False


@unittest.skipUnless(_browser_available(), "Playwright Chromium not available")
class MobileSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        c = fixture.build(root / "money.sqlite", date.today())
        cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", pin="1234", no_auth=False, bind="127.0.0.1", port=0, bank_source="demo")
        cls.srv = make_server(cfg)
        fixture.seed_hub(cls.srv.app.hub, c["payday_anchor"])
        cls.data_dir = root / "hub"
        cls.push_key = "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8"
        notify.write_public_key(cls.data_dir, cls.push_key)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close(); cls.srv.app.hub.close(); cls.tmp.cleanup()

    def test_tabs_sheets_and_no_errors(self):
        errors = []
        with sync_playwright() as p:
            b = _launch(p)
            ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text and "interactive-widget" not in m.text else None)
            page.goto(self.base + "/#/dashboard")
            page.wait_for_selector("#pin")
            page.fill("#pin", "0000"); page.click("button[type=submit]")
            page.wait_for_selector("#login-err:has-text('Wrong PIN')")
            page.fill("#pin", "1234"); page.click("button[type=submit]")
            page.wait_for_selector(".db-hero")
            self.assertIn("safe to spend", page.inner_text("[data-card=safe]").lower())
            for tab, sel in (("transactions", ".row[data-sheet=txn]"), ("spending", ".sp-ring svg"), ("recurring", ".coming"), ("more", ".more-menu")):
                page.click(f".tabs a[data-tab={tab}]")
                page.wait_for_selector(sel)
                self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"), f"{tab} overflows")
            page.click(".tabs a[data-tab=transactions]"); page.click(".row[data-sheet=txn]")
            page.wait_for_selector(".sheet.txn-detail")
            page.keyboard.press("Escape")
            page.wait_for_selector(".sheet", state="detached")
            page.fill("#q", "streamflix")
            page.wait_for_url("**q=streamflix**")
            page.wait_for_selector(".row[data-sheet=txn]:has-text('Streamflix')")
            page.click(".tabs a[data-tab=spending]"); page.wait_for_selector(".sp-summary"); page.click(".sp-head [role=tab]:has-text('Plan')"); page.click(".btn[data-act=adopt]")
            page.wait_for_selector(".plan-row")
            page.click(".tabs a[data-tab=dashboard]")
            month = page.request.get(self.base + "/api/home").json()["month"]
            self.assertTrue(month["has_plan"])
            plan_status = "left in plan" if month["left_cents"] >= 0 else "over plan"
            page.wait_for_selector(f".db-more .row:has-text('{plan_status}')")
            page.click(".tabs a[data-tab=spending]"); page.wait_for_selector(".sp-tiles")
            page.click(".sp-chips .chip[data-period=month]"); page.wait_for_selector(".sp-chips .chip[data-period=month][aria-pressed=true]")
            page.locator(".sp-tile:not(.on)").last.click(); page.wait_for_url("**at=**"); page.wait_for_selector(".sp-row.cat[href*='month=']")
            page.locator(".sp-row.cat").first.click(); page.wait_for_url("**#/category?id=**month=**"); page.wait_for_selector(".catrows .row.tx")
            page.click("details.disc > summary:has-text('Per month')"); page.wait_for_selector(".mhc-k-bars .mhc-bar")
            page.click("details.disc > summary:has-text('Top merchants')")
            page.click("details[open] .row[data-href*='merchant?key=']"); page.wait_for_url("**#/merchant?key=**"); page.wait_for_selector(".mhc-k-bars .mhc-bar")
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"), "merchant page overflows")
            page.goto(self.base + "/#/checks"); page.wait_for_selector(".qcard .qbtns .btn.primary")
            n0 = self.srv.app.hub.handle("GET", "/api/checks", {}, None)[1]["count"]; first = page.get_attribute(".qcard", "data-check")
            page.click(".qcard .qbtns .btn.primary"); page.wait_for_selector("#toast.show .toast-undo")
            self.assertEqual(self.srv.app.hub.handle("GET", "/api/checks", {}, None)[1]["count"], n0 - 1)
            page.wait_for_function("(k) => document.querySelector('.qcard') && document.querySelector('.qcard').dataset.check !== k", arg=first)
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
            page.click("#asof"); page.click(".sheet [data-k=sync-status][open] [data-act=resync]"); page.wait_for_selector("#asof.busy")
            self.assertIn("sync requested", page.inner_text("#asof"))
            page.click(".tabs a[data-tab=transactions]"); page.wait_for_selector("#q")
            page.fill("#q", "taco"); page.click(".tabs a[data-tab=recurring]")
            page.wait_for_timeout(600)
            self.assertTrue(page.url.endswith("#/recurring"), page.url)
            self.assertTrue(page.evaluate("!!document.querySelector('link[rel=manifest]') && !!navigator.serviceWorker"))
            page.click(".tabs a[data-tab=dashboard]"); page.wait_for_selector(".hero")
            page.click(".tabs a[data-tab=more]"); page.click(".more-menu [data-k=net-worth]"); page.wait_for_selector(".nw-hero")
            page.evaluate("navigator.serviceWorker.ready.then(() => true)")
            saved = page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('mh-last-'))")
            self.assertEqual(saved, [], "financial screens must not persist in local storage")
            other = ctx.new_page()
            other.goto(self.base + "/#/dashboard")
            other.wait_for_selector(".db-hero")
            page.click("#asof"); page.wait_for_selector(".sheet [data-act=logout]")
            page.click(".sheet [data-act=logout]")
            page.wait_for_selector("#pin")
            other.wait_for_selector("#pin")
            self.assertNotIn("Safe to spend", other.inner_text("body"))
            other.close()
            left = page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('mh-last-') || k === 'mh-meta')")
            self.assertEqual(left, [])
            # Old versions kept pages and an unexpired sign-in flag even after server expiry.
            page.evaluate("""() => {
              localStorage.setItem("mh-signed-in", "true");
              history.replaceState(null, "", "#/dashboard");
              localStorage.setItem("mh-last-dashboard", JSON.stringify({at: "2030-01-01", html: "Safe to spend $1"}));
            }""")
            ctx.set_offline(True)
            page.reload()
            page.wait_for_selector("#pin, .empty", timeout=10000)
            text = page.inner_text("body")
            self.assertIsNone(page.evaluate("localStorage.getItem('mh-last-dashboard')"))
            self.assertNotIn("$", text)
            self.assertNotIn("Safe to spend", text)
            ctx.set_offline(False)
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_push_subscribe_flow_with_a_mocked_push_manager(self):
        from moneyhub_oss import webpush
        errors = []
        hub = self.srv.app.hub
        with sync_playwright() as p:
            b = _launch(p)
            ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
            ctx.add_init_script((Path(__file__).resolve().parent / "js" / "push_mock.js").read_text())
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text and "interactive-widget" not in m.text else None)
            page.goto(self.base + "/#/dashboard")
            page.wait_for_selector("#pin")
            page.fill("#pin", "1234"); page.click("button[type=submit]")
            page.wait_for_selector(".hero")
            page.click("#asof"); page.click(".sheet [data-sheet=alerts]"); page.wait_for_selector(".sheet [data-act=push-on]")
            self.assertIn(f"Up to {notify.CAP_PER_DAY} alerts a day", page.inner_text(".sheet"))
            page.click(".sheet [data-act=push-on]")
            page.wait_for_selector(".sheet [data-act=push-test]")
            self.assertEqual(page.evaluate("window.__askedPermission"), 1)
            opts = page.evaluate("window.__pushOpts")
            self.assertTrue(opts["userVisibleOnly"])
            self.assertEqual(bytes(opts["key"]), webpush.b64u_dec(self.push_key))
            st = hub.handle("GET", "/api/push", {}, None)[1]
            self.assertEqual([d["service"] for d in st["devices"]], ["web.push.apple.com"])
            self.assertEqual(st["devices"][0]["device"], "Browser")
            for k in ("bill", "unusual", "recap"):
                self.assertTrue(page.is_checked(f".sheet [data-alert-kind={k}]"))
            self.assertTrue(page.is_checked(".sheet [data-push-pref=amounts]"))
            page.click(".sheet label[for=alert-recap]")
            page.click("#alert-settings button[type=submit]")
            page.wait_for_selector("#alert-settings [role=status]:has-text('Notifications & alerts saved')")
            self.assertFalse(hub.handle("GET", "/api/push", {}, None)[1]["prefs"]["recap"])
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
            page.click(".sheet [data-act=push-test]")
            page.wait_for_function("(n) => [...document.querySelectorAll(n)].some((e) => e.textContent.startsWith('Test requested'))", arg=NOTICE)
            self.assertTrue((self.data_dir / notify.MARKER).exists())
            (self.data_dir / notify.MARKER).unlink()
            page.click(".sheet [data-act=push-off]")
            page.wait_for_selector(".sheet [data-act=push-on]")
            self.assertEqual(hub.handle("GET", "/api/push", {}, None)[1]["devices"], [])
            page.keyboard.press("Escape")
            page.goto(self.base + "/#/dashboard?sheet=how-safe"); page.wait_for_selector(".sheet .kv")
            self.assertIn("How safe to spend is figured", page.inner_text(".sheet"))
            page.keyboard.press("Escape")
            tid = hub.handle("GET", "/api/transactions", {"limit": "1"}, None)[1]["items"][0]
            page.goto(self.base + f"/#/transactions?merchant={tid['merchant_key'].replace(' ', '%20')}&txn={tid['id']}")
            page.wait_for_selector(".sheet.txn-detail")
            page.keyboard.press("Escape")
            page.goto(self.base + "/#/transactions?from=2000-01-01&to=2100-01-01"); page.wait_for_selector(".chip.on[data-toggle=dates]")
            self.assertIn("spent", page.inner_text("#view"))
            page.evaluate("navigator.serviceWorker.dispatchEvent(new MessageEvent('message', {data: {type: 'open', url: '#/checks'}}))")
            page.wait_for_url("**#/checks")
            ctx.close(); b.close()
        hub.handle("PUT", "/api/push/prefs", {}, {"recap": True})
        self.assertEqual(errors, [])


    def test_alert_history_reads_old_budget_titles_and_new_plan_titles(self):
        import json
        status = self.srv.app.hub.handle("GET", "/api/push", {}, None)[1]
        status["delivered"] = [{"title": title, "sent_at": "2030-06-14T12:00:00Z", "url": "#/plan"} for title in
                               ("Plan limit reached", "Plan nearing its limit", "Budget limit reached", "Budget nearing its limit")]
        errors = []
        with sync_playwright() as p:
            b = _launch(p)
            ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
            ctx.add_init_script((Path(__file__).resolve().parent / "js" / "push_mock.js").read_text())
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/api/push", lambda route: route.fulfill(json=status) if route.request.method == "GET" else route.continue_())
            page.goto(self.base + "/#/dashboard")
            page.wait_for_selector("#pin")
            page.fill("#pin", "1234"); page.click("button[type=submit]")
            page.wait_for_selector(".hero")
            page.click("#asof"); page.click(".sheet [data-sheet=alerts]"); page.wait_for_selector(".sheet .alert-history .list > *")
            rows = page.eval_on_selector_all(".sheet .alert-history .list > *", "els => els.map(e => [e.innerText, e.dataset.href])")
            self.assertEqual(len(rows), 4, rows)
            for (text, href), title in zip(rows, ("Plan limit reached", "Plan nearing its limit", "Budget limit reached", "Budget nearing its limit")):
                self.assertIn(title, text, "old rows keep their old titles")
                self.assertIn("Review plan", text)
                self.assertIn("plan limit.", text)
                self.assertNotIn("A money alert was delivered.", text, "every title is recognised")
                self.assertEqual(href, "#/plan")
            settings = page.inner_text("#alert-settings")
            self.assertIn("Plan limits", settings)
            self.assertNotIn("Budget", settings)
            ctx.close(); b.close()
        self.assertEqual(errors, [])

@unittest.skipUnless(_browser_available(), "Playwright Chromium not available")
class SignInForm(unittest.TestCase):
    def _sign_in(self, auth, secret):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c = fixture.build(root / "money.sqlite", date.today())
            cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", no_auth=False, bind="127.0.0.1", port=0,
                         bank_source="demo", **auth)
            srv = make_server(cfg)
            fixture.seed_hub(srv.app.hub, c["payday_anchor"])
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as p:
                    b = _launch(p)
                    page = b.new_page()
                    page.goto(f"http://127.0.0.1:{srv.server_address[1]}/#/dashboard")
                    page.wait_for_selector("#pin")
                    page.fill("#pin", secret)
                    page.click("button[type=submit]")
                    page.wait_for_selector(".db-hero", timeout=10000)
                    b.close()
            finally:
                srv.shutdown(); srv.server_close(); srv.app.hub.close()

    def test_password_signs_in(self):
        self._sign_in({"password": "pick-a-long-passphrase"}, "pick-a-long-passphrase")

    def test_word_pin_signs_in(self):
        self._sign_in({"pin": "demo"}, "demo")


if __name__ == "__main__":
    unittest.main()
