"""Faults that users of other money apps report, checked here. With MONEYHUB_TEST_NATIVE_BIN set, also on the shipped
program's screens, in Chromium and WebKit; RIVALS_SHOTS=FOLDER keeps pictures of them."""
from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from moneyhub_oss import connections
from tests.test_browser_ux import _available, sync_playwright
from tests.test_spending_totals import NATIVE, SpendingCase

DATA = Path(__file__).resolve().parent / "data"


class SameAccountTwice(unittest.TestCase):
    def test_finds_an_account_that_came_in_twice(self):
        for case in json.loads((DATA / "same-accounts.json").read_text()):
            with self.subTest(case["what"]):
                got = connections.same_accounts(case["accounts"], case["items"])
                self.assertEqual([s["account_ids"] for s in got], case["same"])


@unittest.skipUnless(NATIVE, "needs the shipped program")
class Screens(SpendingCase):
    def in_each_browser(self, look):
        names = [name for name in ("chromium", "webkit") if _available(name)]  # asked first: it starts Playwright itself
        if not names:
            self.skipTest("no browser")
        self.app.month()  # starts the program
        for name in names:
            with self.subTest(name), sync_playwright() as pw:
                page = getattr(pw, name).launch().new_page(viewport={"width": 390, "height": 844})
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                look(name, page)
                self.assertEqual(errors, [])
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

    def shot(self, page, name):
        if os.environ.get("RIVALS_SHOTS"):
            page.screenshot(path=os.path.join(os.environ["RIVALS_SHOTS"], name + ".png"))

    def test_the_accounts_screen_names_two_accounts_that_may_be_one(self):
        app = self.app
        app.bank("UPDATE accounts SET mask='0420'")
        app.bank("INSERT INTO items(item_id, env, token_item, institution_name) VALUES('i2','simplefin','x','Bank One')")
        app.bank("INSERT INTO accounts(account_id, item_id, name, updated_at) VALUES('again','i2','Daily (0420)','2030-06-15T12:00:00Z')")
        app.bank("INSERT INTO balances(account_id, fetched_at, current_cents, currency) VALUES('again','2030-06-15T12:00:00Z',300000,'USD')")
        app.api("PUT", "/api/account-classifications/again", {"type": "depository", "subtype": "checking"})
        self.assertEqual([sorted(s["account_ids"]) for s in app.api("GET", "/api/accounts")["same_accounts"]], [["again", "chk"]])

        def look(name, page):
            page.goto(app.base + "/#/networth?at=accounts")
            said = page.inner_text("[data-k=same-account]")
            self.assertRegex(said, r"^Two accounts ending in 0420 may be the same one: “.+” and “.+”\. Both are counted\.$")
            page.locator("[data-k=same-account]").scroll_into_view_if_needed()
            self.shot(page, f"same-account-{name}")
        self.in_each_browser(look)

    def test_a_coupon_part_is_offered_and_saved(self):
        app = self.app
        app.charge("2030-06-10", -10000, "Corner Mart", "groceries", tid="mart")

        def look(name, page):
            page.goto(app.base + "/#/transactions")
            page.click("[data-sheet=txn][data-id=mart]")
            page.click("[data-act=t-split]")
            page.click("[data-split-choice=amount]")
            amounts = page.locator("#split-form input[name=amt]")
            amounts.nth(0).fill("100")
            amounts.nth(1).fill("20")
            page.click("[data-split-add]")
            self.assertEqual(amounts.nth(2).input_value(), "-20.00")
            self.assertEqual((page.inner_text("#split-left"), page.is_visible("[data-minus]")), ("adds up", True))
            self.assertEqual(amounts.nth(2).get_attribute("inputmode") or "", "", "iPhone's decimal keys have no minus")
            self.shot(page, f"split-{name}")
            page.click("#split-form button[type=submit]")
            page.wait_for_selector("#split-form", state="detached")
            got = {t["id"]: t["amount_cents"] for t in app.api("GET", "/api/transactions")["items"]}
            self.assertEqual(got, {"mart~1": -10000, "mart~2": -2000, "mart~3": 2000})
            self.assertEqual(app.month(), (10000, 0))
            app.api("POST", "/api/feedback", {"target": "txn", "id": "mart", "action": "unsplit"})
        self.in_each_browser(look)

    def test_a_sign_in_proxy_that_answers_is_not_called_offline(self):
        proxy = Proxy(self.app)
        self.addCleanup(proxy.close)

        def look(name, page):
            page.set_default_timeout(10000)
            for way in ("elsewhere", "page", "401"):
                with self.subTest(way):
                    proxy.way = None
                    page.goto(proxy.base + "/#/recurring?view=list")
                    page.reload()
                    page.get_by_role("button", name="Add a bill").first.click()
                    page.fill('#bill-form [name="label"]', "Water")
                    page.fill('#bill-form [name="amount"]', "20")
                    page.fill('#bill-form [name="next_date"]', "2030-07-03")
                    proxy.way = way
                    page.click('#bill-form [type="submit"]')
                    said = page.locator("#bill-form [role=alert]:not([hidden])").filter(has_text="A sign-in page answered instead of Plainbook. Reload to sign in again.")
                    try:
                        said.wait_for(timeout=8000)
                    except Exception:
                        self.fail(f"{name}, {way}: the form says {page.inner_text('body')[-700:]!r}")
                    page.keyboard.press("Escape")
                    page.evaluate("location.hash = '#/transactions'")
                    page.get_by_role("alert").filter(has_text="A sign-in page answered instead of Plainbook. Reload to sign in again.").wait_for(timeout=8000)
                    self.assertNotIn("offline", page.inner_text("body").lower())
                    self.shot(page, f"proxy-{way}-{name}")
                    proxy.way = None
                    page.click("#view [data-act=reload-page]")
                    page.locator("#view [data-act=reload-page]").wait_for(state="detached")
                    page.locator("#view .band-title").first.wait_for()
                    for way in ("502", "503", "429"):  # a server that restarts or is busy: an ordinary error, with Try again
                        proxy.way = way
                        page.evaluate("way => location.hash = '#/transactions?q=' + way", way)
                        page.get_by_role("alert").filter(has_text="HTTP " + way).wait_for(timeout=8000)
                    self.assertNotIn("sign-in page", page.inner_text("body"))
                    proxy.way = "down"
                    page.evaluate("location.hash = '#/recurring'")
                    page.get_by_role("alert").filter(has_text="You're offline").wait_for(timeout=8000)
                    proxy.way = None
        self.in_each_browser(look)

    def test_the_app_fits_when_the_phone_lies_down(self):
        self.app.month()
        self.assertNotIn("orientation", json.loads((DATA.parents[1] / "moneyhub_oss/static/manifest.webmanifest").read_text()))

        def look(name, page):
            for size in ({"width": 844, "height": 390}, {"width": 1180, "height": 820}):
                page.set_viewport_size(size)
                for tab in ("dashboard", "transactions", "spending", "recurring", "networth"):
                    page.goto(self.app.base + "/#/" + tab)
                    page.locator("#view .card, #view .empty").first.wait_for()
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), size["width"], (tab, size))
                    self.shot(page, f"wide-{size['width']}-{tab}-{name}")
            page.set_viewport_size({"width": 390, "height": 844})
            for _ in range(80):  # charts redraw on the way back
                if page.evaluate("document.documentElement.scrollWidth") <= 390:
                    break
                page.wait_for_timeout(100)
        self.in_each_browser(look)


class Proxy:
    """A sign-in proxy in front of the app. `way` says how it answers when its own session has run out."""
    def __init__(self, app):
        self.way, outer = None, self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if outer.way == "down" and self.path.startswith("/api/"):
                    return self.connection.close()
                if outer.way and outer.way != "down":
                    page = b"<!doctype html><title>Sign in</title>Sign in"
                    self.send_response({"elsewhere": 302, "page": 200}.get(outer.way) or int(outer.way))
                    if outer.way == "elsewhere":
                        self.send_header("Location", f"http://localhost:{self.server.server_port}/sign-in")
                    self.send_header("Content-Type", "text/html")
                else:
                    keep = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "accept-encoding", "content-length", "origin", "referer")}
                    if self.headers.get("Origin"):
                        keep["Origin"] = app.base
                    try:
                        res = urllib.request.urlopen(urllib.request.Request(app.base + self.path, data=body or None, headers=keep, method=self.command))
                    except urllib.error.HTTPError as error:
                        res = error
                    page = res.read()
                    self.send_response(res.status)
                    for k, v in res.headers.items():
                        if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                            self.send_header(k, v)
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                if self.command != "HEAD":
                    try:
                        self.wfile.write(page)
                    except BrokenPipeError:
                        pass  # the page was reloaded meanwhile
            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = do_HEAD = answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

