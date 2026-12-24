"""Every main task from the keyboard alone, and what a screen reader is told on the way."""
from __future__ import annotations

import unittest

from moneyhub_oss import hubdb
from tests.test_browser_ux import AS_OF, _Server, _available, sync_playwright

SCREENS = ["#/dashboard", "#/spending?period=month", "#/spending?period=year", "#/spending?view=plan", "#/spending?tab=folders", "#/recurring", "#/recurring?view=list",
           "#/recurring?view=subs", "#/recurring?view=all", "#/recurring?view=paychecks", "#/transactions", "#/category?id=dining", "#/merchant?key=streamflix",
           "#/account?id=acc_chk_synthetic", "#/more", "#/networth", "#/checks", "#/categories", "#/receipts", "#/connections", "#/folder?id=pets"]
TASKS = "[data-act],[data-sheet],[data-href],[data-nav],[data-pick]"
CONTROLS = "a[href],button,input,select,textarea,summary,label,[tabindex='0']"
# Visible things that act on a tap but give the keyboard nothing to land on, unless a link inside goes to the same place.
STRANDED = """([tasks, controls]) => [...document.querySelectorAll('#view, #sheet-root .sheet')].flatMap((root) => [...root.querySelectorAll(tasks)])
  .filter((e) => e.getClientRects().length && !e.matches(controls + ',[tabindex]')
    && ![...e.querySelectorAll(controls)].some((x) => x.getAttribute('role') === 'button' || x.getAttribute('role') === 'link' || (e.dataset.href && x.getAttribute('href') === e.dataset.href)))
  .map((e) => `${e.tagName}.${e.className} ${e.textContent.trim().replace(/\\s+/g, ' ').slice(0, 40)}`)"""
HERE = """() => { const e = document.activeElement, r = e.closest('[data-id]');
  return { title: e.classList.contains('band-title') ? e.textContent.trim() : null, id: r && r.dataset.id, inSheet: !!e.closest('.sheet') }; }"""
ROW_AT = "(list) => [...document.querySelectorAll(list + ' .row')].indexOf(document.activeElement)"


class _Keyboard:
    engine = "chromium"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for i in range(130):  # more than two pages of receipts; the ten bought this month are the oldest rows
            cls.hub.hub.execute("INSERT INTO receipts(status, source, store, purchased_at, total_cents, created_at, updated_at, item_count) VALUES (?,?,?,?,?,?,?,0)",
                                ("asked" if i in (3, 4) else "needs_look" if i == 10 else "unmatched", "upload", f"Made-up Store {i}",
                                 f"{AS_OF[:7]}-02" if i < 10 else "2030-03-04", 1000, hubdb.now(), hubdb.now()))
        cls.hub.hub.commit()

    def open(self, p, route):
        b, ctx, page, errors = self.page(p, self.engine)
        self.go(page, route)
        return b, page, errors

    def go(self, page, route):
        page.goto("about:blank"); page.goto(self.base + "/" + route)
        page.wait_for_selector("#view .card, #view .empty, #view .txl"); page.wait_for_timeout(150)

    def tab_to(self, page, want, limit=80):
        """Press Tab until the focus is inside `want`."""
        for _ in range(limit):
            page.keyboard.press("Tab")
            if page.evaluate("(s) => !!document.activeElement.closest(s)", want):
                return
        self.fail(f"Tab never reached {want}")

    def test_everything_that_acts_on_a_tap_can_be_reached_from_the_keyboard(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, "#/dashboard")
            for route in SCREENS:
                self.go(page, route)
                with self.subTest(route=route):
                    self.assertEqual(page.evaluate(STRANDED, [TASKS, CONTROLS]), [])
            self.assertEqual(errors, [])
            b.close()

    def test_a_charge_is_sorted_and_the_focus_comes_back_to_it(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, "#/transactions")
            self.tab_to(page, ".tx[data-id]")
            row = page.evaluate(HERE)["id"]
            page.keyboard.press("Enter"); page.wait_for_selector(".sheet .txn-hero")
            self.assertTrue(page.evaluate(HERE)["inSheet"])
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            self.assertEqual(page.evaluate(HERE)["id"], row)
            page.keyboard.press("Space"); page.wait_for_selector(".sheet .txn-hero")
            self.tab_to(page, ".sheet [data-act=t-pick]")
            page.keyboard.press("Enter"); page.wait_for_selector(".cs-q")
            page.keyboard.type("Groceries"); page.keyboard.press("Enter")
            page.wait_for_function("() => { const c = document.querySelector('.sheet .txn-hero .chip'); return c && c.textContent.includes('Groceries'); }")
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            self.assertEqual(page.evaluate(HERE)["id"], row, "the list was redrawn, the focus stays on the charge")
            self.assertEqual(errors, [])
            b.close()

    def test_a_new_screen_takes_the_focus_and_says_its_name(self):
        with sync_playwright() as p:
            b, page, _ = self.open(p, "#/more")
            self.tab_to(page, "#view [data-href], #view a[href^='#/']")
            page.keyboard.press("Enter")
            page.wait_for_function("() => document.activeElement.classList.contains('band-title')")
            self.assertEqual(page.title(), f"{page.evaluate(HERE)['title']} · Plainbook")
            page.focus("#tabs [data-tab=recurring]"); page.keyboard.press("Enter")
            page.wait_for_function("() => document.querySelector('#said').textContent === 'Bills'")
            self.assertEqual(page.locator("#tabs [aria-current=page]").get_attribute("data-tab"), "recurring")
            self.assertIsNone(page.get_attribute("#view", "aria-live"), "a whole screen is not read out on every change")
            b.close()

    def test_the_browser_tab_names_the_page_not_the_day(self):
        with sync_playwright() as p:
            b, page, _ = self.open(p, "#/dashboard")
            self.assertEqual(page.title(), "Home · Plainbook")
            self.go(page, "#/networth"); self.assertEqual(page.title(), "Net worth · Plainbook")
            b.close()

    def test_a_page_that_fails_to_load_says_so_and_offers_try_again(self):
        broken = []
        def answer(route):
            if broken and not any(k in route.request.url for k in ("/api/session", "/api/login", *broken)):
                return route.fulfill(status=500, content_type="application/json", body='{"error":"Synthetic failure"}')
            return route.continue_()
        FAILED = """() => [document.title, document.querySelector('#view [role=alert]')?.textContent, document.activeElement.textContent.trim()]"""
        want = ["Net worth · Plainbook", "Something went wrong: Synthetic failure", "Try again"]
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")  # WebKit's service worker fetches bypass page.route
            page.route("**/api/**", answer)
            for how in ("from a row", "opened directly"):
                with self.subTest(how):
                    broken.clear()
                    if how == "from a row":
                        self.go(page, "#/more"); broken.append("/api/meta")
                        self.tab_to(page, "[data-href='#/networth'], a[href='#/networth']"); page.keyboard.press("Enter")
                    else:
                        broken.append("/api/meta"); page.goto("about:blank"); page.goto(self.base + "/#/networth")
                    page.wait_for_selector("#view [data-act=reload]")
                    self.assertEqual(page.evaluate(FAILED), want)
                    broken.clear(); page.keyboard.press("Enter")
                    page.wait_for_function("() => document.activeElement.classList.contains('band-title')")
                    self.assertEqual(page.title(), "Net worth · Plainbook")
            broken.append("nothing"); page.goto("about:blank"); page.goto(self.base + "/#/dashboard")
            page.wait_for_selector("#view [data-act=reload]")
            self.assertEqual(page.evaluate(FAILED), ["Home · Plainbook", *want[1:]], "the first thing the app asks for fails")
            b.close()

    def test_the_focus_comes_back_after_a_change(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, "#/spending?view=plan")
            page.set_default_timeout(8000)
            with self.subTest("a category is added to the plan"):
                add = "#view [data-sheet=category][data-cat='']"
                page.focus(add); page.keyboard.press("Enter"); page.wait_for_selector(".cs-q")
                page.keyboard.type("gifts"); page.keyboard.press("Enter"); page.wait_for_selector("#plan-amt")
                page.focus("#plan-amt"); page.keyboard.press("Control+a"); page.keyboard.type("25"); page.keyboard.press("Enter")
                page.wait_for_selector(".sheet", state="detached")
                page.wait_for_function("(s) => document.activeElement.matches(s)", arg=add)
            with self.subTest("Undo inside a charge, then Escape"):
                self.go(page, "#/transactions"); self.tab_to(page, ".tx[data-id]"); row = page.evaluate(HERE)["id"]
                page.keyboard.press("Enter"); page.wait_for_selector(".sheet .txn-hero")
                self.tab_to(page, ".sheet [data-act=t-pick]"); page.keyboard.press("Enter"); page.wait_for_selector(".cs-q")
                page.keyboard.type("Groceries"); page.keyboard.press("Enter"); page.wait_for_selector(".sheet .toast-undo")
                page.focus(".sheet .toast-undo"); page.keyboard.press("Enter")
                page.wait_for_function("() => !document.querySelector('.sheet .toast-undo') && document.querySelector('.sheet .txn-hero')"); page.wait_for_timeout(300)
                page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(page.evaluate(HERE)["id"], row)
            with self.subTest("a check is answered"):
                self.go(page, "#/checks"); n = page.evaluate("document.querySelector('.qcard').dataset.check")
                page.focus(".qcard [data-act=q-answer]"); page.keyboard.press("Enter")
                page.wait_for_function("(n) => document.querySelector('.qcard')?.dataset.check !== n", arg=n)
                page.wait_for_function("document.activeElement !== document.body && !!document.activeElement.closest('#view')")
            self.assertEqual(errors, [])
            b.close()

    def test_the_focus_never_stops_behind_the_bottom_bar(self):
        UNDER = """() => { const e = document.activeElement, r = e.getBoundingClientRect(), bar = document.querySelector('#tabs').getBoundingClientRect().top;
          return e.closest('#view') ? [(e.getAttribute('aria-label') || e.textContent).trim().slice(0, 30), r.height <= bar - 60 && r.bottom > bar + 0.5] : null; }"""
        with sync_playwright() as p:
            b, page, _ = self.open(p, "#/categories")
            page.set_viewport_size({"width": 360, "height": 640})
            for route in ("#/categories", "#/dashboard"):
                self.go(page, route); seen, hidden = 0, []
                for _ in range(90):
                    page.keyboard.press("Tab"); got = page.evaluate(UNDER)
                    for _ in range(20):  # WebKit scrolls a moment after the focus moves, later on a busy machine
                        if not (got and got[1]): break
                        page.wait_for_timeout(100); got = page.evaluate(UNDER)
                    seen += bool(got)
                    if got and got[1]: hidden.append(got[0])
                    if seen and not got: break
                with self.subTest(route=route):
                    self.assertGreater(seen, 15); self.assertEqual(hidden, [])
            b.close()

    def test_show_more_lands_on_the_first_new_row(self):
        with sync_playwright() as p:
            b, page, _ = self.open(p, "#/transactions")
            n = page.locator("#txn-list .row").count()
            page.focus("#more [data-act=more]"); page.keyboard.press("Enter")
            page.wait_for_function("(n) => document.querySelectorAll('#txn-list .row').length > n", arg=n)
            self.assertEqual(page.evaluate(ROW_AT, "#txn-list"), n)
            b.close()

    def test_show_more_never_mixes_two_lists_or_repeats_a_row(self):
        IDS = "() => [...document.querySelectorAll('#txn-list .tx')].map((r) => r.dataset.id)"
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block"); self.go(page, "#/transactions")
            # A sync adds one charge between the two presses, so the next page starts one row earlier.
            page.route("**/api/transactions?*offset=100*", lambda r: r.continue_(url=r.request.url.replace("offset=100", "offset=99")))
            page.click("#more [data-act=more]"); page.wait_for_function("() => document.querySelectorAll('#txn-list .tx').length > 100")
            ids = page.evaluate(IDS); self.assertEqual(len(ids), len(set(ids)))
            page.unroute("**/api/transactions?*offset=100*")
            # The filter changes while the next page is still on its way.
            self.go(page, "#/transactions"); held = []
            page.route("**/api/transactions?*offset=*", lambda r: held.append(r))
            page.click("#more [data-act=more]"); page.wait_for_timeout(300); self.assertEqual(len(held), 1)
            page.evaluate("location.hash = '#/transactions?q=stream'"); page.wait_for_function("() => document.querySelector('#q').value === 'stream'"); page.wait_for_timeout(300)
            want = page.evaluate(IDS); held[0].continue_(); page.wait_for_timeout(700)
            self.assertEqual(page.evaluate(IDS), want); self.assertEqual(errors, [])
            b.close()

    def test_a_refresh_during_the_press_leaves_no_rows_out(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block"); self.go(page, "#/transactions")
            total = page.evaluate("async () => (await (await fetch('/api/transactions?limit=1')).json()).total")
            self.assertGreater(total, 200)
            page.locator("#more [data-act=more]").scroll_into_view_if_needed(); at = page.locator("#more [data-act=more]").bounding_box()
            page.mouse.move(at["x"] + at["width"] / 2, at["y"] + at["height"] / 2); page.mouse.down()
            with page.expect_response(lambda r: "/api/transactions?" in r.url):
                page.evaluate("window.dispatchEvent(new Event('online'))")
            page.wait_for_timeout(300); page.mouse.up(); page.wait_for_timeout(900)
            while page.locator("#more [data-act=more]").count():
                n = page.locator("#txn-list .tx").count(); page.click("#more [data-act=more]")
                page.wait_for_function("(n) => document.querySelectorAll('#txn-list .tx').length > n", arg=n)
            ids = page.evaluate("() => [...document.querySelectorAll('#txn-list .tx')].map((r) => r.dataset.id)")
            self.assertEqual((len(ids), len(set(ids))), (total, total)); self.assertEqual(errors, [])
            b.close()

    def test_the_sign_in_page_does_not_keep_the_last_title(self):
        with sync_playwright() as p:
            b, ctx, page, _ = self.page(p, self.engine, service_workers="block"); self.go(page, "#/transactions")
            self.assertNotEqual(page.title(), "Plainbook")
            page.route("**/api/**", lambda r: r.fulfill(status=401, content_type="application/json", body='{"error":"unauthorized"}'))
            page.evaluate("location.hash = '#/networth'"); page.wait_for_selector("#login-err", state="attached")
            self.assertEqual(page.title(), "Plainbook")
            b.close()

    def test_a_filter_keeps_the_focus(self):
        with sync_playwright() as p:
            b, page, _ = self.open(p, "#/transactions")
            page.focus("[data-toggle=pending]"); page.keyboard.press("Enter")
            page.wait_for_selector("[data-toggle=pending][aria-pressed=true]")
            self.assertEqual(page.evaluate("document.activeElement.dataset.toggle"), "pending")
            b.close()

    def test_home_and_receipts_count_every_receipt_and_the_oldest_can_be_opened(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, "#/dashboard")
            self.assertEqual(page.inner_text(".db-more [data-k=receipts]"), "10")
            self.assertIn("3 to check", page.inner_text(".db-more [data-href='#/receipts']"))
            self.go(page, "#/receipts")
            tiles = page.inner_text(".kpis")
            for want in ("3", "$100", "10 receipts"):
                self.assertIn(want, tiles)
            for before, after in ((50, 100), (100, 130)):
                page.focus("[data-act=r-more]"); page.keyboard.press("Enter")
                page.wait_for_function("(n) => document.querySelectorAll('#receipt-list .row').length === n", arg=after)
                self.assertEqual(page.evaluate(ROW_AT, "#receipt-list"), before)
            self.assertEqual(page.locator("[data-act=r-more]").count(), 0)
            page.locator("#receipt-list .row").last.press("Enter")
            page.wait_for_function("() => location.hash.startsWith('#/receipt?') && document.body.innerText.includes('Made-up Store 0')")
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright's Chromium is not installed")
class KeyboardChromium(_Keyboard, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright's WebKit is not installed")
class KeyboardWebKit(_Keyboard, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
