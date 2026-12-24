from __future__ import annotations

import unittest

from tests.test_browser_ux import _Server, _available, _launch

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

SCREENS = ["#/dashboard", "#/spending?period=week", "#/spending?period=month", "#/spending?period=all", "#/recurring", "#/recurring?view=all",
           "#/transactions", "#/transactions?category=dining", "#/category?id=dining&period=month", "#/merchant?key=streamflix", "#/more", "#/networth",
           "#/checks", "#/categories", "#/folder?id=pets", "#/receipts", "#/recurring?view=paychecks"]

TYPE_FLOOR = """() => { const out = [], seen = new Set();
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) { const n = w.currentNode; if (!n.textContent.trim()) continue; const el = n.parentElement;
    if (!el || seen.has(el) || el.closest('.tabs a, script, style, [hidden], .visually-hidden')) continue; seen.add(el);
    const r = el.getBoundingClientRect(); if (!r.width || !r.height) continue;
    const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    let px = parseFloat(cs.fontSize);
    if (el instanceof SVGElement && el.getScreenCTM) { const m = el.getScreenCTM(); if (m) px *= Math.hypot(m.a, m.b); }
    else for (let e = el; e && e.nodeType === 1; e = e.parentElement) { const s = getComputedStyle(e);
      if (s.transform && s.transform !== 'none') { const m = new DOMMatrix(s.transform); px *= Math.hypot(m.a, m.b); }
      if (s.zoom && s.zoom !== 'normal' && parseFloat(s.zoom) > 0) px *= parseFloat(s.zoom); }
    if (px < 12.95) out.push(`${(el.className && el.className.baseVal !== undefined ? el.className.baseVal : el.className) || el.tagName} "${n.textContent.trim().slice(0, 24)}" ${px.toFixed(2)}px`); }
  return out; }"""

COLOR = """
const parse = (s) => { const m = s && s.match(/rgba?\\(([^)]+)\\)/); if (!m) return null; const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number); return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; };
const over = (fg, bg) => [0, 1, 2].map((i) => fg[i] * fg[3] + bg[i] * (1 - fg[3])).concat([1]);
const lum = (c) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }; return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
// a top-to-bottom gradient with px stops gives the colour at the element's top; any other gradient its first colour
const gradientAt = (box, img, el) => { const stops = [...img.matchAll(/(rgba?\([^)]*\))\s*([\d.]+)px/g)];
  if (!/^linear-gradient\((to bottom, |180deg, )?rgba?\(/.test(img) || !stops.length || stops.length !== (img.match(/rgba?\(/g) || []).length) return parse(img);
  const y = el.getBoundingClientRect().top - box.getBoundingClientRect().top; let at = 0;
  for (const s of stops) { at = Math.max(at, +s[2]); if (y < at) return parse(s[1]); } return parse(stops[stops.length - 1][1]); };
// the colour behind an element: its ancestors' backgrounds, composited bottom-up
const behind = (el) => { const layers = [];
  for (let e = el; e; e = e.parentElement) { const cs = getComputedStyle(e); let c = parse(cs.backgroundColor);
    if ((!c || c[3] === 0) && cs.backgroundImage.includes('gradient')) c = gradientAt(e, cs.backgroundImage, el);
    if (c && c[3] > 0) { layers.push(c); if (c[3] >= 1) break; } }
  let bg = parse(getComputedStyle(document.documentElement).backgroundColor) || [255, 255, 255, 1]; if (bg[3] < 1) bg = [255, 255, 255, 1];
  for (const c of layers.reverse()) bg = over(c, bg); return bg; };
const alpha = (el) => { let a = 1; for (let e = el; e; e = e.parentElement) a *= +getComputedStyle(e).opacity; return a; };
const closed = (e) => { for (let d = e.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) { if (!d.open && !(d.querySelector(':scope > summary') || { contains: () => false }).contains(e)) return true; } return false; };
"""

CONTRAST = "() => {" + COLOR + """
  const out = [], seen = new Set(), tabs = document.querySelector('.tabs');
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) { const n = w.currentNode; if (!n.textContent.trim()) continue; const el = n.parentElement;
    if (seen.has(el) || el.closest('svg, script, style, [hidden], [aria-hidden=true], #toast, :disabled') || closed(el)) continue; seen.add(el);
    const r = el.getBoundingClientRect(); if (!r.width || !r.height) continue;
    const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    const fg = parse(cs.color); if (!fg) continue; fg[3] *= alpha(el);
    const bg = behind(el), c = ratio(over(fg, bg), bg), px = parseFloat(cs.fontSize), bold = +cs.fontWeight >= 700;
    const need = px >= 24 || (px >= 18.66 && bold) ? 3 : 4.5;
    if (c < need - 0.005) out.push(`${el.className || el.tagName} "${n.textContent.trim().slice(0, 24)}" ${c.toFixed(2)}:1 < ${need}`); }
  return out; }"""

FOCUS = "() => {" + COLOR + """
  const el = document.activeElement; if (!el || el === document.body) return null;
  const host = el.matches('input, textarea, select') && el.closest('.search, .cs-box') ? el.closest('.search, .cs-box') : el;
  const cs = getComputedStyle(host), w = parseFloat(cs.outlineWidth) || 0;
  const label = (el.getAttribute('aria-label') || el.textContent || el.placeholder || el.tagName).trim().replace(/\\s+/g, ' ').slice(0, 30);
  if (cs.outlineStyle !== 'none' && w >= 2) { const oc = parse(cs.outlineColor), bg = behind(host.parentElement || host);
    return [label, ratio(over(oc, bg), bg)]; }
  if (cs.boxShadow && cs.boxShadow !== 'none') return [label, 99];
  return [label, 0]; }"""


class _A11y:
    engine = "chromium"

    def ctx(self, p, scheme, motion="no-preference", **options):
        b = _launch(p, self.engine)
        ctx = b.new_context(viewport={"width": 440, "height": 956}, device_scale_factor=1, color_scheme=scheme, reduced_motion=motion, **options)
        return b, ctx, ctx.new_page()

    def go(self, page, route):
        page.goto("about:blank")
        page.goto(self.base + "/" + route)
        page.wait_for_selector(".card, .empty, .txl")
        page.wait_for_timeout(500)

    def test_text_contrast(self):
        n = 0
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page = self.ctx(p, scheme)
                for route in SCREENS:
                    self.go(page, route)
                    y, end = 0, page.evaluate("document.documentElement.scrollHeight - innerHeight")
                    while True:
                        page.evaluate(f"window.scrollTo(0, {y})")
                        page.wait_for_timeout(250)
                        n += 1
                        for problem in page.evaluate(CONTRAST):
                            with self.subTest(scheme=scheme, screen=route):
                                self.fail(problem)
                        if y >= end:
                            break
                        y = min(end, y + 900)
                ctx.close(); b.close()
        self.assertGreater(n, 2 * len(SCREENS))

    @staticmethod
    def open_hidden(page):
        if page.locator(".sheet [data-scope=forward]").count():
            page.click(".sheet [data-scope=forward]")
        if page.locator(".sheet [data-act=e-move][aria-expanded=false]").count():
            page.click(".sheet [data-act=e-move]")
        page.wait_for_timeout(200)

    def test_computed_text_is_13px_or_more(self):
        with sync_playwright() as p:
            b, ctx, page = self.ctx(p, "light")
            for route in SCREENS:
                self.go(page, route)
                for problem in page.evaluate(TYPE_FLOOR):
                    with self.subTest(screen=route):
                        self.fail(problem)
            for sel in (".pcol .prow .amt-edit", ".pcol-pay .amt-edit", "[data-sheet=adjust]"):
                self.go(page, "#/recurring?view=paychecks"); page.click(sel); page.wait_for_selector(".sheet")
                self.open_hidden(page)
                self.assertEqual(page.evaluate(TYPE_FLOOR), [], sel)
            self.go(page, "#/dashboard")
            page.add_style_tag(content=".db-sub { font-size: 12px !important; }")
            self.assertTrue(any("db-sub" in x for x in page.evaluate(TYPE_FLOOR)))
            self.go(page, "#/recurring?view=paychecks")
            page.add_style_tag(content=".pstate { transform: scale(.75); } .pcol-day { zoom: .6; }")
            got = page.evaluate(TYPE_FLOOR)
            self.assertTrue(any(x.startswith("pstate") for x in got), got)
            self.assertTrue(any(x.startswith("pcol-day") for x in got), got)
            page.click(".pcol .prow .amt-edit"); page.wait_for_selector(".sheet [data-edit-form]")
            page.add_style_tag(content=".emove .t { font-size: 9.5px; }")
            self.open_hidden(page)
            self.assertTrue(any(x.startswith("t ") for x in page.evaluate(TYPE_FLOOR)))
            ctx.close(); b.close()

    def test_every_control_reached_with_tab_shows_a_focus_ring(self):
        seen = 0
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page = self.ctx(p, scheme)
                for route in SCREENS:
                    self.go(page, route)
                    page.evaluate("document.activeElement && document.activeElement.blur()")
                    for _ in range(40):
                        page.keyboard.press("Tab")
                        got = page.evaluate(FOCUS)
                        if not got:
                            continue
                        seen += 1
                        with self.subTest(scheme=scheme, screen=route, control=got[0]):
                            self.assertGreaterEqual(got[1], 3, f"{got[0]!r}: focus ring {got[1]:.2f}:1 (none or too faint)")
                    page.keyboard.press("Escape")
                ctx.close(); b.close()
        self.assertGreater(seen, 200)

    def test_load_error_is_readable_and_try_again_shows_a_focus_ring(self):
        def fail_data(route):
            if any(k in route.request.url for k in ("/api/session", "/api/me", "/api/auth")):
                return route.continue_()
            route.fulfill(status=500, content_type="application/json", body='{"error":"Synthetic failure"}')
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page = self.ctx(p, scheme, service_workers="block")  # WebKit's service worker fetches bypass page.route
                page.route("**/api/**", fail_data)
                for route in ("#/networth", "#/dashboard", "#/recurring"):
                    with self.subTest(scheme=scheme, screen=route):
                        page.goto("about:blank")
                        page.goto(self.base + "/" + route)
                        retry = page.locator("#view .empty [data-act=reload]")
                        retry.wait_for()
                        page.wait_for_timeout(500)
                        self.assertEqual(page.evaluate(CONTRAST), [])
                        page.evaluate("document.activeElement && document.activeElement.blur()")
                        for _ in range(40):
                            page.keyboard.press("Tab")
                            if retry.evaluate("(e) => e === document.activeElement"):
                                break
                        got = page.evaluate(FOCUS)
                        self.assertEqual(got[0], "Try again")
                        self.assertGreaterEqual(got[1], 3, f"focus ring {got[1]:.2f}:1 (none or too faint)")
                ctx.close(); b.close()

    def test_reduced_motion_turns_every_animation_off(self):
        RUNNING = """() => { const out = [];
          for (const a of document.getAnimations()) { const t = a.effect && a.effect.getComputedTiming ? a.effect.getComputedTiming() : {};
            if ((t.duration || 0) > 0.01 && a.playState !== 'finished') out.push((a.animationName || a.transitionProperty || 'animation') + ' ' + t.duration + 'ms'); }
          for (const e of document.querySelectorAll('*')) { const cs = getComputedStyle(e);
            const d = (cs.transitionDuration + ',' + cs.animationDuration).split(',').map((v) => parseFloat(v) * (v.trim().endsWith('ms') ? 1 : 1000));
            if (d.some((v) => v > 0.011)) { out.push('long timing on ' + (e.className || e.tagName)); break; } }
          if (getComputedStyle(document.documentElement).scrollBehavior === 'smooth') out.push('smooth scroll');
          return out; }"""
        with sync_playwright() as p:
            b, ctx, page = self.ctx(p, "light", motion="reduce")
            for route in SCREENS:
                page.goto("about:blank"); page.goto(self.base + "/" + route); page.wait_for_selector(".card, .empty, .txl")
                for problem in page.evaluate(RUNNING):
                    with self.subTest(screen=route):
                        self.fail(problem)
            self.go(page, "#/transactions"); page.click(".row[data-sheet=txn]"); page.wait_for_selector(".sheet")
            self.assertEqual(page.evaluate(RUNNING), [])
            ctx.close(); b.close()
            b, ctx, page = self.ctx(p, "light")
            page.goto(self.base + "/#/more"); page.wait_for_selector(".card")
            self.assertTrue(page.evaluate("getComputedStyle(document.querySelector('#view > :not(.band)')).animationName") == "enter")
            ctx.close(); b.close()

    def test_a_control_is_named_with_the_text_it_shows(self):
        # someone using voice control says what they see; each word and amount on the control must be in its name
        ODD = """() => { const words = (s) => s.toLowerCase().replace(/[,.:;·](?=\\s|$)/g, ' ').split(/\\s+/).filter(Boolean), out = [];
          for (const e of document.querySelectorAll('#view :is(a, button, [role=button])[aria-label]')) { if (!e.getClientRects().length) continue;
            const c = e.cloneNode(true); c.querySelectorAll('[aria-hidden=true], svg, style').forEach((x) => x.remove());
            const seen = [], w = document.createTreeWalker(c, NodeFilter.SHOW_TEXT); while (w.nextNode()) seen.push(w.currentNode.data);
            const said = e.getAttribute('aria-label').toLowerCase(), lost = words(seen.join(' ')).filter((x) => /[a-z0-9]/.test(x) && !said.includes(x));
            if (lost.length) out.push(`${e.className} shows "${lost.join(' ')}", named "${e.getAttribute('aria-label')}"`); }
          return out; }"""
        with sync_playwright() as p:
            b, ctx, page = self.ctx(p, "light")
            for route in ("#/dashboard", "#/recurring?view=subs", "#/recurring?view=all", "#/recurring?view=paychecks", "#/recurring?view=calendar"):
                self.go(page, route)
                with self.subTest(screen=route):
                    self.assertEqual(page.evaluate(ODD), [])
            self.assertEqual(page.locator(".cal-day[aria-label*=' 1 items']").count(), 0)
            self.go(page, "#/dashboard")
            self.assertIsNone(page.locator(".bal-tile").get_attribute("aria-label"))  # its name is all of its text
            ctx.close(); b.close()

    def test_hints_inside_fields_are_readable(self):
        HINT = "() => {" + COLOR + """ return [...document.querySelectorAll('.sheet input[placeholder]')].filter((e) => e.placeholder && e.getClientRects().length).map((e) => {
          const cs = getComputedStyle(e, '::placeholder'), fg = parse(cs.color); fg[3] *= +cs.opacity; const bg = behind(e); return [e.placeholder, ratio(over(fg, bg), bg)]; }); }"""
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page = self.ctx(p, scheme)
                self.go(page, "#/spending?view=plan"); page.locator("[data-sheet=category][data-cat='']").first.click(); page.wait_for_selector(".sheet .cs-q")
                got = page.evaluate(HINT)
                page.locator(".sheet .cs-row").first.click(); page.wait_for_selector("#cat-form [name=amount]")
                got += page.evaluate(HINT)
                self.assertGreaterEqual(len(got), 2)
                for text, ratio in got:
                    with self.subTest(scheme=scheme, hint=text):
                        self.assertGreaterEqual(ratio, 4.5)
                ctx.close(); b.close()

    def test_reduced_motion_stops_repeating_animations_and_smooth_scrolling(self):
        with sync_playwright() as p:
            b, ctx, page = self.ctx(p, "light", motion="reduce")
            self.go(page, "#/dashboard")
            left = page.evaluate("""async () => { const h = document.createElement('div');
              h.innerHTML = '<div class="skeleton"></div><span class="asof busy"><span class="dot"></span></span>'; document.body.append(h);
              for (let i = 0; i < 6; i++) await new Promise(requestAnimationFrame);
              return [h.getAnimations({ subtree: true }).length, getComputedStyle(h.querySelector('.dot')).opacity]; }""")
            self.assertEqual(left, [0, "1"])
            page.add_init_script("window.how = []; const f = Element.prototype.scrollIntoView; Element.prototype.scrollIntoView = function (o) { how.push(o.behavior); return f.call(this, o); };")
            page.goto(self.base + "/agents"); page.wait_for_selector("#label")
            page.fill("#label", "Test"); page.click("#issue-form [type=submit]"); page.click("#done")
            self.assertEqual(page.evaluate("how"), ["auto", "auto"])
            ctx.close(); b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class A11yChromium(_A11y, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class A11yWebKit(_A11y, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
