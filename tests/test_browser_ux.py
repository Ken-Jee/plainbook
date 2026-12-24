from __future__ import annotations

import os
import statistics
import tempfile
import threading
import time
import unittest
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from unittest.mock import patch

from moneyhub_oss import fixture
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

AS_OF = "2030-06-15"
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
FRAMES = {}


def _check_timing(case, samples, budget_ms, detail, *, p95=False):
    # Shared runners can deschedule the browser for a frame. Keep the local
    # budgets and check sustained slowdowns on CI, including throttled CPUs.
    ci = os.environ.get("CI") == "true"
    case.assertTrue(samples, detail)
    measured = sorted(samples)[int(len(samples) * 0.95)] if ci or p95 else max(samples)
    case.assertLess(measured, budget_ms * (3 if ci else 1), detail)


class BrowserTiming(unittest.TestCase):
    def test_ci_allows_a_scheduling_spike_but_still_catches_sustained_slow_rendering(self):
        with patch.dict(os.environ, CI="true"):
            _check_timing(self, [10] * 40 + [400], 50, "scrub")
            _check_timing(self, [110] * 62, 96, "picker", p95=True)
            with self.assertRaises(AssertionError):
                _check_timing(self, [350] * 62, 96, "picker", p95=True)
        with patch.dict(os.environ, CI="false"):
            with self.assertRaises(AssertionError):
                _check_timing(self, [110] * 62, 96, "picker", p95=True)
            with self.assertRaises(AssertionError):
                _check_timing(self, [10] * 40 + [60], 50, "scrub")



def _launch(p, engine: str):
    if engine == "webkit" and os.environ.get("MONEYHUB_WEBKIT_EXEC"):
        return p.webkit.launch(executable_path=os.environ["MONEYHUB_WEBKIT_EXEC"])
    return getattr(p, engine).launch(headless=True)


def _available(engine: str) -> bool:
    if sync_playwright is None:
        return False
    try:
        with sync_playwright() as p:
            _launch(p, engine).close()
        return True
    except Exception:
        return False


def money0(cents: int) -> str:
    v = (Decimal(abs(cents)) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return ("−" if cents < 0 else "") + "$" + f"{int(v):,}"


def money_cents(cents: int) -> str:
    return ("−" if cents < 0 else "") + "$" + f"{Decimal(abs(cents)) / 100:,.2f}"


def month_label(m: str) -> str:
    return f"{MON[int(m[5:7]) - 1]} \u2019{m[2:4]}"


NOTICE = ":is(#toast.show, .sheet-notice.show)"  # a notice shows inside an open sheet, else as the page toast
UNDONE = "(n) => [...document.querySelectorAll(n)].some((e) => e.textContent.startsWith('Undone'))"


class _Server(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF
        c = fixture.build(root / "money.sqlite", date.fromisoformat(AS_OF))
        cls.edit_bank(root / "money.sqlite")
        cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0)
        cls.srv = make_server(cfg)
        fixture.seed_hub(cls.srv.app.hub, c["payday_anchor"])
        cls.hub = cls.srv.app.hub
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        if os.environ.get('MONEYHUB_TEST_NATIVE_BIN'):
            cls._native_cfg, cls._native_today, cls._native_process = cfg, AS_OF, None
            cls.srv.server_close()
        else:
            threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def edit_bank(cls, path):
        pass

    @classmethod
    def tearDownClass(cls):
        if os.environ.get('MONEYHUB_TEST_NATIVE_BIN'):
            from tests.native_browser_fixture import stop_native
            stop_native(cls)
        else:
            cls.srv.shutdown()
        cls.srv.server_close(); cls.hub.close(); cls.tmp.cleanup()
        os.environ.pop("MONEYHUB_TODAY", None)

    def api(self, method, path, body=None, query=None):
        from tests.native_browser_fixture import ensure_native, request
        st, out = request(type(self), method, path, body, query) if ensure_native(type(self)) else self.hub.handle(method, path, query or {}, body)
        self.assertLess(st, 400, out)
        return out

    def page(self, p, engine="chromium", scheme="light", **context):
        from tests.native_browser_fixture import ensure_native
        ensure_native(type(self))
        b = _launch(p, engine)
        context.setdefault("service_workers", "block")  # in WebKit, requests of a page with a service worker pass page.route by
        ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True, color_scheme=scheme, **context)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text and "interactive-widget" not in m.text else None)
        return b, ctx, page, errors


# The chart moves its readout in the next animation frame.
PAINTED = "() => new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(ok)))"


class _Charts:
    engine = "chromium"

    def touch(self, page, kind, pts):  # pragma: no cover
        raise NotImplementedError

    def bars(self, page):
        return page.evaluate("""() => [...document.querySelectorAll('.mhc-k-bars .mhc-bar')].map(b => { const r = b.getBoundingClientRect(); return [r.left + r.width / 2, r.bottom - 6]; })""")

    def readout(self, page):
        return page.evaluate("""() => { const r = document.querySelector('.mhc-k-bars .mhc-readout'); return r ? [r.classList.contains('mhc-show'), r.querySelector('.mhc-rt').textContent, r.querySelector('.mhc-rv').textContent, r.querySelector('.mhc-rs').textContent] : null; }""")

    def test_scrub_pinch_keyboard_and_drill_on_spend(self):
        spend = self.api("GET", "/api/spend")
        by_label = {month_label(r["month"]): r["spend_cents"] for r in spend["table"]}
        typical = spend["totals"]["typical_cents"]
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.ctx = ctx
            page.goto(self.base + "/#/spending"); page.wait_for_selector(".sp-summary")
            page.locator("details:has(> summary:has-text('Month by month'))").evaluate("(d) => { d.open = true; d.scrollIntoView(); }")
            page.wait_for_selector(".mhc-k-bars .mhc-bar"); page.wait_for_timeout(200)
            page.evaluate("window.scrollBy(0, document.querySelector('.mhc-k-bars').getBoundingClientRect().top - 80)"); page.wait_for_timeout(200)
            page.evaluate("MHChart.stats.reset()")
            c = self.bars(page)
            self.assertGreaterEqual(len(c), 8)
            y0 = page.evaluate("scrollY")
            self.touch(page, "start", [c[1]]); page.wait_for_timeout(280)
            seen = []
            for k in range(2, len(c)):
                for s in range(1, 5):
                    x = c[k - 1][0] + (c[k][0] - c[k - 1][0]) * s / 4
                    self.touch(page, "move", [(x, c[k][1])]); page.wait_for_timeout(16)
                page.evaluate(PAINTED); seen.append(self.readout(page))
            y_during = page.evaluate("scrollY")
            self.touch(page, "end", [c[-1]]); page.wait_for_timeout(300)
            self.assertTrue(all(r[0] for r in seen), seen[:2])
            titles = [r[1].replace(" · so far", "") for r in seen]
            self.assertEqual(len(set(titles)), len(titles), titles)
            for show, title, value, sub in seen:
                label = title.replace(" · so far", "")
                self.assertEqual(value, money0(by_label[label]), label)
                if typical and "so far" not in title:
                    diff = by_label[label] - typical
                    self.assertIn("vs typical" if abs(diff) >= 100 else "at typical", sub)
            self.assertEqual(y_during, y0, "the page must not scroll while scrubbing")
            self.assertFalse(self.readout(page)[0], "the readout fades on release")
            frames = page.evaluate("MHChart.stats.frames.slice()")
            work = page.evaluate("MHChart.stats.work.slice()")
            FRAMES[self.engine] = {"frames": frames, "work": work}
            self.assertTrue(frames)
            _check_timing(self, work, 50, f"main-thread work per scrub frame (ms): {work}")
            if self.engine == "chromium":
                _check_timing(self, frames, 50, f"scrub frame, event to painted update (ms): {frames}")
            ylabs = page.evaluate("[...document.querySelectorAll('.mhc-k-bars .mhc-ylab')].map(e => e.textContent)")
            n0 = len(self.bars(page))
            cx, cy = (c[4][0] + c[5][0]) / 2, c[4][1] - 40
            self.touch(page, "start", [(cx - 25, cy), (cx + 25, cy)])
            for s in range(1, 10):
                self.touch(page, "move", [(cx - 25 - 12 * s, cy), (cx + 25 + 12 * s, cy)]); page.wait_for_timeout(16)
            self.touch(page, "end", [(cx, cy)]); page.wait_for_timeout(250)
            self.assertLess(len(self.bars(page)), n0)
            self.assertEqual(page.evaluate("[...document.querySelectorAll('.mhc-k-bars .mhc-ylab')].map(e => e.textContent)"), ylabs, "honest fixed axis")
            page.focus(".mhc.mhc-k-bars"); page.keyboard.press("End"); last = self.readout(page)
            page.keyboard.press("ArrowLeft"); prev = self.readout(page)
            self.assertTrue(last[0] and prev[0] and last[1] != prev[1], (last, prev))
            page.keyboard.press("Enter"); page.wait_for_url("**month=**")
            self.assertIn(month_label(page.url.split("month=")[1][:7]), prev[1])
            page.wait_for_function("(at) => { const t = document.querySelector('.sp-tile.on'); return t && t.dataset.at === at; }", arg=page.url.split("month=")[1][:7] + "-01")
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ChartsChromium(_Charts, _Server):
    engine = "chromium"

    def touch(self, page, kind, pts):
        if not hasattr(self, "_cdp") or self._cdp_page is not page:
            self._cdp, self._cdp_page = self.ctx.new_cdp_session(page), page
        typ = {"start": "touchStart", "move": "touchMove", "end": "touchEnd"}[kind]
        self._cdp.send("Input.dispatchTouchEvent", {"type": typ, "touchPoints": [] if kind == "end" else [{"x": x, "y": y, "id": i} for i, (x, y) in enumerate(pts)]})


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class ChartsWebKit(_Charts, _Server):
    engine = "webkit"
    PE = """([type, id, x, y]) => { const t = document.elementFromPoint(x, y) || document.body; t.dispatchEvent(new PointerEvent(type, {pointerId: id, pointerType: 'touch', isPrimary: id === 1, clientX: x, clientY: y, bubbles: true, cancelable: true})); }"""

    def touch(self, page, kind, pts):
        typ = {"start": "pointerdown", "move": "pointermove", "end": "pointerup"}[kind]
        if kind == "end":
            for i in range(getattr(self, "_down", 1)):
                page.evaluate(self.PE, [typ, i + 1, *pts[0]])
            return
        if kind == "start":
            self._down = len(pts)
        for i, (x, y) in enumerate(pts):
            page.evaluate(self.PE, [typ, i + 1, x, y])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TeachItInTheBrowser(_Server):

    def safe(self):
        return self.api("GET", "/api/home")["safe"]["safe_cents"]

    def hero(self, page):
        return page.inner_text("[data-card=safe] .hero").strip()

    def answer(self, page, selector, toast_has=None):
        page.click(selector)
        page.wait_for_selector(f"{NOTICE} .toast-undo")
        text = page.inner_text(NOTICE)
        if toast_has:
            self.assertIn(toast_has, text)
        return text

    def undo(self, page):
        page.click(f"{NOTICE} .toast-undo")
        page.wait_for_function(UNDONE, arg=NOTICE)

    def test_every_answer_is_a_rule_changes_the_figure_and_undoes(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            rec = self.api("GET", "/api/recurring")
            sub = next(s for s in rec["series"] if s["kind"] == "subscription" and s["counted"] and s["next_expected"]
                       and any(x["series_key"] == s["series_key"] for x in self.api("GET", "/api/home")["safe"]["bills"]))
            s0 = self.safe()
            page.goto(self.base + "/#/merchant?key=" + sub["merchant_key"].replace(" ", "%20")); page.wait_for_selector("[data-teach-open]")
            page.click("[data-teach-open]"); page.wait_for_selector(".sheet .tgrid")
            self.answer(page, ".sheet [data-action=cancelled]", "safe to spend +")
            self.assertEqual(self.api("GET", "/api/recurring")["series"][[s["series_key"] for s in rec["series"]].index(sub["series_key"])]["status"], "cancelled")
            self.assertEqual(self.safe(), s0 + sub["typical_cents"])
            self.undo(page)
            self.assertEqual(self.safe(), s0)
            page.goto(self.base + "/#/recurring"); page.wait_for_selector(".row[data-teach=series]")
            row = page.query_selector(".card.list .row[data-teach=series]"); row.evaluate("(e) => e.scrollIntoView({block: 'center'})")
            key = row.get_attribute("data-teach-id")
            box = row.bounding_box()
            cdp = ctx.new_cdp_session(page)
            pt = {"x": box["x"] + 40, "y": box["y"] + box["height"] / 2, "id": 0}
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [pt]}); page.wait_for_timeout(650)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            page.wait_for_selector(".sheet .tgrid")
            self.assertTrue(page.url.endswith("#/recurring"), "a long-press must not follow the row's link")
            self.answer(page, ".sheet [data-action=not_bill]", "Stops counting")
            self.assertEqual(self.hub.hub.execute("SELECT status FROM recurring_marks WHERE series_key=?", (key,)).fetchone()[0], "notbill")
            page.click("#asof"); page.click(".sheet [data-sheet=taught]"); page.wait_for_selector(".sheet [data-act=undo]")
            page.click(".sheet [data-act=undo]"); page.wait_for_selector(".sheet .list .row:first-child .tag:has-text('undone')")
            self.assertIsNone(self.hub.hub.execute("SELECT status FROM recurring_marks WHERE series_key=?", (key,)).fetchone())
            page.wait_for_timeout(300)
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            items = self.api("GET", "/api/transactions", query={"limit": "500"})["items"]
            t = next(x for x in items if x["spend"] and x["category"].startswith("dining") and not x["pending"])
            mine = self.api("GET", "/api/transactions", query={"merchant": t["merchant_key"], "limit": "500"})
            cnt = mine["total"]
            dining0 = self.api("GET", "/api/category/dining")["stats"]["all_time_cents"]
            page.goto(self.base + "/#/transactions?merchant=" + t["merchant_key"].replace(" ", "%20")); page.wait_for_selector(".row[data-sheet=txn]")
            page.click(".row[data-sheet=txn]"); page.wait_for_selector(".sheet [data-act=t-pick]")
            page.click(".sheet [data-act=t-pick]"); page.wait_for_selector(".sheet [data-picker] button[data-cat=groceries]")
            text = self.answer(page, ".sheet [data-picker] button[data-cat=groceries]", f"{cnt} past charge")
            self.assertEqual(self.hub.hub.execute("SELECT category, source FROM merchants WHERE merchant_key=?", (t["merchant_key"],)).fetchone()[:2], ("groceries", "user"))
            moved = sum(-x["amount_cents"] for x in mine["items"] if x["spend"])
            self.assertEqual(self.api("GET", "/api/category/dining")["stats"]["all_time_cents"], dining0 - moved, text)
            self.undo(page)
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")  # undo reopens the transaction
            self.assertEqual(self.api("GET", "/api/category/dining")["stats"]["all_time_cents"], dining0)
            g = next(x for x in items if x["spend"] and not x["pending"] and -x["amount_cents"] >= 2000 and x["category"] not in ("rent",))
            total0 = self.api("GET", "/api/spend")["table"][-1]["spend_cents"]
            page.goto(self.base + "/#/transactions?merchant=" + g["merchant_key"].replace(" ", "%20")); page.wait_for_selector(f".row[data-id='{g['id']}']")
            page.click(f".row[data-id='{g['id']}']"); page.click(".sheet [data-act=t-split]"); page.click(".sheet [data-split-choice=equal]"); page.wait_for_selector("#split-form")
            page.click(".split-part:nth-child(2) [data-cat-field]"); page.fill("#layer-root .cs-q", "househ")
            page.click("#layer-root .cs-list [data-cat=household]")
            self.answer(page, "#split-form button[type=submit]", "Split into 2")
            self.assertEqual(self.hub.hub.execute("SELECT COUNT(*) FROM txn_splits WHERE transaction_id=?", (g["id"],)).fetchone()[0], 2)
            self.assertEqual(self.api("GET", "/api/spend")["table"][-1]["spend_cents"], total0)
            self.assertTrue(self.api("GET", "/api/reconcile")["ok"])
            self.undo(page)
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")  # undo reopens the transaction
            self.assertEqual(self.hub.hub.execute("SELECT COUNT(*) FROM txn_splits WHERE transaction_id=?", (g["id"],)).fetchone()[0], 0)
            sp0 = self.api("GET", "/api/spend", query={"month": g["date"][:7]})
            m0 = next(r for r in sp0["table"] if r["month"] == g["date"][:7])["spend_cents"]
            page.goto(self.base + "/#/transactions?merchant=" + g["merchant_key"].replace(" ", "%20")); page.click(f".row[data-id='{g['id']}']")
            page.click(".sheet [data-act=t-ignore]"); self.answer(page, ".sheet [data-ignore=ignore]", "this charge")
            m1 = next(r for r in self.api("GET", "/api/spend")["table"] if r["month"] == g["date"][:7])["spend_cents"]
            self.assertEqual(m1, m0 + g["amount_cents"])
            self.undo(page)
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")  # undo reopens the transaction
            q0 = self.api("GET", "/api/checks")
            page.goto(self.base + "/#/checks"); page.wait_for_selector(".qcard")
            first = page.get_attribute(".qcard", "data-check")
            self.assertEqual(first, q0["items"][0]["key"], "biggest money first")
            self.answer(page, ".qcard .qbtns .btn.primary")
            q1 = self.api("GET", "/api/checks")
            self.assertEqual(q1["count"], q0["count"] - 1)
            self.assertGreater(q1["progress"]["done_cents"], q0["progress"]["done_cents"])
            page.wait_for_function("(k) => document.querySelector('.qcard') && document.querySelector('.qcard').dataset.check !== k", arg=first)
            self.undo(page)
            self.assertEqual(self.api("GET", "/api/checks")["count"], q0["count"])
            self.assertTrue(self.api("GET", "/api/reconcile")["ok"])
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        for eng, f in FRAMES.items():
            if f["frames"]:
                print(f"\nscrub frames {eng}: n={len(f['frames'])} median {statistics.median(f['frames']):.1f} ms, max {max(f['frames']):.1f} ms; "
                      f"main-thread work median {statistics.median(f['work']):.1f} ms, max {max(f['work']):.1f} ms")


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class LongPressLift(_Server):

    def feedback(self):
        return self.hub.hub.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]

    def hold(self, ctx, page, el, ms):
        bb = el.bounding_box()
        pt = {"x": bb["x"] + bb["width"] / 2, "y": bb["y"] + bb["height"] / 2, "id": 0}
        cdp = ctx.new_cdp_session(page)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [pt]}); page.wait_for_timeout(ms)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []}); page.wait_for_timeout(700)
        cdp.detach()

    def lowest_row(self, page, sel):
        tabs = page.evaluate("document.querySelector('.tabs').getBoundingClientRect().top")
        rows = [e for e in page.query_selector_all(sel) if (bb := e.bounding_box()) and 200 < bb["y"] + bb["height"] / 2 < tabs - 10]
        self.assertTrue(rows, sel)
        return max(rows, key=lambda e: e.bounding_box()["y"])

    def check_lift(self, page, url, n0, what):
        self.assertEqual(page.url, url, f"{what}: the lift must not follow a link")
        self.assertEqual(self.feedback(), n0, f"{what}: the lift must not apply an answer")
        self.assertIsNone(page.query_selector("#toast.show"), what)
        page.wait_for_selector(".sheet .tgrid, .sheet.txn-detail", timeout=3000)
        page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")

    def undo_stray(self):
        for (fid,) in self.hub.hub.execute("SELECT id FROM feedback WHERE undone_at IS NULL ORDER BY id DESC").fetchall():
            self.api("POST", f"/api/feedback/{fid}/undo")

    def test_hold_then_lift_taps_nothing(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            for ms in (900, 1500, 2500):
                with self.subTest(screen="home rail", hold_ms=ms):
                    page.goto("about:blank"); page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".db-tile[data-teach]")
                    page.eval_on_selector(".db-tile[data-teach]", "(e) => e.scrollIntoView({ block: 'center' })"); page.wait_for_timeout(400)
                    url, n0 = page.url, self.feedback()
                    self.hold(ctx, page, page.query_selector(".db-tile[data-teach]"), ms)
                    try:
                        self.check_lift(page, url, n0, f"home rail {ms} ms")
                    finally:
                        self.undo_stray()
                with self.subTest(screen="activity", hold_ms=ms):
                    page.goto("about:blank"); page.goto(self.base + "/#/transactions"); page.wait_for_selector(".row[data-teach=txn]"); page.wait_for_timeout(400)
                    url, n0 = page.url, self.feedback()
                    self.hold(ctx, page, self.lowest_row(page, ".row[data-teach=txn]"), ms)
                    self.check_lift(page, url, n0, f"activity {ms} ms")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_a_tap_after_a_clickless_long_press_still_applies(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".db-tile[data-teach]"); page.wait_for_timeout(400)
            n0 = self.feedback()
            page.click(".db-tile[data-teach]", button="right")
            page.wait_for_selector(".sheet [data-action=bill]")
            page.tap(".sheet [data-action=bill]")
            try:
                page.wait_for_selector("#toast.show .toast-undo", timeout=5000)
            except Exception:
                pass
            self.assertEqual(self.feedback(), n0 + 1, "a real tap after a click-less long-press must not be swallowed")
            page.click("#toast .toast-undo")
            page.wait_for_function("() => document.querySelector('#toast').textContent.startsWith('Undone')")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_a_key_after_a_keyboard_long_press_still_acts(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            page.goto(self.base + "/#/spending"); page.wait_for_selector(".sp-row.cat[data-teach=category]"); page.wait_for_timeout(400)
            page.focus(".sp-row.cat[data-teach=category]")
            page.keyboard.press("ContextMenu")
            page.wait_for_selector(".sheet .btn[data-act=m-pick]")
            page.focus(".sheet .btn[data-act=m-pick]")
            page.keyboard.press("Enter")
            try:
                page.wait_for_selector(".sheet [data-picker]", timeout=3000)
            except Exception:
                pass
            self.assertIsNotNone(page.query_selector(".sheet [data-picker]"), "the first Enter after a keyboard long-press must not be swallowed")
            ctx.close(); b.close()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()


try:
    from moneyhub_oss import connections as _connections
except ImportError:  # pragma: no cover
    _connections = None


@unittest.skipUnless(_connections is not None and _available("chromium"), "connections backend or Playwright Chromium not available")
class ConnectionsFakeLink(_Server):

    @classmethod
    def setUpClass(cls):
        import sys
        from dataclasses import replace
        super().setUpClass()
        cls.srv.app.hub.cfg = replace(cls.srv.app.hub.cfg, link_helper_env="1") if hasattr(cls.srv.app.hub.cfg, "link_helper_env") else cls.srv.app.hub.cfg
        if hasattr(cls, "_native_cfg"):
            cls._native_cfg = cls.srv.app.hub.cfg
        from tests.fakelink import FakeHelper
        cls.helper = FakeHelper(cls.srv.app.hub.cfg.data_dir, cls.srv.app.hub.cfg.bank_db, step=0.2)
        cls.helper.start()

    @classmethod
    def tearDownClass(cls):
        cls.helper.stop.set()
        super().tearDownClass()

    def test_add_accounts_and_add_a_bank(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            n0 = sum(len(i["accounts"]) for i in self.api("GET", "/api/connections")["institutions"])
            page.goto(self.base + "/#/connections"); page.wait_for_selector(".card.bank")
            self.assertEqual(len(page.query_selector_all(".card.bank .list .row")), n0)
            self.assertIsNone(page.get_attribute(".card.add-bank", "aria-disabled"), "no plan yet does not block Add a bank")
            self.assertIn("Choose your Plaid plan", page.inner_text(".card.add-bank"))
            self.assertFalse(page.is_disabled(".card.bank [data-mode=add_accounts]"))
            page.click(".card.add-bank"); page.wait_for_selector("select#plaid-plan")
            self.assertEqual(page.inner_text("label[for=plaid-plan]"), "Your Plaid plan")
            self.assertEqual(page.eval_on_selector_all("#plaid-plan option:not([disabled])", "os => os.map(o => o.textContent)"),
                             ["Trial", "Pay as you go", "Growth", "Custom", "Not sure"])
            self.assertFalse(page.is_visible("#plan-items"), "the count is asked only for Trial")
            page.select_option("#plaid-plan", "trial")
            self.assertEqual(page.inner_text("label[for=plan-items]"), "Banks already connected on this Plaid account")
            self.assertEqual(page.input_value("#plan-items"), "0")
            page.fill("#plan-items", "1"); page.click(".sheet button[type=submit]")
            page.wait_for_selector("#add-bank-go")
            self.assertIn("Free on your Plaid Trial plan", page.inner_text(".sheet .cost"))
            self.assertIn("(1 used;", page.inner_text(".sheet .cost"))
            self.assertIn("Your Plaid plan: Trial", page.inner_text(".sheet"))
            self.assertTrue(page.is_disabled("#add-bank-go"))
            page.click(".sheet [data-act=close]"); page.reload(); page.wait_for_selector(".card.bank")
            self.assertIn("free on the Trial plan · 1 of 10 used", page.inner_text(".card.add-bank"))
            self.assertTrue(page.query_selector(".card.bank .mono") and page.query_selector(".card.bank .spill"))
            page.click(".card.bank [data-mode=add_accounts]")
            page.wait_for_url("**/connect?id=**"); page.wait_for_selector("#open-plaid")
            page.wait_for_timeout(600)
            self.assertIsNone(page.query_selector(".sheet[aria-label='Plaid stand-in']"))
            page.click("#open-plaid"); page.wait_for_selector(".sheet[aria-label='Plaid stand-in']")
            page.click("#fake-ok")
            page.wait_for_url("**/#/connections", timeout=30000); page.wait_for_selector(".card.bank")
            page.wait_for_function("(n) => document.querySelectorAll('.card.bank .list .row').length > n", arg=n0, timeout=20000)
            self.assertGreater(sum(len(i["accounts"]) for i in self.api("GET", "/api/connections")["institutions"]), n0)
            page.click("[data-sheet=add-bank]"); page.wait_for_selector("#add-bank-go")
            self.assertTrue(page.is_disabled("#add-bank-go"))
            self.assertIn("Free on your Plaid", page.inner_text(".sheet"))
            page.click("#change-plan"); page.wait_for_selector("select#plaid-plan")
            self.assertEqual(page.input_value("#plaid-plan"), "trial")
            page.select_option("#plaid-plan", "unknown"); page.click(".sheet button[type=submit]")
            page.wait_for_selector("#add-bank-go")
            warning = "We can't estimate what Plaid will charge for another bank because your plan isn't known."
            self.assertIn(warning, page.inner_text(".sheet .cost"))
            self.assertIn("Your Plaid plan: Not sure", page.inner_text(".sheet"))
            page.click("label[for=cost-ok]"); page.click("#add-bank-go")
            page.wait_for_url("**/connect?id=**"); page.click("#open-plaid"); page.wait_for_selector("#fake-ok"); page.click("#fake-ok")
            page.wait_for_url("**/#/connections", timeout=30000)
            page.wait_for_function("() => document.querySelectorAll('.card.bank').length >= 2", timeout=20000)
            row = self.hub.hub.execute("SELECT mode, cost_confirmed_at, cost_text FROM link_requests WHERE mode='add_bank'").fetchone()
            self.assertTrue(row and row[1] and row[2], "your tap and the cost he saw are recorded")
            self.assertTrue(row[2].startswith(warning), row[2])
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FileUploadUI(_Server):
    """Upload a bank file from Connections through to the counts, with the jobs worker run by hand."""

    def worker(self):
        import subprocess
        cfg = self.srv.app.hub.cfg
        binary = os.environ.get("MONEYHUB_TEST_NATIVE_BIN")
        if not binary:
            from moneyhub_oss.intake import uploads
            return uploads.run(cfg)
        (Path(cfg.data_dir) / "schedule.json").unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env.update(MONEYHUB_BANK_DB=str(cfg.bank_db), MONEYHUB_DATA_DIR=str(cfg.data_dir), MONEYHUB_NO_AUTH="1",
                   MONEYHUB_NOTIFIER="none", MONEYHUB_TODAY=AS_OF)
        subprocess.run([binary, "schedule", "--once", "--jobs", "uploads"], env=env, check=True, capture_output=True, timeout=120)

    def test_foreign_statement_is_saved_but_excluded_from_dollar_totals(self):
        import json
        from datetime import datetime, timezone

        at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        (Path(self.srv.app.hub.cfg.data_dir) / "schedule.json").write_text(json.dumps({"jobs": {"uploads": {"at": at}}}))
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            page.goto(self.base + "/#/connections")
            page.click(".card.add-file")
            page.set_input_files("#bf-file", {"name": "euros.ofx", "mimeType": "application/x-ofx",
                                               "buffer": fixture._ofx().replace("CURDEF>USD", "CURDEF>EUR").encode()})
            page.click(".sheet button[type=submit]")
            page.wait_for_selector("[data-file-busy=queued]")
            self.worker()
            page.wait_for_selector("[data-file-done]", timeout=15000)
            self.assertIn("USD", page.inner_text(".sheet [data-currency-warning]"))
            page.click(".sheet [data-act=close]")
            page.goto(self.base + "/#/networth")
            page.wait_for_selector("[data-currency-excluded]")
            self.assertIn("EUR", page.inner_text("[data-currency-excluded]"))
            self.assertIn("USD", page.inner_text("#view [data-currency-warning]"))
            self.assertEqual(errors, [])
            b.close()

    def test_the_dashboard_says_when_backups_have_stopped(self):
        import json

        state = Path(self.srv.app.hub.cfg.data_dir) / "schedule.json"
        before = state.read_bytes() if state.exists() else None
        state.write_text(json.dumps({"jobs": {"backup": {"at": "2030-06-15T03:00:00+00:00", "state": "failed", "ok_at": "2020-06-10T03:00:00+00:00",
                                                          "error": "RuntimeError: No space left on device (os error 28)"}}}))
        try:
            with sync_playwright() as p:
                b, ctx, page, errors = self.page(p)
                page.goto(self.base + "/#/dashboard")
                text = page.wait_for_selector("#view [data-backup-warning]").inner_text()
                self.assertIn("last backed up", text)
                self.assertIn("The last try failed: No space left on device", text)
                path = "/home/someone/" + "HouseholdPapersAndReceipts2030/" * 3 + "receipts"
                row = json.loads(state.read_text())
                row["jobs"]["backup"]["error"] = f"RuntimeError: symlink refused: {path}"
                state.write_text(json.dumps(row))
                page.set_viewport_size({"width": 320, "height": 640})
                page.reload()
                banner = page.wait_for_selector("#view [data-backup-warning]")
                self.assertTrue(banner.evaluate("""b => { const r = document.createRange(); r.selectNodeContents(b);
                    const box = b.getBoundingClientRect(); return [...r.getClientRects()].every(x => x.left >= box.left && x.right <= box.right + 0.5 && x.right <= innerWidth); }"""),
                    "the whole path can be read on a small phone")
                page.goto(self.base + "/#/networth")
                page.wait_for_selector("#view [data-backup-warning]", state="detached")
                self.assertEqual(errors, [])
                b.close()
        finally:
            state.write_bytes(before) if before is not None else state.unlink()

    def test_upload_a_bank_file_and_pick_a_layout(self):
        banks = Path(__file__).parent / "data" / "banks"
        import json
        from datetime import datetime, timezone
        at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()  # a worker is running, so the app leaves files to it
        (Path(self.srv.app.hub.cfg.data_dir) / "schedule.json").write_text(json.dumps({"jobs": {"uploads": {"at": at}}}))
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            page.goto(self.base + "/#/connections"); page.wait_for_selector(".card.add-file")
            n0 = len(page.query_selector_all(".card.bank"))
            self.assertEqual(page.get_attribute(".card.add-bank", "aria-disabled"), "true", "no link helper: Add a bank is off")
            self.assertIsNone(page.get_attribute(".card.add-file", "aria-disabled"), "upload works without Plaid")
            page.click(".card.add-file"); page.wait_for_selector("#bf-file")
            self.assertIn("usually under Statements or Export", page.inner_text(".sheet"))
            page.set_input_files("#bf-file", str(banks / "ofx-qfx" / "statement.ofx"))
            page.click(".sheet button[type=submit]")
            page.wait_for_selector("[data-file-busy=queued]:has-text('Importing')")
            self.worker()
            page.wait_for_selector("[data-file-done]", timeout=15000)
            self.assertEqual(page.inner_text("[data-file-done]"), "39 transactions added · 0 updated · 0 already here · 1 account")
            page.wait_for_function("(n) => document.querySelectorAll('.card.bank').length > n", arg=n0, timeout=15000)
            page.click("[data-file-again]"); page.wait_for_selector("#bf-file")
            page.set_input_files("#bf-file", str(banks / "bank-no-header" / "statement.csv"))
            self.assertTrue(page.locator("#bf-account").evaluate("el => el.required"))
            page.fill("#bf-account", "Daily")
            page.click(".sheet button[type=submit]"); page.wait_for_selector("[data-file-busy=queued]")
            self.worker()
            page.wait_for_selector("[data-file-error]", timeout=15000)
            self.assertIn("couldn't tell how this CSV is laid out", page.inner_text("[data-file-error]"))
            self.assertIn("Positional no header", page.eval_on_selector_all("#bf-preset option", "os => os.map(o => o.textContent)"))
            page.select_option("#bf-preset", "positional-no-header")
            page.click(".sheet button[type=submit]"); page.wait_for_selector("[data-file-busy=queued]")
            self.worker()
            page.wait_for_selector("[data-file-done]", timeout=15000)
            self.assertIn("39 transactions added", page.inner_text("[data-file-done]"))
            self.assertIn("New account created", page.inner_text(".sheet"))
            self.assertIn("Daily", page.inner_text(".sheet"))
            page.wait_for_selector(".card.bank:has-text('Daily')", timeout=15000)
            page.click("[data-file-again]")
            self.assertEqual(page.locator("#bf-account").evaluate("el => Array.from(el.list.options, o => o.value)").count("Daily"), 1)
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SimpleFinSetupUI(_Server):
    """Connect with SimpleFIN on Connections: the token sealed in the page (or, on plain http, sent to be sealed on
    the server), opened by the real sync helper, claimed at a stand-in bridge, and its accounts synced."""

    @classmethod
    def setUpClass(cls):
        import base64
        from tests.test_sources_simplefin import FakeBridge
        super().setUpClass()
        cls.bridge = FakeBridge().start()
        cls.token = base64.urlsafe_b64encode(f"{cls.bridge.url}/simplefin/claim/demo".encode()).decode().rstrip("=")
        cfg = cls.srv.app.hub.cfg
        from unittest import mock
        keys = Path(cls.tmp.name) / "keys"
        own = {"MONEYHUB_BANK_KEY_FILE": str(keys / "bank.key"), "MONEYHUB_SYNC_STATE_DIR": str(keys),
               "MONEYHUB_HELPER_DIR": str(Path(cls.tmp.name) / "helper"), "MONEYHUB_DATA_DIR": str(cfg.data_dir),
               "MONEYHUB_TEST_LOOPBACK_BANKS": "1"}
        cls.env = mock.patch.dict(os.environ, own)
        cls.env.start()
        binary = os.environ.get("MONEYHUB_TEST_NATIVE_BIN")
        cls.stop, cls.proc = threading.Event(), None
        if binary:
            import subprocess
            env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
            env.update(own, MONEYHUB_BANK_DB=str(cfg.bank_db), MONEYHUB_NOTIFIER="none", HOME=cls.tmp.name)
            cls.proc = subprocess.Popen([binary, "sync", "--watch"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            from moneyhub_oss import cli
            from moneyhub_oss.sources import setup
            helper = setup.Helper(cfg)

            def run():
                while not cls.stop.wait(0.3):
                    for source in helper.tick():
                        cli._sync_once(cfg, source)
            threading.Thread(target=run, daemon=True).start()
        deadline = time.monotonic() + 30
        while not (Path(cls.tmp.name) / "helper" / "helper.json").exists():
            assert time.monotonic() < deadline, "the sync helper did not start"
            time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.stop.set()
        if cls.proc:
            cls.proc.terminate(); cls.proc.wait(10)
        cls.env.stop()
        cls.bridge.stop()
        super().tearDownClass()

    def test_connect_with_simplefin_then_replace_the_token_from_plain_http(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p)
            page.goto(self.base + "/#/connections"); page.wait_for_selector(".card.add-sf")
            self.assertIsNone(page.get_attribute(".card.add-sf", "aria-disabled"), "the helper is running")
            self.assertIn("A paid bridge service, run by someone else", page.inner_text(".card.add-sf"))
            page.click(".card.bank-key"); page.wait_for_selector("#bk-code")
            page.click("summary:has-text('Or copy the key on your server')")
            self.assertEqual(page.input_value("#bk-cmd"), "plainbook bank-key --show")
            page.click("#bk-saved"); page.wait_for_selector(".card.add-sf")
            page.wait_for_function("() => !document.querySelector('.card.bank-key')")
            page.click(".card.add-sf"); page.wait_for_selector("#k-setup_token")
            self.assertIn("SimpleFIN Bridge is a paid service run by someone else", page.inner_text(".sheet"))
            self.assertEqual(page.query_selector_all(".key-via"), [], "a secure page seals without asking")
            page.click(".key-how summary")
            self.assertIn("The web server only passes the locked keys on", page.inner_text(".key-how"))
            page.fill("#k-setup_token", self.token); page.click(".sheet button[type=submit]")
            page.wait_for_selector("[data-keys-done]", timeout=30000)
            self.assertIn("SimpleFIN is connected", page.inner_text("[data-keys-done]"))
            page.click(".sheet [data-act=close]")
            deadline = time.monotonic() + 30
            while not page.query_selector(".card.bank:has-text('Demo Bank')"):
                self.assertLess(time.monotonic(), deadline, "the SimpleFIN accounts never arrived")
                page.wait_for_timeout(500); page.reload(); page.wait_for_selector(".card.add-sf")
            self.assertIn("Connected", page.inner_text(".card.add-sf"))
            claims = self.bridge.claims
            plain = ctx.new_page()
            plain.on("pageerror", lambda e: errors.append(str(e)))
            plain.add_init_script("Object.defineProperty(window, 'isSecureContext', { value: false })")
            plain.goto(self.base + "/#/connections"); plain.wait_for_selector(".card.add-sf")
            plain.click(".card.add-sf"); plain.wait_for_selector(".key-via")
            self.assertIn("Send the keys to your server to lock them there", plain.inner_text(".key-via"))
            plain.check(".key-via input[value=cli]")
            self.assertTrue(plain.is_disabled(".sheet button[type=submit]"))
            self.assertTrue(plain.is_visible("[data-key-cli]"))
            plain.check(".key-via input[value=server]")
            plain.fill("#k-setup_token", self.token); plain.fill("#k-current", "not the old one")
            plain.click(".sheet button[type=submit]")
            plain.wait_for_selector("[data-keys-error]", timeout=30000)
            self.assertIn("enter the current ones too", plain.inner_text("[data-keys-error]"))
            plain.click("[data-keys-again]"); plain.wait_for_selector(".key-via")
            plain.check(".key-via input[value=server]")
            plain.fill("#k-setup_token", self.token); plain.fill("#k-current", self.token)
            plain.click(".sheet button[type=submit]")
            plain.wait_for_selector("[data-keys-done]", timeout=30000)
            self.assertEqual(self.bridge.claims, claims + 1)
            self.assertEqual(errors, [])
            b.close()


class _InkAndPaper:
    engine = "chromium"
    BOXES = """() => ['.band', '.db-carousel', '.action', '.db-tiles', '.db-accts', '.tabs'].map(s => { const e = document.querySelector(s);
        if (!e) return null; const r = e.getBoundingClientRect(); return [s, Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]; })"""
    STATE = """() => ({ palette: document.documentElement.getAttribute('data-palette'),
        band: getComputedStyle(document.querySelector('.band')).backgroundImage,
        top: getComputedStyle(document.querySelector('.top')).backgroundColor,
        meta: document.querySelector('meta[name=theme-color]').content })"""

    def home(self, page, q=""):
        page.goto("about:blank"); page.goto(self.base + "/" + q + "#/dashboard"); page.wait_for_selector(".hero")
        page.wait_for_timeout(300)  # WebKit's first page of a run starts the page's slide-in late: measure after it
        page.wait_for_function("() => document.getAnimations().every((a) => a.playState === 'finished' || a.effect.getComputedTiming().endTime === Infinity)")
        return page.evaluate(self.STATE), page.evaluate(self.BOXES)

    def test_ink_and_paper_only(self):
        ink = {"light": ("#111111", "rgb(17, 17, 17)"), "dark": ("#000000", "rgb(0, 0, 0)")}
        for scheme in ("light", "dark"):
            with sync_playwright() as p:
                b, ctx, page, errors = self.page(p, self.engine, scheme)
                st, boxes = self.home(page)
                self.assertIsNone(st["palette"])
                self.assertEqual(st["meta"].upper(), ink[scheme][0], scheme)
                self.assertEqual(st["top"], ink[scheme][1], scheme)
                self.assertTrue(all(boxes), boxes)
                for q in ("?theme=a", "?theme=c", "?theme=e"):
                    with self.subTest(scheme=scheme, q=q):
                        self.assertEqual(self.home(page, q), (st, boxes))
                self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
                ctx.close(); b.close()
            self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class InkAndPaperChromium(_InkAndPaper, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class InkAndPaperWebKit(_InkAndPaper, _Server):
    engine = "webkit"


class _LinkTargets:
    engine = "chromium"
    SCREENS = ["#/dashboard", "#/transactions?category=dining", "#/spending", "#/spending?month=2030-05", "#/recurring", "#/more", "#/networth", "#/checks",
               "#/category?id=dining.restaurants", "#/category?id=dining&month=2030-05", "#/merchant?key=streamflix",
               "#/transactions", "#/spending?view=plan", "#/recurring?view=list", "#/recurring?view=subs", "#/recurring?view=all",
               "#/connections", "#/categories", "#/account?id=acc_chk_synthetic", "#/merchant?key=sunshine%20power"]
    TALL = """(a) => { const r = a.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        const hit = (y) => { const h = document.elementFromPoint(cx, y); return !!h && (h === a || a.contains(h)); };
        if (!hit(cy)) return 0;
        let lo = cy, hi = cy; while (lo > cy - 60 && hit(lo - 0.5)) lo -= 0.5; while (hi < cy + 60 && hit(hi + 0.5)) hi += 0.5;
        return hi - lo + 0.5; }"""
    HITS = """(tall) => { const top = document.querySelector('.top').getBoundingClientRect().bottom, tabs = document.querySelector('.tabs').getBoundingClientRect().top;
        const band = document.querySelector('.view > .band'), sticky = band && getComputedStyle(band).position === 'sticky' ? band : null;
        const out = [];
        for (const a of document.querySelectorAll('a[href], .search input')) {
          const r = a.getBoundingClientRect(), inTabs = !!a.closest('.tabs');
          if (!r.width || !r.height || r.left < 0 || r.right > innerWidth) continue;  // hidden, or scrolled out of a rail
          if (a.closest('details:not([open]) > :not(summary)')) continue;              // inside a closed disclosure (account groups)
          const c = r.top + r.height / 2;                                              // its 44 px pad, not just its box (a link
          const visibleTop = sticky && !sticky.contains(a) ? Math.max(top, sticky.getBoundingClientRect().bottom) : top;
          if (!inTabs && (Math.min(r.top, c - 22) < visibleTop || Math.max(r.bottom, c + 22) > tabs)) continue; // covered content is measured at another scroll
          out.push([(a.textContent || a.placeholder || '').trim().slice(0, 40), tall(a)]);
        }
        return out; }"""
    OVERLAP = """() => {
        const band = document.querySelector('.view > .band'), sticky = band && getComputedStyle(band).position === 'sticky' ? band : null;
        const CTRL = 'a[href], button, summary, input, select, textarea, [data-href], [data-sheet], [data-nav], [data-act], [data-teach], .chip';
        const hidden = (e) => { for (let d = e.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) { if (!d.open && !(d.querySelector(':scope > summary') || { contains: () => false }).contains(e)) return true; } return false; };
        const clip = (e) => { let r = e.getBoundingClientRect(), x0 = r.left, y0 = r.top, x1 = r.right, y1 = r.bottom;
          for (let p = e.parentElement; p; p = p.parentElement) { const cs = getComputedStyle(p);
            if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') { const q = p.getBoundingClientRect(); x0 = Math.max(x0, q.left); y0 = Math.max(y0, q.top); x1 = Math.min(x1, q.right); y1 = Math.min(y1, q.bottom); } }
          return [Math.max(x0, 0), Math.max(y0, sticky && !sticky.contains(e) ? sticky.getBoundingClientRect().bottom : 0), Math.min(x1, innerWidth), Math.min(y1, innerHeight)]; };
        const top = document.querySelector('.top').getBoundingClientRect().bottom, tabs = document.querySelector('.tabs').getBoundingClientRect().top;
        const ctrls = [...document.querySelectorAll(CTRL)].filter((e) => !hidden(e) && !e.closest('.top, .tabs')).map((e) => [e, clip(e)]).filter(([e, b]) => b[2] - b[0] > 0.5 && b[3] - b[1] > 0.5);
        const out = [];
        for (const a of document.querySelectorAll('.view a[href], .band a[href]')) {
          if (hidden(a)) continue;
          const visibleTop = sticky && !sticky.contains(a) ? Math.max(top, sticky.getBoundingClientRect().bottom) : top;
          const r = a.getBoundingClientRect(); if (!r.width || !r.height || r.top < visibleTop || r.bottom > tabs) continue;
          const ps = getComputedStyle(a, '::before'), padded = ps.content !== 'none' && ps.position === 'absolute';
          const px = (v) => parseFloat(v) || 0;
          const t = [r.left - (padded ? -px(ps.left) : 0), r.top - (padded ? -px(ps.top) : 0), r.right + (padded ? -px(ps.right) : 0), r.bottom + (padded ? -px(ps.bottom) : 0)];
          const tap = [Math.min(t[0], r.left), Math.min(t[1], r.top), Math.max(t[2], r.right), Math.max(t[3], r.bottom)];
          for (const [e, b] of ctrls) {
            if (e === a || e.contains(a) || a.contains(e)) continue;
            const w = Math.min(tap[2], b[2]) - Math.max(tap[0], b[0]), h = Math.min(tap[3], b[3]) - Math.max(tap[1], b[1]);
            if (w > 0.5 && h > 0.5) out.push([a.textContent.trim().slice(0, 30), (e.textContent || e.getAttribute('aria-label') || e.tagName).trim().slice(0, 30), Math.round(w), Math.round(h)]);
          }
        }
        return out; }"""
    CHIPS = """(tall) => [...document.querySelectorAll('.band .chip')].map((c) => { c.scrollIntoView({ inline: 'nearest', block: 'nearest' }); return [c.textContent.trim().slice(0, 30), tall(c)]; })"""
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 100, 6, 400

    def prepare(self, page, route):
        pass

    def open_sheet(self, page, tap):
        page.click(tap)

    def test_every_link_is_44px_tall_and_no_pad_covers_a_control(self):
        seen = chips = 0
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            for route in self.SCREENS:
                page.goto("about:blank"); self.prepare(page, route); page.goto(self.base + "/" + route); page.wait_for_selector(".card, .empty, .txl"); page.wait_for_timeout(600)
                y, end = 0, page.evaluate("document.documentElement.scrollHeight - innerHeight")
                while True:
                    page.evaluate(f"window.scrollTo(0, {y})"); page.wait_for_timeout(150)
                    for text, h in page.evaluate(f"({self.HITS})({self.TALL})"):
                        seen += 1
                        with self.subTest(screen=route, scroll=y, link=text):
                            self.assertGreaterEqual(h, 44, f"{text!r} takes a tap only {h} px tall")
                    for link, other, w, h in page.evaluate(self.OVERLAP):
                        with self.subTest(screen=route, scroll=y, link=link, covers=other):
                            self.fail(f"{link!r}'s tap area covers {other!r} ({w}x{h} px)")
                    if y >= end:
                        break
                    y = min(end, y + 500)
                page.evaluate("window.scrollTo(0, 0)"); page.wait_for_timeout(150)
                for text, h in page.evaluate(f"({self.CHIPS})({self.TALL})"):
                    chips += 1
                    with self.subTest(screen=route, chip=text):
                        self.assertGreaterEqual(h, 44, f"chip {text!r} takes a tap only {h} px tall")
            ctx.close(); b.close()
        self.assertGreater(seen, self.MIN_LINKS)
        self.assertGreaterEqual(chips, self.MIN_CHIPS)
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class LinkTargetsChromium(_LinkTargets, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class LinkTargetsWebKit(_LinkTargets, _Server):
    engine = "webkit"


class _ControlTargets(_LinkTargets):
    test_every_link_is_44px_tall_and_no_pad_covers_a_control = None
    CTRL = "a[href], button, summary, select, input:not([type=hidden]), textarea, [data-href], [data-sheet], [data-nav], [data-act], [data-pick], [data-toggle]"
    WIDE = """(a) => { const r = a.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        const hit = (x) => { const h = document.elementFromPoint(x, cy); return !!h && (h === a || a.contains(h)); };
        if (!hit(cx)) return 0;
        let lo = cx, hi = cx; while (lo > cx - 60 && hit(lo - 0.5)) lo -= 0.5; while (hi < cx + 60 && hit(hi + 0.5)) hi += 0.5;
        return hi - lo + 0.5; }"""
    SIZES = """([sel, scope, tall, wide]) => { const root = scope ? document.querySelector(scope) : document;
        const band = scope ? document.querySelector(scope + ' > .sheet-head') : document.querySelector('.view > .band'), sticky = band && getComputedStyle(band).position === 'sticky' ? band : null;  // rows scroll under a pinned band or sheet title
        const sr = scope ? root.getBoundingClientRect() : null;  // a sheet scrolls inside itself: measure what it shows
        const top = scope ? Math.max(0, sr.top) : document.querySelector('.top').getBoundingClientRect().bottom;
        const tabs = scope ? Math.min(innerHeight, sr.bottom) : document.querySelector('.tabs').getBoundingClientRect().top;
        const out = [];
        for (const a of root.querySelectorAll(sel)) {
          if (((e) => { for (let d = e.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) { if (!d.open && !(d.querySelector(':scope > summary') || { contains: () => false }).contains(e)) return true; } return false; })(a)) continue;
          if (a.matches('input[type=checkbox]') && a.id && document.querySelector(`label[for="${a.id}"]`)) continue;  // its label is the target
          const r = a.getBoundingClientRect(), fixed = !!a.closest('.tabs, .top');
          if (!r.width || !r.height || r.left < 0 || r.right > innerWidth) continue;
          const c = r.top + r.height / 2;  // its 44 px pad must be clear of the header and the tab bar too (measured at another scroll)
          const visibleTop = sticky && !sticky.contains(a) ? Math.max(top, sticky.getBoundingClientRect().bottom) : top;
          if (!scope && !fixed && (Math.min(r.top, c - 22) < visibleTop || Math.max(r.bottom, c + 22) > tabs)) continue;
          if (scope && (r.top < visibleTop || r.bottom > tabs)) continue;
          if (getComputedStyle(a).visibility === 'hidden') continue;
          out.push([(a.getAttribute('aria-label') || a.textContent || a.placeholder || a.tagName).trim().replace(/\\s+/g, ' ').slice(0, 40), tall(a), wide(a)]);
        }
        return out; }"""
    OVERLAP_ALL = """(scope) => {
        const root = scope ? document.querySelector(scope) : document;
        const band = scope ? document.querySelector(scope + ' > .sheet-head') : document.querySelector('.view > .band'), sticky = band && getComputedStyle(band).position === 'sticky' ? band : null;  // rows scroll under a pinned band or sheet title
        const CTRL = 'a[href], button, summary, input, select, textarea, [data-href], [data-sheet], [data-nav], [data-act], [data-teach], .chip';
        const hidden = (e) => { for (let d = e.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) { if (!d.open && !(d.querySelector(':scope > summary') || { contains: () => false }).contains(e)) return true; } return false; };
        const clip = (e) => { let r = e.getBoundingClientRect(), x0 = r.left, y0 = r.top, x1 = r.right, y1 = r.bottom;
          for (let p = e.parentElement; p; p = p.parentElement) { const cs = getComputedStyle(p);
            if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') { const q = p.getBoundingClientRect(); x0 = Math.max(x0, q.left); y0 = Math.max(y0, q.top); x1 = Math.min(x1, q.right); y1 = Math.min(y1, q.bottom); } }
          return [Math.max(x0, 0), Math.max(y0, sticky && !sticky.contains(e) ? sticky.getBoundingClientRect().bottom : 0), Math.min(x1, innerWidth), Math.min(y1, innerHeight)]; };
        const sr = scope ? root.getBoundingClientRect() : null;
        const top = scope ? Math.max(0, sr.top) : document.querySelector('.top').getBoundingClientRect().bottom, tabs = scope ? Math.min(innerHeight, sr.bottom) : document.querySelector('.tabs').getBoundingClientRect().top;
        const ctrls = [...root.querySelectorAll(CTRL)].filter((e) => !hidden(e) && (scope || !e.closest('.top, .tabs, .sheet-root, #sheet-root'))).map((e) => [e, clip(e)]).filter(([e, b]) => b[2] - b[0] > 0.5 && b[3] - b[1] > 0.5);
        const out = [];
        for (const a of root.querySelectorAll(scope ? 'a[href], button, summary' : '.view a[href], .band a[href], .view button, .band button, .view summary')) {
          if (hidden(a)) continue;
          const visibleTop = sticky && !sticky.contains(a) ? Math.max(top, sticky.getBoundingClientRect().bottom) : top;
          const r = a.getBoundingClientRect(); if (!r.width || !r.height || r.top < visibleTop || r.bottom > tabs) continue;
          const ps = getComputedStyle(a, '::before'), padded = ps.content !== 'none' && ps.position === 'absolute';
          const px = (v) => parseFloat(v) || 0;
          const t = [r.left - (padded ? -px(ps.left) : 0), r.top - (padded ? -px(ps.top) : 0), r.right + (padded ? -px(ps.right) : 0), r.bottom + (padded ? -px(ps.bottom) : 0)];
          const tap = [Math.min(t[0], r.left), Math.min(t[1], r.top), Math.max(t[2], r.right), Math.max(t[3], r.bottom)];
          for (const [e, b] of ctrls) {
            if (e === a || e.contains(a) || a.contains(e)) continue;
            const w = Math.min(tap[2], b[2]) - Math.max(tap[0], b[0]), h = Math.min(tap[3], b[3]) - Math.max(tap[1], b[1]);
            if (w > 0.5 && h > 0.5) out.push([(a.textContent || a.getAttribute('aria-label') || a.tagName).trim().slice(0, 30), (e.textContent || e.getAttribute('aria-label') || e.tagName).trim().slice(0, 30), Math.round(w), Math.round(h)]);
          }
        }
        return out; }"""
    SHEETS = [("#/dashboard", "[data-card=safe] .db-label .info"), ("#/dashboard", "#settings-btn"), ("#/dashboard", "#asof"), ("#/spending", ".row[data-sheet=reconcile]"), ("#/transactions", ".row[data-sheet=txn]"),
              ("#/merchant?key=streamflix", "[data-teach-open]"), ("#/spending", ".sp-row .info"), ("#/recurring", "[data-sheet=paydays]"),
              ("#/dashboard", "[data-card=net-worth] [data-sheet=net-worth]")]

    def check(self, page, route, scope=None):
        n = 0
        for text, h, w in page.evaluate(f"([s, sc]) => ({self.SIZES})([s, sc, {self.TALL}, {self.WIDE}])", [self.CTRL, scope]):
            n += 1
            with self.subTest(screen=route, sheet=scope, control=text):
                self.assertGreaterEqual(h, 44, f"{text!r} takes a tap only {h} px tall")
                self.assertGreaterEqual(w, 44, f"{text!r} takes a tap only {w} px wide")
        for ctl, other, w, h in page.evaluate(self.OVERLAP_ALL, scope):
            with self.subTest(screen=route, sheet=scope, control=ctl, covers=other):
                self.fail(f"{ctl!r}'s tap area covers {other!r} ({w}x{h} px)")
        return n

    def test_every_control_is_44px_and_no_pad_covers_another(self):
        seen = 0
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            for route in self.SCREENS:
                page.goto("about:blank"); self.prepare(page, route); page.goto(self.base + "/" + route); page.wait_for_selector(".card, .empty, .txl"); page.wait_for_timeout(600)
                y, end = 0, page.evaluate("document.documentElement.scrollHeight - innerHeight")
                while True:
                    page.evaluate(f"window.scrollTo(0, {y})"); page.wait_for_timeout(150)
                    seen += self.check(page, route)
                    if y >= end:
                        break
                    y = min(end, y + 500)
            for route, tap in self.SHEETS:
                page.goto("about:blank"); self.prepare(page, route); page.goto(self.base + "/" + route); page.wait_for_selector(".card, .empty, .txl"); page.wait_for_timeout(500)
                self.open_sheet(page, tap); page.wait_for_selector(".sheet"); page.wait_for_timeout(450)
                y, end = 0, page.evaluate("(() => { const s = document.querySelector('.sheet'); return s.scrollHeight - s.clientHeight; })()")
                while True:
                    page.evaluate(f"document.querySelector('.sheet').scrollTop = {y}"); page.wait_for_timeout(120)
                    seen += self.check(page, route, ".sheet")
                    if y >= end:
                        break
                    y = min(end, y + 300)
                page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            ctx.close(); b.close()
        self.assertGreater(seen, self.MIN_CONTROLS)
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ControlTargetsChromium(_ControlTargets, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class ControlTargetsWebKit(_ControlTargets, _Server):
    engine = "webkit"


def money(cents: int) -> str:
    v = Decimal(abs(cents)) / 100
    s = f"{v:,.2f}" if v < 1000 else f"{int(v.quantize(Decimal('1'), rounding=ROUND_HALF_UP)):,}"
    return ("−" if cents < 0 else "") + "$" + s


def _short(iso: str) -> str:
    return f"{MON[int(iso[5:7]) - 1]} {int(iso[8:10])}"


class _Figures:
    engine = "chromium"

    def txt(self, page, sel):
        return page.inner_text(sel).replace("≈", "").replace(" ", " ").strip()

    def meter(self, page, sel):
        return page.evaluate("(s) => { const m = document.querySelector(s); return m ? [+m.dataset.v, +m.dataset.max] : null; }", sel)

    def go(self, page, route, wait=".card"):
        page.goto("about:blank"); page.goto(self.base + "/" + route); page.wait_for_selector(wait); page.wait_for_timeout(400)

    def test_figures_tie_to_the_api(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            h = self.api("GET", "/api/home")
            s, m, nw = h["safe"], h["month"], h["net_worth"]
            self.go(page, "#/dashboard", "[data-card=safe] .hero")
            self.assertEqual(self.txt(page, "[data-card=safe] .hero"), money0(s["safe_cents"]))
            self.assertEqual(self.txt(page, "[data-legend=safe] [data-n=bills_count]"), str(s["bills_count"]))
            self.assertEqual(self.txt(page, "[data-legend=safe] [data-n=bills_cents]"), money0(max(0, s["bills_cents"])))
            if s["payday_known"]:
                self.assertEqual(self.txt(page, "[data-card=safe] .legend .end b"), _short(s["until"]))
            bills, free, short = max(0, s["bills_cents"]), max(0, s["safe_cents"]), max(0, -s["safe_cents"])
            est = min(bills - short, sum(max(0, x["amount_cents"]) for x in s["bills"] if x.get("estimate")))
            want = [(c, v) for c, v in (("bills", bills - short - est), ("bills-est", est), ("short", short), ("free", free)) if v > 0]
            got = page.evaluate("[...document.querySelectorAll('[data-card=safe] .split i')].map(i => [i.className, parseFloat(i.style.flexGrow)])")
            self.assertEqual(got, [[c, float(v)] for c, v in want])
            if h["action"] and h["action"]["kind"] == "checks":
                self.assertEqual(self.txt(page, ".action .t"), f"{h['checks_count']} to confirm")
            today = h["meta"]["today"]
            ups = sorted([u for u in self.api("GET", "/api/recurring")["upcoming"] if u["date"] >= today or u.get("late")], key=lambda u: u["date"])[:6]
            self.assertEqual([x.replace("≈", "") for x in page.eval_on_selector_all(".db-tile[data-teach] .db-ta", "els => els.map(e => e.textContent)")],
                             [money(u["amount_cents"]) for u in ups])
            self.assertEqual(self.txt(page, ".db-more [data-k=month]"), money0(m["spent_cents"]))
            if not m["has_plan"] and m["typical_cents"]:
                self.assertIn(f"typical {money0(m['typical_cents'])}", self.txt(page, ".db-more .row:has([data-k=month]) .s"))
            self.assertEqual(self.txt(page, ".db-more [data-k=cash]"), money0(nw["cash_cents"]))
            cash = h["cash_history"]
            if len(cash) > 30:
                dlt = cash[-1]["cents"] - cash[-31]["cents"]
                self.assertEqual(self.txt(page, ".db-more .row:has([data-k=cash]) .delta"), ("▲ " if dlt > 0 else "▼ " if dlt < 0 else "= ") + money0(abs(dlt)))
            self.assertEqual(self.txt(page, ".db-acct[data-k=cards] .amt"), money0(nw["cards_cents"]))
            self.assertEqual(self.txt(page, "[data-card=net-worth] .hero"), money0(nw["total_cents"]))
            sp = self.api("GET", "/api/spend")
            tot = sp["totals"]; cur = next(r for r in sp["table"] if r["month"] == sp["current"])
            self.go(page, "#/spending?period=month", ".sp-ring .t-hero")
            self.assertEqual(self.txt(page, ".sp-ring .t-hero"), money0(cur["spend_cents"]))
            self.assertEqual(page.get_attribute(".sp-tile.on", "data-at"), sp["current"] + "-01")
            page.evaluate("document.querySelectorAll('details').forEach((d) => { d.open = true; })")
            if tot["typical_cents"]:
                self.assertEqual(self.txt(page, "[data-k=typical] .k-n"), money0(tot["typical_cents"]))
            if tot["last_full_cents"] is not None:
                self.assertEqual(self.txt(page, "[data-k=last] .k-n"), money0(tot["last_full_cents"]))
            if tot["projection_cents"] and tot["day"] >= 5:
                self.assertEqual(self.txt(page, "[data-k=pace] .k-n"), money0(tot["projection_cents"]))
                if tot["typical_cents"]:
                    dlt = tot["projection_cents"] - tot["typical_cents"]
                    self.assertEqual(self.txt(page, "[data-k=pace] .delta"), ("▲ " if dlt > 0 else "▼ ") + money0(abs(dlt)))
            mover = next((i for i in self.api("GET", "/api/insights") if i["kind"] == "mover"), None)
            if mover:
                import re
                mm = re.match(r"^(.+?) is (\S+) (above|below) its usual", mover["text"])
                self.assertEqual(self.txt(page, ".mover .delta"), ("▲ " if mm.group(3) == "above" else "▼ ") + mm.group(2))
                self.assertEqual(page.inner_text(".mover .eyebrow").strip().lower(), mm.group(1).lower())
            rec = self.api("GET", "/api/recurring"); sm = rec["summary"]
            self.go(page, "#/recurring", ".coming")
            added = sum(b.get("amount_cents") or 0 for b in rec["bills"] if not b["matched"] and b.get("active") is not False
                        and not b.get("ended") and b.get("kind") != "subscription")
            self.assertEqual(self.txt(page, "[data-k=bills-month] .stat-mo"), money_cents(sm["bills_monthly_cents"] + added))
            self.assertEqual(self.txt(page, "[data-k=subs] .stat-mo"), money_cents(sm["subs_monthly_cents"]))
            self.assertIn(f"Subscriptions · {sm['subs_count']}", self.txt(page, "[data-k=subs]"))
            self.go(page, "#/recurring?view=list", ".hero-card .hero")
            self.assertEqual(self.txt(page, ".hero-card .hero").split(), [str(sm["matched"]), "of", str(sm["listed"])])
            self.assertEqual(page.eval_on_selector_all("[data-legend=list] b", "els => els.map(e => +e.textContent)"),
                             [sm["matched"], sm["manual"]] + ([sm["unlisted"]] if sm["unlisted"] else []))
            self.go(page, "#/recurring?view=subs", "[data-k=subscriptions]")
            self.assertEqual(self.txt(page, "[data-k=subs-month]"), money_cents(sm["subs_monthly_cents"]) + " a month")
            self.assertEqual(self.txt(page, "[data-k=subs-count]"), str(sm["subs_count"]))
            ac = self.api("GET", "/api/accounts"); u = ac["utilization"]; anw = ac["net_worth"]
            self.go(page, "#/networth", ".hero-card .hero")
            self.assertEqual(self.txt(page, ".hero-card .hero"), money0(anw["total_cents"]))
            self.go(page, "#/networth", ".mo-accts[data-group='Cash']")
            self.assertIn(money0(anw["cash_cents"]), self.txt(page, ".eyebrow-row:has(+ .mo-accts[data-group='Cash'])"))
            self.go(page, "#/networth", ".mo-accts[data-group='Credit cards']")
            self.assertIn(money0(anw["cards_cents"]), self.txt(page, ".eyebrow-row:has(+ .mo-accts[data-group='Credit cards'])"))
            if u["cards"]:
                self.assertEqual(self.txt(page, ".nw-utilization .total"), f"{u['pct']}%")
                self.assertEqual(self.meter(page, ".nw-utilization .meter"), [round(min(u["pct"], 100)), 100])
                pay = max(0, u["balance_cents"] - int(u["limit_cents"] * .3))
                self.assertEqual(self.txt(page, ".nw-paydown"), f"Pay {money(pay)} to reach 30%")
            ch = self.api("GET", "/api/checks"); pr = ch["progress"]
            self.go(page, "#/checks", ".hero-card .hero")
            if pr["total_cents"]:
                self.assertEqual(self.txt(page, ".hero-card .hero"), money0(pr["done_cents"]))
                self.assertEqual(self.meter(page, ".hero-card .meter"), [pr["done_cents"], pr["total_cents"]])
                self.assertEqual(page.eval_on_selector_all(".hero-card .meter-ends b", "els => els.map(e => e.textContent)"),
                                 ([str(ch["count"])] if ch["count"] else []) + [money0(pr["total_cents"])])
            cat = self.api("GET", "/api/category/dining"); n, st = cat["node"], cat["stats"]
            self.go(page, "#/category?id=dining&open=1", ".hero-card .hero")
            self.assertEqual(self.txt(page, ".hero-card .hero"), money0(n["this_month_cents"]))
            if n["typical_cents"]:
                self.assertEqual(self.meter(page, ".hero-card .meter"), [n["this_month_cents"], max(n["this_month_cents"], n["typical_cents"])])
                self.assertEqual(self.txt(page, "[data-k=typical] .k-n"), money0(n["typical_cents"]))
            self.assertEqual(self.txt(page, "[data-k=year] .k-n"), money0(st["this_year_cents"]))
            self.assertEqual(self.txt(page, "[data-k=all] .k-n"), money0(st["all_time_cents"]))
            self.assertEqual(self.txt(page, "[data-k=count] .k-n"), str(st["count"]))
            mer = self.api("GET", "/api/merchant/streamflix"); mst = mer["stats"]
            self.go(page, "#/merchant?key=streamflix", ".hero-card .hero")
            self.assertEqual(self.txt(page, "[data-k=year] .k-n"), money0(mst["this_year_cents"]))
            self.assertEqual(self.txt(page, "[data-k=all] .k-n"), money0(mst["all_time_cents"]))
            self.assertEqual(self.txt(page, "[data-k=count] .k-n"), str(mst["count"]))
            self.api("POST", "/api/plan/suggest", body={})
            m = self.api("GET", "/api/home")["month"]
            self.go(page, "#/dashboard", ".sp-plan")
            self.assertEqual(self.txt(page, ".db-more .row:has([data-k=month]) .s"), f"{money0(abs(m['left_cents']))} {'left in plan' if m['left_cents'] >= 0 else 'over plan'}")
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FiguresChromium(_Figures, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class FiguresWebKit(_Figures, _Server):
    engine = "webkit"


class _Layout:
    engine = "chromium"
    ROUTES = _LinkTargets.SCREENS
    SHEETS = [("#/dashboard", "[data-card=safe] .db-label .info"), ("#/dashboard", "#settings-btn"), ("#/dashboard", "#asof"), ("#/transactions", ".row[data-sheet=txn]"), ("#/spending", ".row[data-sheet=reconcile]"),
              ("#/dashboard", "[data-sheet=changed]")]
    CHECK = """(sheet) => {
        const out = [];
        if (document.documentElement.scrollWidth > document.documentElement.clientWidth + 1) out.push('horizontal overflow');
        const root = sheet ? document.querySelector('.sheet') : document.querySelector('#view');
        const scrollers = '.rail, .chips, .tablewrap, .mhc, .cs-list, .db-carousel, .db-tiles';
        for (const e of root.querySelectorAll('.hero, .k-n, .up-amt, .amt, .big, .k-l, .hero-label, h2.section, .band-title, .eyebrow, .qtitle, .legend > *, .delta, .sheet-head .title, .btn, .tbtn, .chip, .seg button, .tchip, .meter-ends')) {
          const r = e.getBoundingClientRect(); if (!r.width) continue;
          if (((e) => { for (let d = e.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) { if (!d.open && !(d.querySelector(':scope > summary') || { contains: () => false }).contains(e)) return true; } return false; })(e)) continue;
          if (e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible') out.push('cut off: ' + e.className + ' ' + e.textContent.trim().slice(0, 30));
          if (!e.closest(scrollers) && (r.right > innerWidth + 0.5 || r.left < -0.5)) out.push('off screen: ' + e.className + ' ' + e.textContent.trim().slice(0, 30));
        }
        for (const e of root.querySelectorAll('.row .s, .row .eb, .k-s, .up-card .eb, .db-tw, .hero-sub, .meter-ends')) {
          const r = e.getBoundingClientRect(); if (!r.width || !/[0-9]/.test(e.textContent)) continue;
          if (((e) => { for (let d = e.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) { if (!d.open && !(d.querySelector(':scope > summary') || { contains: () => false }).contains(e)) return true; } return false; })(e)) continue;
          if (e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible') out.push('cut off: ' + e.className + ' ' + e.textContent.trim().replace(/\\s+/g, ' ').slice(0, 40));
        }
        if (!sheet) {
          window.scrollTo(0, document.documentElement.scrollHeight);
          const tabs = document.querySelector('.tabs').getBoundingClientRect().top;
          const last = [...document.querySelectorAll('#view > *')].filter((e) => e.getBoundingClientRect().height > 0).pop();
          if (last && last.getBoundingClientRect().bottom > tabs + 0.5) out.push('under the tab bar: ' + last.className);
          window.scrollTo(0, 0);
        } else {
          const s = document.querySelector('.sheet'); if (s.scrollWidth > s.clientWidth + 1) out.push('sheet overflows');
        }
        return out; }"""

    EXTRA = None
    prepare = _LinkTargets.prepare
    open_sheet = _LinkTargets.open_sheet

    def test_no_overflow_no_clipping_nothing_under_the_tab_bar(self):
        from tests.native_browser_fixture import ensure_native
        ensure_native(type(self))
        n = 0
        for width, height in ((390, 844), (430, 932)):
            for scheme in ("light", "dark"):
                with sync_playwright() as p:
                    b = _launch(p, self.engine)
                    ctx = b.new_context(viewport={"width": width, "height": height}, device_scale_factor=2, is_mobile=True, has_touch=True, color_scheme=scheme)
                    page = ctx.new_page()
                    errors = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    for route in self.ROUTES:
                        page.goto("about:blank"); self.prepare(page, route); page.goto(self.base + "/" + route); page.wait_for_selector(".card, .empty, .txl"); page.wait_for_timeout(450)
                        n += 1
                        for problem in page.evaluate(self.CHECK, False) + (page.evaluate(self.EXTRA, False) if self.EXTRA else []):
                            with self.subTest(width=width, scheme=scheme, screen=route):
                                self.fail(problem)
                    for route, tap in self.SHEETS:
                        page.goto("about:blank"); self.prepare(page, route); page.goto(self.base + "/" + route); page.wait_for_selector(".card, .empty, .txl"); page.wait_for_timeout(400)
                        self.open_sheet(page, tap); page.wait_for_selector(".sheet"); page.wait_for_timeout(400)
                        n += 1
                        for problem in page.evaluate(self.CHECK, True) + (page.evaluate(self.EXTRA, True) if self.EXTRA else []):
                            with self.subTest(width=width, scheme=scheme, sheet=f"{route} {tap}"):
                                self.fail(problem)
                        page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
                    ctx.close(); b.close()
                    self.assertEqual(errors, [], (width, scheme))
        self.assertEqual(n, 4 * (len(self.ROUTES) + len(self.SHEETS)))


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class LayoutChromium(_Layout, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class LayoutWebKit(_Layout, _Server):
    engine = "webkit"


class _RoutedEdges:
    engine = "chromium"

    def test_bill_action_keeps_the_estimate_cue_on_cash_after(self):
        import json
        from datetime import date, timedelta
        from moneyhub_oss import engine
        h = self.api("GET", "/api/home")
        s = h["safe"]
        est = next((b for b in s["bills"] if b.get("estimate")), None)
        if est is None:
            plan = self.api("GET", "/api/planner")
            row = next(r for c in plan["columns"] for r in c["bills"] if r["estimate"])
            est = {"merchant": row["label"], "date": row["date"], "amount_cents": row["amount_cents"], "bill_cents": row["amount_cents"],
                   "covered_cents": 0, "late": False, "estimate": True, "bill_id": row["bill_id"], "basis": "from your list"}
            s["bills_cents"] += est["amount_cents"]
            s["safe_cents"] -= est["amount_cents"]
            s["bills"].append(est)
        due = (date.fromisoformat(AS_OF) + timedelta(days=1)).isoformat()
        bill = dict(est, date=due)
        s["bills"] = [bill] + [b for b in s["bills"] if b is not est]
        after = engine.cash_after(s, due)
        h["checks_count"] = 0
        h["action"] = {"kind": "bill", "text": f"{bill['merchant']} ({engine._fmt(bill['amount_cents'])}) comes out tomorrow; cash after it is {engine._fmt(after)} (estimate)", "link": "#/recurring"}
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            page.route("**/api/home*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(h)))
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".card.action"); page.wait_for_timeout(300)
            fig = page.query_selector(".action .s b")
            self.assertIsNotNone(fig, page.inner_text(".card.action"))
            self.assertIsNotNone(fig.query_selector(".est"), "the cash-after figure must carry the estimate cue: " + fig.inner_html())
            self.assertEqual(fig.inner_text().replace("≈", "").strip(), engine._fmt(after))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_your_list_keeps_the_list_amount_beside_an_auto_note(self):
        import json
        rec = self.api("GET", "/api/recurring")
        bill = next(x for x in rec["bills"] if x["matched"] and x["label"].startswith("Water"))
        bill["amount_cents"] = 21000
        bill["note_auto"] = "your amount differs from the typical charge"
        worst = next(x for x in rec["bills"] if x["matched"] and x is not bill)
        worst.update(amount_cents=25000, due_day=3, real_due_day=12, real_variable=True,
                     note_auto="moved: the old charge stopped; now X since 2030-01-01; your list says day 3; the bank shows day 12; your amount differs from the typical charge")
        cut = """(row) => [...row.querySelectorAll('.s, .eb, .t, .amt')].filter((e) => e.scrollWidth > e.clientWidth + 1 && !e.matches('.t')).map((e) => e.className + ': ' + e.textContent.trim())"""
        for width, height in ((390, 844), (430, 932)):
            with sync_playwright() as p:
                b = _launch(p, self.engine)
                ctx = b.new_context(viewport={"width": width, "height": height}, device_scale_factor=2, is_mobile=True, has_touch=True)
                page = ctx.new_page(); errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.route("**/api/recurring", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(rec)))
                page.goto(self.base + "/#/recurring?view=list"); page.wait_for_selector(".card.list .row"); page.wait_for_timeout(300)
                row = page.locator(".card.list .row", has_text=bill["label"]).first
                meta = row.locator(".s").inner_text()
                self.assertIn("list $210.00", meta)
                self.assertTrue(row.locator(".s").get_by_text("list $210.00").is_visible())
                self.assertIn(f"day {bill['real_due_day']}", meta)
                self.assertEqual("varies" in meta, bool(bill["real_variable"]))
                self.assertNotIn(bill["note_auto"], row.inner_text())
                self.assertEqual(row.locator(".amt").inner_text().strip(), money(-bill["real_amount_cents"]))
                wrow = page.locator(".card.list .row", has_text=worst["label"]).first
                self.assertEqual(wrow.locator(".s").inner_text().split(" · "), ["moved", "list $250.00", "day 3 → 12", "varies"])
                for r in (row, wrow):
                    self.assertEqual(r.evaluate(cut), [], (width, r.inner_text()))
                self.assertEqual(page.evaluate("[...document.querySelectorAll('.billlist .row .s, .billlist .row .eb')].filter((e) => e.scrollWidth > e.clientWidth + 1).map((e) => e.textContent)"), [], width)
                ctx.close(); b.close()
                self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class RoutedEdgesChromium(_RoutedEdges, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class RoutedEdgesWebKit(_RoutedEdges, _Server):
    engine = "webkit"


RECEIPT_PHOTO = Path(__file__).resolve().parent / "data" / "receipt-synthetic.jpg"
RECEIPT_SCREENS = ["#/dashboard", "#/receipts", "#/receipts?empty=1"] + [f"#/receipt?id={i}" for i in range(1, 11)] + ["#/checks"]
RECEIPT_SHEETS = [("#/receipts", ".band .info"), ("#/receipt?id=1", ".rhead .info"), ("#/receipt?id=1", ".rsplit .info"), ("#/receipt?id=2", ".rmatch .info"),
                  ("#/receipt?id=4", ".ritem[data-sheet=item]"), ("#/receipt?id=4", "[data-act=r-delete]"), ("#/receipt?id=1", "[data-act=r-delete]"),
                  ("#/receipt?id=1", ".rphoto"), ("#/receipts", "upload:415"), ("#/receipts", "upload:ok")]


class _ReceiptsServer(_Server):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF
        c = fixture.build(root / "money.sqlite", date.fromisoformat(AS_OF))
        cfg = Config(bank_db=root / "money.sqlite", data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=True, receipts_min_free_mb=1)
        cls.srv = make_server(cfg)
        fixture.seed_hub(cls.srv.app.hub, c["payday_anchor"])
        cls.hub = cls.srv.app.hub
        cls.ids = fixture.seed_receipts(cls.hub, cfg.bank_db, date.fromisoformat(AS_OF), photo=RECEIPT_PHOTO.read_bytes())
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()


class _ReceiptScreens:
    SCREENS = ROUTES = RECEIPT_SCREENS
    SHEETS = RECEIPT_SHEETS
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 12, 0, 150
    CTRL = _ControlTargets.CTRL + ", [role=button], label[for]"
    EXTRA = """(sheet) => {
        const out = [], root = sheet ? document.querySelector('.sheet') : document.querySelector('#view');
        for (const r of root.querySelectorAll('.row')) { const h = r.getBoundingClientRect().height; if (h && h < 55.5) out.push('row under 56 px: ' + Math.round(h) + ' ' + r.textContent.trim().slice(0, 30)); }
        const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        for (let n = w.nextNode(); n; n = w.nextNode()) {
          const el = n.parentElement; if (!n.nodeValue.trim() || !el || !el.getClientRects().length || el.closest('svg, details:not([open]) > :not(summary)')) continue;
          const px = parseFloat(getComputedStyle(el).fontSize); if (px < 12.95) out.push('text under 13 px: ' + px + ' ' + n.nodeValue.trim().slice(0, 30));
        }
        for (const k of root.querySelectorAll('.kpis')) { const cols = getComputedStyle(k).gridTemplateColumns.split(' ').length; if (cols !== 2) out.push('tiles ' + cols + ' to a row'); }
        return out; }"""

    def prepare(self, page, route):
        page.unroute("**/api/receipts")
        if "empty=1" in route:
            page.route("**/api/receipts", lambda r: r.fulfill(status=200, content_type="application/json", body='{"items": [], "count": 0}'))

    def open_sheet(self, page, tap):
        if tap.startswith("upload:"):
            page.set_input_files("#receipt-file", str(RECEIPT_PHOTO) if tap == "upload:ok" else {"name": "note.jpg", "mimeType": "image/jpeg", "buffer": b"not a photo"})
            page.wait_for_selector("[data-upload-done], [data-upload-error]")
        else:
            page.click(tap)


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ReceiptLinkTargetsChromium(_ReceiptScreens, _LinkTargets, _ReceiptsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class ReceiptLinkTargetsWebKit(_ReceiptScreens, _LinkTargets, _ReceiptsServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ReceiptControlTargetsChromium(_ReceiptScreens, _ControlTargets, _ReceiptsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class ReceiptControlTargetsWebKit(_ReceiptScreens, _ControlTargets, _ReceiptsServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ReceiptLayoutChromium(_ReceiptScreens, _Layout, _ReceiptsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class ReceiptLayoutWebKit(_ReceiptScreens, _Layout, _ReceiptsServer):
    engine = "webkit"


def cents(c: int) -> str:
    v = Decimal(abs(c)) / 100
    return ("−" if c < 0 else "") + "$" + f"{v:,.2f}"


class _ReceiptFigures(_Figures):
    test_figures_tie_to_the_api = None

    def test_receipt_figures_tie_to_the_api(self):
        lst = self.api("GET", "/api/receipts")["items"]
        month = AS_OF[:7]
        counting = ("decoded", "linked", "pending_hint", "asked", "unmatched")
        mine = [r for r in lst if r["status"] in counting and (r["purchased_at"] or "")[:7] == month]
        to_check = sum(r["status"] in ("asked", "needs_look") for r in lst)
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.go(page, "#/dashboard", "[data-k=receipts]")
            self.assertEqual(self.txt(page, ".db-more [data-k=receipts]"), str(len(mine)))
            self.assertEqual(self.txt(page, ".db-more .row:has([data-k=receipts]) .s"), f"{to_check} to check" if to_check else "this month")
            self.go(page, "#/receipts", "#receipt-list")
            self.assertEqual(self.txt(page, "[data-k=r-check] .k-n"), str(to_check))
            self.assertEqual(self.txt(page, "[data-k=r-month] .k-n"), money(sum(r["total_cents"] for r in mine)))
            self.assertEqual(self.txt(page, "[data-k=r-month] .k-s"), f"{len(mine)} receipt{'s' if len(mine) != 1 else ''}")
            shown = {int(r.get_attribute("data-receipt")): r.query_selector(".s").inner_text() for r in page.query_selector_all("#receipt-list .row")}
            self.assertEqual(sorted(shown), sorted(r["id"] for r in lst))
            for r in lst:
                parts = shown[r["id"]].split(" · ")
                with self.subTest(receipt=r["id"]):
                    if r["total_cents"] is not None:
                        self.assertEqual(parts[1], cents(r["total_cents"]))
                    self.assertEqual(parts[-1], f"{r['item_count']} item{'s' if r['item_count'] != 1 else ''}" if r["item_count"] else f"{r['photos']} photo{'s' if r['photos'] != 1 else ''}")
            for rid in self.ids.values():
                r = self.api("GET", f"/api/receipts/{rid}")
                self.go(page, f"#/receipt?id={rid}", ".rhead")
                with self.subTest(receipt=rid):
                    self.assertEqual(self.txt(page, ".rhead .hero"), cents(r["total_cents"]) if r["total_cents"] is not None else str(len(r["files"])))
                    amts = [x.inner_text() for x in page.query_selector_all(".ritems .ritem .amt")]
                    self.assertEqual(amts, [cents((i["line_cents"] or 0) - (i["discount_cents"] or 0) + (i["tax_cents"] or 0)) for i in r["items"]])
                    ch = r["charge"]
                    if ch and ch["state"] == "linked":
                        legend = [(x.get_attribute("data-cents"), x.query_selector("b").inner_text()) for x in page.query_selector_all(".rsplit .legend [data-cents]")]
                        want = sorted(abs(p_["amount_cents"]) for p_ in ch["parts"]) if ch["parts"] else [abs(ch["amount_cents"])]
                        self.assertEqual(sorted(int(c) for c, _ in legend), want)
                        self.assertTrue(all(t == cents(int(c)) for c, t in legend), legend)
                        self.assertEqual(sum(want), abs(ch["amount_cents"]))
                        self.assertEqual(self.txt(page, ".rsplit [data-charge] .amt"), cents(ch["amount_cents"]))
                    if ch and ch["state"] == "pending_hint":
                        self.assertEqual(self.txt(page, ".rmatch .rcands .amt"), cents(ch["amount_cents"]))
                    if r["match"]:
                        want = [cents(o["amount_cents"]) for o in r["match"]["options"] if o["action"] == "link" and o.get("transaction_id")
                                and r["match"]["reason"] not in ("user_split", "user_category")]
                        self.assertEqual([x.inner_text() for x in page.query_selector_all(".rmatch .rcands .amt")], want)
            cards = [c for c in self.api("GET", "/api/checks")["items"] if c["kind"] == "receipt"]
            self.assertTrue(cards)
            self.go(page, "#/checks", ".qcard")
            for _ in range(40):
                key = page.get_attribute(".qcard", "data-check") or page.get_attribute(".qcard", "data-match")
                card = next((c for c in cards if c["key"] == key), None)
                if card:
                    self.assertEqual([x.inner_text() for x in page.query_selector_all(".qcard .ritem .amt")], [cents(ln["cents"]) for ln in card["lines"]])
                    break
                page.click(".qcard [data-act=q-skip]"); page.wait_for_function("(k) => { const c = document.querySelector('.qcard'); return c && (c.dataset.check || c.dataset.match) !== k; }", arg=key)
            else:
                self.fail("no receipt card on Check these")
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ReceiptFiguresChromium(_ReceiptFigures, _ReceiptsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class ReceiptFiguresWebKit(_ReceiptFigures, _ReceiptsServer):
    engine = "webkit"
