"""Typing while the page redraws: a field keeps its focus, its text, its caret and its selection, at any typing speed."""
from __future__ import annotations

import time
import unittest

from tests.test_browser_ux import _available, sync_playwright
from tests.test_subs_ui import _SubsServer

BOX = "() => { const e = document.activeElement; return [e.id, e.value, e.selectionStart, e.selectionEnd]; }"
# The app redraws the page it shows when the connection comes back, a sync ends or the app is opened again.
REDRAW = """async () => { const seen = new Promise((ok) => document.querySelector('#view').addEventListener('rendered', ok, { once: true }));
  window.dispatchEvent(new Event('online')); await seen; }"""
WATCH = "() => { window.field = document.activeElement; window.left = 0; field.addEventListener('blur', () => left++); }"
STAYED = "() => [document.activeElement === field && field.isConnected, left]"
# (screen, what opens the sheet, field, what is typed)
SHEETS = [("#/spending?view=plan", ["[data-sheet=goal]"], "#goal-name", "Holiday"),
          ("#/spending?view=plan", ["[data-sheet=goal]"], "#goal-target", "1250"),
          ("#/spending?view=plan", ["[data-sheet=goal]"], "#goal-contribution", "75"),
          ("#/spending?view=plan", ["[data-sheet=category][data-cat='']"], ".cs-q", "groc"),
          ("#/spending?view=plan", ["[data-sheet=category][data-cat='']", ".cs-row[data-cat]"], "#plan-amt", "321"),
          ("#/recurring?view=list", ["[data-sheet=bill-edit][data-id='']"], "#bill-amt", "45"),
          ("#/transactions", ["[data-pick=category]"], ".cs-q", "din")]


class _Typing:
    engine = "chromium"

    def open(self, p, route="#/transactions"):
        b, ctx, page, errors = self.page(p, self.engine)
        self.addCleanup(lambda: self.assertEqual(errors, []))
        page.set_default_timeout(8000)
        self.go(page, route)
        return b, page

    def go(self, page, route):
        page.goto("about:blank"); page.goto(self.base + "/" + route)
        page.wait_for_selector("#view .card, #view .txl"); page.wait_for_timeout(150)

    def type(self, page, text, gap):
        for letter in text:
            page.keyboard.type(letter); page.wait_for_timeout(gap)

    def searched(self, page, text):
        page.wait_for_function("(t) => new URLSearchParams(location.hash.split('?')[1] || '').get('q') === (t || null)", arg=text)
        page.wait_for_timeout(300)

    def test_a_search_reads_as_it_was_typed_at_any_speed(self):
        with sync_playwright() as p:
            b, page = self.open(p)
            for gap in (50, 400, 1000):
                with self.subTest(gap=gap):
                    self.go(page, "#/transactions")
                    page.locator("#q").tap()
                    self.type(page, "stream", gap); self.searched(page, "stream")
                    self.assertEqual(page.evaluate(BOX), ["q", "stream", 6, 6])
                    page.evaluate("document.activeElement.setSelectionRange(3, 3)")
                    self.type(page, "xyz", gap); self.searched(page, "strxyzeam")
                    self.assertEqual(page.evaluate(BOX), ["q", "strxyzeam", 6, 6])
                    page.keyboard.press("Backspace"); page.wait_for_timeout(gap); page.keyboard.press("Delete"); self.searched(page, "strxyam")
                    self.assertEqual(page.evaluate(BOX), ["q", "strxyam", 5, 5])
            b.close()

    def test_a_redraw_keeps_the_selection_and_text_not_searched_yet(self):
        with sync_playwright() as p:
            b, page = self.open(p, "#/transactions?q=stream")
            page.focus("#q")
            page.evaluate("document.activeElement.setSelectionRange(1, 4, 'backward')"); page.evaluate(REDRAW)
            self.assertEqual(page.evaluate(BOX), ["q", "stream", 1, 4])
            page.evaluate("document.activeElement.setSelectionRange(6, 6)")
            page.keyboard.type("fl"); page.evaluate(REDRAW)
            self.assertEqual(page.evaluate(BOX), ["q", "streamfl", 8, 8])
            page.keyboard.type("ix "); self.searched(page, "streamflix"); page.evaluate(REDRAW)
            self.assertEqual(page.evaluate(BOX), ["q", "streamflix ", 11, 11], "the space before the next word")
            b.close()

    def test_a_phone_keyboard_keeps_its_unfinished_word(self):
        with sync_playwright() as p:
            b, page = self.open(p)
            page.locator("#q").tap(); page.evaluate(WATCH)
            if self.engine == "chromium":
                ime = page.context.new_cdp_session(page)
                for n in range(1, 7):
                    ime.send("Input.imeSetComposition", {"text": "stream"[:n], "selectionStart": n, "selectionEnd": n}); page.wait_for_timeout(400)
                ime.send("Input.insertText", {"text": "stream"})
            else:  # WebKit has no such command here: the same events a phone keyboard sends, with the word replaced as it grows
                page.evaluate("""async () => { const say = (t, d) => field.dispatchEvent(new CompositionEvent(t, { data: d, bubbles: true })); say('compositionstart', '');
                  for (let n = 1; n < 7; n++) { const w = 'stream'.slice(0, n); say('compositionupdate', w); document.activeElement.setSelectionRange(0, n - 1); document.execCommand('insertText', false, w); await new Promise((ok) => setTimeout(ok, 400)); }
                  say('compositionend', 'stream'); }""")
            self.searched(page, "stream")
            self.assertEqual(page.evaluate(BOX), ["q", "stream", 6, 6])
            self.assertEqual(page.evaluate(STAYED), [True, 0], "a field that is replaced or blurred ends the word early")
            b.close()

    def test_back_and_clear_empty_the_search_box(self):
        with sync_playwright() as p:
            b, page = self.open(p)
            page.locator("#q").tap(); self.type(page, "stream", 20); self.searched(page, "stream")
            page.go_back(); self.searched(page, "")
            self.assertEqual(page.input_value("#q"), "")
            page.focus("#q"); self.type(page, "stream", 20); self.searched(page, "stream")
            page.keyboard.type("er"); page.click(".search-clear"); page.wait_for_timeout(700)
            self.assertEqual([page.input_value("#q"), page.evaluate("location.hash")], ["", "#/transactions"])
            b.close()

    def test_leaving_before_a_search_starts_drops_it(self):
        def slow(route):
            time.sleep(0.3); route.continue_()
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")  # WebKit's service worker fetches bypass page.route
            page.set_default_timeout(8000); self.go(page, "#/transactions"); page.route("**/api/**", slow)
            page.focus("#q"); page.keyboard.type("stream")
            page.evaluate("location.hash = '#/spending'"); page.wait_for_timeout(50)
            page.evaluate("location.hash = '#/transactions'"); page.wait_for_timeout(3000)  # back before Spending has loaded
            self.assertEqual([page.evaluate("location.hash"), page.input_value("#q")], ["#/transactions", ""], "text that is not searched must not sit over the full list")
            self.assertEqual(errors, [])
            b.close()

    def test_a_press_counts_when_the_page_refreshes_under_it(self):
        with sync_playwright() as p:
            b, page = self.open(p)
            chip = page.locator("[data-toggle=pending]"); chip.hover(); page.mouse.down()
            page.evaluate("window.dispatchEvent(new Event('online'))"); page.wait_for_timeout(900)
            page.mouse.up()
            page.wait_for_selector("[data-toggle=pending][aria-pressed=true]")
            self.assertEqual(page.evaluate("location.hash"), "#/transactions?pending=1")
            page.evaluate(REDRAW)  # and refreshes go on afterwards
            b.close()

    def test_an_amount_typed_into_a_suggestion_survives_a_redraw(self):
        with sync_playwright() as p:
            b, page = self.open(p, "#/recurring?view=subs")
            amounts = page.locator("[data-csub] [data-amt]")
            self.assertGreater(amounts.count(), 1)
            amounts.nth(0).fill("12.34")
            amounts.nth(1).click(); page.evaluate("document.activeElement.setSelectionRange(0, 2)"); page.keyboard.type("7")
            want = amounts.nth(1).input_value(); page.evaluate(REDRAW)
            self.assertEqual([amounts.nth(0).input_value(), *page.evaluate(BOX)], ["12.34", "", want, 1, 1])
            b.close()

    def test_fields_in_sheets_keep_what_is_typed_while_the_page_redraws(self):
        with sync_playwright() as p:
            b, page = self.open(p)
            for route, opens, field, text in SHEETS:
                with self.subTest(route=route, field=field):
                    self.go(page, route)
                    for o in opens:
                        page.locator(o).first.click(); page.wait_for_timeout(200)
                    page.locator(field).focus(); page.evaluate("document.activeElement.select()"); page.evaluate(WATCH)
                    for letter in text:
                        page.keyboard.type(letter); page.evaluate(REDRAW)
                    self.assertEqual(page.input_value(field), text)
                    self.assertEqual(page.evaluate(STAYED), [True, 0])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright's Chromium is not installed")
class TypingChromium(_Typing, _SubsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright's WebKit is not installed")
class TypingWebKit(_Typing, _SubsServer):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
