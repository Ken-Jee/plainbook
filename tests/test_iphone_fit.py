from __future__ import annotations

import unittest
from datetime import date

from tests.test_browser_ux import AS_OF, _Server, _available, sync_playwright

ROUTES = ["#/dashboard", "#/transactions", "#/transactions?category=dining", "#/spending", "#/spending?period=week", "#/spending?period=quarter",
          "#/spending?period=year", "#/spending?period=all", "#/spending?month=2030-05", "#/spending?view=plan", "#/spending?tab=folders",
          "#/recurring", "#/recurring?view=list", "#/recurring?view=subs", "#/recurring?view=all", "#/more", "#/connections", "#/checks",
          "#/categories", "#/category?id=dining", "#/category?id=dining&month=2030-05", "#/merchant?key=sunshine%20power",
          "#/merchant?key=streamflix", "#/account?id=acc_chk_synthetic", "#/folder?id=ai"]
SHEETS = [("#/transactions", (".row[data-sheet=txn]",)), ("#/transactions", (".row[data-sheet=txn]", ".sheet [data-act=t-pick]")),
          ("#/transactions", ("[data-pick=category]",)), ("#/recurring?view=list", ("[data-sheet=bill-edit][data-id='']",)),
          ("#/spending?view=plan", ("[data-sheet=goal]",))]
WIDTHS = [(375, 667), (393, 852), (440, 956)]
POKE = r"""() => {
  const vw = document.documentElement.clientWidth, out = [];
  const held = (el) => { for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) if (getComputedStyle(a).overflowX !== 'visible') return true; return false; };
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || el.classList.contains('file-hidden') || el.closest('.visually-hidden')) continue;
    if ((r.right > vw + 0.5 || r.left < -0.5) && !held(el)) out.push(`${el.tagName.toLowerCase()}.${[...el.classList].join('.')} ${Math.round(r.left)}..${Math.round(r.right)}`);
  }
  return { page: document.documentElement.scrollWidth - vw, body: document.body.scrollWidth - vw, poke: out.slice(0, 5) };
}"""
NOISE = "due to access control checks"
SMALL_INPUTS = r"""() => [...document.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=file]), select, textarea')]
  .filter((e) => parseFloat(getComputedStyle(e).fontSize) < 16).map((e) => `${e.tagName.toLowerCase()}.${[...e.classList].join('.')}[${e.getAttribute('data-amt') !== null ? 'amt' : e.type}] ${getComputedStyle(e).fontSize}`)"""


class _Fit:
    engine = "chromium"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tools.devserver import seed_subs
        seed_subs(cls.hub, date.fromisoformat(AS_OF))

    def open(self, p, w, h):
        b, ctx, page, errors = self.page(p, self.engine)
        page.set_viewport_size({"width": w, "height": h})
        page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
        return b, page, errors

    def go(self, page, route):
        page.goto(self.base + "/" + route); page.reload()
        page.wait_for_selector(".card, .empty, .txl"); page.wait_for_timeout(150)

    def test_every_route_is_the_screen_wide(self):
        with sync_playwright() as p:
            for w, h in WIDTHS:
                b, page, errors = self.open(p, w, h)
                for route in ROUTES:
                    self.go(page, route)
                    got = page.evaluate(POKE)
                    with self.subTest(width=w, route=route):
                        self.assertEqual((got["page"], got["body"], got["poke"]), (0, 0, []))
                        self.assertEqual(page.evaluate(SMALL_INPUTS), [])
                for route, taps in SHEETS:
                    self.go(page, route)
                    for t in taps:
                        page.click(t); page.wait_for_timeout(250)
                    got = page.evaluate(POKE)
                    with self.subTest(width=w, sheet=taps[-1]):
                        self.assertEqual((got["page"], got["body"], got["poke"]), (0, 0, []))
                        self.assertEqual(page.evaluate(SMALL_INPUTS), [])
                self.assertEqual([e for e in errors if NOISE not in e], [])
                b.close()

    def test_subscription_inputs_never_zoom(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, 393, 852)
            for route in ("#/recurring?view=subs", "#/dashboard"):
                self.go(page, route)
                self.assertEqual(page.evaluate(SMALL_INPUTS), [])
            self.go(page, "#/recurring?view=subs")
            self.assertGreater(page.locator("input[data-amt]").count(), 0)
            b.close()

    def test_double_tap_cannot_zoom_but_pinch_can(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, 393, 852)
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).touchAction"), "manipulation")
            meta = page.evaluate("document.querySelector('meta[name=viewport]').content")
            self.assertIn("width=device-width", meta)
            self.assertNotIn("user-scalable=no", meta); self.assertNotIn("maximum-scale", meta)
            b.close()

    def test_alignment(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p, 440, 956)
            self.go(page, "#/spending")
            ring = page.evaluate("""() => { const t = document.querySelector('.sp-ring .sp-head').getBoundingClientRect(), c = document.querySelector('.sp-ring-chart').getBoundingClientRect();
              return { badges: document.querySelectorAll('.sp-ring .sp-badge, .sp-ring-chart span').length, totalBottom: t.bottom, ringTop: c.top }; }""")
            self.assertEqual(ring["badges"], 0, "the ring has no icon badges")
            self.assertLessEqual(ring["totalBottom"], ring["ringTop"], "the total sits above the ring, not inside it")
            rights = page.evaluate("[...document.querySelectorAll('.sp-summary .sp-row .amt')].map((a) => a.getBoundingClientRect()).filter((r) => r.width).map((r) => r.right)")
            self.assertGreaterEqual(len(rights), 3)
            self.assertLessEqual(max(rights) - min(rights), 0.6, "Income, Total spend and Net income amounts end on one line")
            acct = next(a for a in self.api("GET", "/api/accounts")["accounts"] if len(a["history"]) > 1)
            self.go(page, f"#/account?id={acct['account_id']}")
            page.wait_for_selector(".mhc-xlab")
            clash = page.evaluate("""() => { const xs = [...document.querySelectorAll('.mhc-xlab')].map((t) => t.getBoundingClientRect()),
              ys = [...document.querySelectorAll('.mhc-ylab')].map((t) => t.getBoundingClientRect());
              const hit = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
              return xs.some((x, i) => ys.some((y) => hit(x, y)) || xs.some((z, j) => j !== i && hit(x, z))); }""")
            self.assertFalse(clash, "an x-axis date overlaps a y-axis amount or another date")
            self.go(page, "#/merchant?key=streamflix")
            page.wait_for_selector(".kpis .kpi .k-l")
            edges = page.evaluate("[...document.querySelectorAll('.kpis .kpi .k-l')].map((k) => k.getBoundingClientRect().left - k.closest('.kpi').getBoundingClientRect().left)")
            self.assertTrue(edges)
            self.assertTrue(all(abs(e - 24) < 0.6 for e in edges), edges)
            insets = {}
            for route in ("#/recurring", "#/more", "#/spending"):
                self.go(page, route)
                insets[route] = page.evaluate("""() => [...document.querySelectorAll('.view .eyebrow-row')].filter((e) => e.getBoundingClientRect().width)
                  .map((e) => Math.round(e.getBoundingClientRect().left * 2) / 2)""")
            flat = {x for v in insets.values() for x in v}
            self.assertTrue(all(insets.values()), insets)
            self.assertEqual(len(flat), 1, f"section labels share one indent on every screen: {insets}")
            self.assertEqual([e for e in errors if NOISE not in e], [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FitChromium(_Fit, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available")
class FitWebKit(_Fit, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
