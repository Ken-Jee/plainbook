from __future__ import annotations

import unittest

from tests.test_browser_ux import _Server, _available, sync_playwright

TABS = [("dashboard", "Home"), ("spending", "Spending"), ("recurring", "Bills"), ("transactions", "Activity"), ("more", "More")]
OLD = [("#/home", "#/dashboard", "dashboard"), ("#/bills?view=subs", "#/recurring?view=subs", "recurring"),
       ("#/spend?view=plan", "#/spending?view=plan", "spending"), ("#/activity?q=taco", "#/transactions?q=taco", "transactions"),
       ("#/accounts", "#/networth", "more"), ("#/more?period=3m", "#/networth?period=3m", "more"), ("#/category?id=groceries", "#/category?id=groceries", "spending")]


class _Shell:
    engine = "chromium"

    def open(self, p, scheme="light"):
        b, ctx, page, errors = self.page(p, self.engine, scheme)
        page.set_viewport_size({"width": 440, "height": 956})
        return b, page, errors

    def test_old_hashes_redirect_and_light_their_tab(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
            for old, new, tab in OLD:
                with self.subTest(old=old):
                    n = page.evaluate("history.length")
                    page.evaluate("(h) => { location.hash = h; }", old)
                    page.wait_for_function("(h) => location.hash === h", arg=new)
                    page.wait_for_selector(f".tabs a.active[data-tab={tab}]")
                    self.assertEqual(page.evaluate("history.length"), n + 1)
                    self.assertEqual(page.locator(".tabs a.active").count(), 1)
            page.goto(self.base + "/#/bills"); page.wait_for_function("location.hash === '#/recurring'")
            page.wait_for_selector(".tabs a.active[data-tab=recurring]")
            self.assertEqual(errors, [])
            b.close()

    def test_five_tabs_geometry_and_type(self):
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(p, scheme)
                page.goto(self.base + "/#/spending"); page.wait_for_selector(".tabs a.active")
                page.wait_for_function("() => document.getAnimations().every((a) => a.playState !== 'running')")  # the indicator slides in
                got = page.evaluate("""() => {
                  const bar = document.querySelector('.tabs').getBoundingClientRect();
                  return [...document.querySelectorAll('.tabs a')].map((a) => { const r = a.getBoundingClientRect(), cs = getComputedStyle(a),
                    s = a.querySelector('svg').getBoundingClientRect(), l = getComputedStyle(a.querySelector('span'));
                    return { tab: a.dataset.tab, label: a.textContent.trim(), w: r.width, h: r.height, x: r.left, icon: s.width, size: parseFloat(l.fontSize),
                      weight: cs.fontWeight, colour: cs.color, bar: getComputedStyle(a, '::before').transform, top: r.top - bar.top, barH: bar.height }; }); }""")
                with self.subTest(scheme=scheme):
                    self.assertEqual([(g["tab"], g["label"]) for g in got], TABS)
                    for g in got:
                        self.assertAlmostEqual(g["w"], (440 - 2 * 7.7) / 5, delta=0.6)
                        self.assertGreaterEqual(g["h"], 44)
                        self.assertEqual((g["icon"], g["size"]), (22, 9.5))
                    self.assertAlmostEqual(got[0]["x"], 7.7, delta=0.6)
                    self.assertAlmostEqual(got[0]["barH"], 52, delta=1)
                    on = [g for g in got if g["tab"] == "spending"][0]
                    off = [g for g in got if g["tab"] != "spending"]
                    self.assertEqual(on["weight"], "600")
                    self.assertTrue(all(g["weight"] == "500" for g in off))
                    self.assertNotEqual(on["bar"], "matrix(0, 0, 0, 1, 0, 0)")
                    self.assertTrue(all(g["bar"] == "matrix(0, 0, 0, 1, 0, 0)" for g in off))
                    self.assertTrue(all(g["colour"] != on["colour"] for g in off))
                    self.assertEqual(errors, [])
                b.close()

    def test_typeface_renders_and_the_shell_uses_the_tokens(self):
        with sync_playwright() as p:
            for scheme, page_bg, surface in (("light", "rgb(247, 247, 247)", "rgb(255, 255, 255)"), ("dark", "rgb(0, 0, 0)", "rgb(20, 20, 20)")):
                b, page, errors = self.open(p, scheme)
                page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
                page.evaluate("document.fonts.ready")
                got = page.evaluate("""() => ({
                  loaded: [...document.fonts].some((f) => f.family.replace(/['"]/g, '') === 'Inter' && f.status === 'loaded'),
                  family: getComputedStyle(document.body).fontFamily, body: getComputedStyle(document.body).fontSize,
                  bg: getComputedStyle(document.body).backgroundColor, card: getComputedStyle(document.querySelector('.card')).backgroundColor,
                  radius: getComputedStyle(document.querySelector('.card')).borderTopLeftRadius,
                  hero: getComputedStyle(document.querySelector('.hero')).fontSize, nav: document.querySelector('.top-row').getBoundingClientRect().height,
                  tabs: getComputedStyle(document.querySelector('.tabs')).backgroundColor })""")
                with self.subTest(scheme=scheme):
                    self.assertTrue(got["loaded"], got)
                    self.assertTrue(got["family"].replace("'", '"').startswith(('"Inter"', "Inter")), got["family"])
                    self.assertEqual((got["body"], got["hero"], got["radius"], got["nav"]), ("15px", "30px", "14px", 48))
                    self.assertEqual((got["bg"], got["card"], got["tabs"]), (page_bg, surface, surface))
                    self.assertEqual(errors, [])
                b.close()

    def test_tab_bar_runs_past_the_screen_edge_and_content_fades_above_it(self):
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(p, scheme)
                page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
                got = page.evaluate("""() => { const t = document.querySelector('.tabs'), r = t.getBoundingClientRect(), cs = getComputedStyle(t),
                  below = getComputedStyle(t, '::after'), above = getComputedStyle(t, '::before');
                  return { bottom: r.bottom, h: r.height - parseFloat(cs.borderTopWidth), vh: innerHeight, bar: cs.backgroundColor, belowBg: below.backgroundColor, belowTop: below.top, belowH: parseFloat(below.height),
                    fade: above.backgroundImage, fadeBottom: above.bottom, fadeH: parseFloat(above.height), fadeHits: above.pointerEvents, belowHits: below.pointerEvents,
                    page: getComputedStyle(document.body).backgroundColor }; }""")
                with self.subTest(scheme=scheme):
                    self.assertAlmostEqual(got["bottom"], got["vh"], delta=0.5)
                    self.assertEqual(got["belowBg"], got["bar"], "the bar's surface continues below it")
                    self.assertAlmostEqual(float(got["belowTop"].rstrip("px")), got["h"], delta=0.5, msg="it starts where the bar ends")
                    self.assertGreaterEqual(got["belowH"], 40)
                    self.assertIn("linear-gradient", got["fade"])
                    self.assertTrue(got["fade"].endswith(got["page"] + ")"), f"the fade ends in the page colour: {got['fade']}")
                    self.assertGreaterEqual(got["fadeH"], 12)
                    self.assertEqual((got["fadeHits"], got["belowHits"]), ("none", "none"))
                    self.assertEqual(errors, [])
                b.close()

    def test_word_gaps_are_open_and_top_bar_controls_say_what_they_do(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero"); page.evaluate("document.fonts.ready")
            page.wait_for_function("() => !document.querySelector('#asof .asof-text').textContent.includes('…')")
            gap = page.evaluate("""() => { const m = (t) => { const s = document.createElement('span'); s.textContent = t; s.style.whiteSpace = 'pre';
                document.querySelector('.view').appendChild(s); const w = s.getBoundingClientRect().width; s.remove(); return w; };
              return { space: m('as of') - m('asof'), size: parseFloat(getComputedStyle(document.body).fontSize) }; }""")
            self.assertGreaterEqual(gap["space"] / gap["size"], 0.24, "a word gap is at least a quarter of the type size")
            text = page.inner_text("#asof")
            self.assertNotIn("\u202f", text); self.assertNotIn("\u00a0", text)
            asof = page.get_attribute("#asof", "aria-label")
            self.assertRegex(asof, r"^(Up to date|Not refreshed today|Bank sync problem|Bank sync running|Offline), (showing )?bank data from .+\. Shows sync status$")
            self.assertEqual(page.get_attribute("#asof", "title"), asof)
            ck = page.get_attribute("#checks-badge", "aria-label")
            self.assertRegex(ck, r"^(Totals match your bank|A total doesn't match your bank|Totals not checked against your bank yet)\. Opens the numbers check$")
            self.assertEqual(page.get_attribute("#checks-badge", "title"), ck)
            def stale(route):  # the meta arrives on its own and inside Home's data
                r = route.fetch(); body = r.json()
                m = body["meta"] if "/api/home" in route.request.url else body
                m.update(as_of="2001-01-01T02:31:00", stale=True, error=None, sync_ok=True, sync=None, checks_ok=False)
                route.fulfill(response=r, json=body)
            ctx = b.new_context(viewport={"width": 440, "height": 956}, service_workers="block")  # so routes see every request
            ctx.route("**/api/meta*", stale); ctx.route("**/api/home*", stale)
            page = ctx.new_page(); page.goto(self.base + "/#/dashboard"); page.wait_for_selector(".hero")
            page.wait_for_function("() => document.querySelector('#asof').className.includes('stale')")
            self.assertTrue(page.get_attribute("#asof", "aria-label").startswith("Not refreshed today, showing bank data from Jan 1, 2:31 AM"))
            self.assertTrue(page.get_attribute("#checks-badge", "aria-label").startswith("A total doesn't match your bank"))
            self.assertEqual(errors, [])
            b.close()

    def test_pinned_header_carries_the_title(self):
        with sync_playwright() as p:
            b, page, errors = self.open(p)
            page.goto(self.base + "/#/transactions"); page.wait_for_selector(".row[data-sheet=txn]")
            self.assertEqual(page.inner_text("#brand").strip(), "plainbook")
            page.evaluate("window.scrollTo(0, 900)"); page.wait_for_selector(".top.pinned")
            self.assertEqual(page.inner_text("#brand").strip(), "Activity")
            page.evaluate("window.scrollTo(0, 0)"); page.wait_for_selector(".top:not(.pinned)")
            self.assertEqual(page.inner_text("#brand").strip(), "plainbook")
            page.click(".tabs a[data-tab=more]"); page.wait_for_selector(".tabs a.active[data-tab=more]")
            self.assertEqual(page.inner_text("#brand").strip(), "plainbook")
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class ShellChromium(_Shell, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available")
class ShellWebKit(_Shell, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
