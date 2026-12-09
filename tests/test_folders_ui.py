from __future__ import annotations

import unittest

from tests.test_browser_ux import NOTICE, UNDONE, _ControlTargets, _Layout, _LinkTargets, _ReceiptScreens, _Server, _available, _launch, money0

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

MORE = ".sheet summary:has-text('More actions')"
FOLDER_SCREENS = ["#/spending", "#/spending?view=plan", "#/spending?view=folders", "#/folder?id=ai", "#/folder?id=house", "#/folder?id=ai&month=2030-05", "#/folder?id=trips",
                  "#/folder?id=pets", "#/transactions?folder=ai&month=2030-05"]
FOLDER_SHEETS = [("#/folder?id=ai", ".fhero .info"), ("#/spending?view=folders", ".f-chips [data-act=f-new]"), ("#/folder?id=trips", ".action[data-act=f-add-cat]"),
                 ("#/transactions", (".row[data-sheet=txn]", MORE, ".sheet [data-act=f-pick]")), ("#/folder?id=pets", "[data-act=f-rename]"),
                 ("#/folder?id=ai", ".row[data-sheet=txn]")]
# Chips use the chip radius and buttons the button radius (or are full pills); everything else sits on the radius scale.
SHAPES = """() => {
    const out = [], root = getComputedStyle(document.documentElement), tok = (n) => parseFloat(root.getPropertyValue(n));
    const chip = '.chip, .tchip, .asof-chip', scale = [0, tok('--r-tile'), tok('--r-inner'), tok('--r-card'), tok('--r-sheet')];
    for (const e of document.querySelectorAll('.lens-in, .lens-in > a, .lens-in > button, .fx, .asof-chip, .chip, .delta, .cs-row.f-row, .fhero, .fbars, .fin, .action, .btn, .tbtn')) {
      const r = e.getBoundingClientRect(); if (!r.width || !r.height) continue;
      const cs = getComputedStyle(e), pill = Math.min(r.height, r.width) / 2;
      for (const k of ['borderTopLeftRadius', 'borderTopRightRadius', 'borderBottomLeftRadius', 'borderBottomRightRadius']) {
        const v = parseFloat(cs[k]) || 0;
        if (e.matches(chip)) { if (v !== tok('--r-chip') && v < pill - 0.5) out.push(`not a chip radius: ${e.className} ${v}px of ${Math.round(r.height)}px`); }
        else if (e.matches('.btn')) { if (![tok('--r-button'), tok('--r-chip')].includes(v) && v < pill - 0.5) out.push(`not a button radius: ${e.className} ${v}px of ${Math.round(r.height)}px`); }
        else if (!scale.includes(v) && v < pill) out.push(`radius ${v}px: ${e.className} ${e.textContent.trim().slice(0, 20)}`);
      }
    }
    return out; }"""


class _FolderServer(_Server):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        txns = cls.ok("GET", "/api/transactions", query={"limit": "2000"})["items"]
        cls.hw = next(t for t in txns if t["merchant_key"] == "voltforge")
        cls.refund = next(t for t in txns if t["merchant_key"] == "notewise" and t["amount_cents"] > 0)
        rule = cls.ok("POST", "/api/rules", {"pattern": "promptly"})
        for b in ({"kind": "merchant", "ref": "promptly"}, {"kind": "txn", "ref": cls.hw["id"]}, {"kind": "txn", "ref": cls.refund["id"], "mode": "out"},
                  {"kind": "rule", "ref": str(rule["id"])}):
            cls.ok("POST", "/api/feedback", {"target": "folder", "action": "add", "slug": "ai", **b})
        for name in ("Trips", "Pets", "Old"):
            cls.ok("POST", "/api/feedback", {"target": "folder", "action": "create", "name": name})
        cls.ok("POST", "/api/feedback", {"target": "folder", "action": "add", "slug": "pets", "kind": "category", "ref": "household"})
        cls.ok("POST", "/api/feedback", {"target": "folder", "action": "archive", "slug": "old"})

    @classmethod
    def ok(cls, method, path, body=None, query=None):
        st, out = cls.hub.handle(method, path, query or {}, body)
        assert st < 400, (method, path, st, out)
        return out


class _FolderScreens:
    SCREENS = ROUTES = FOLDER_SCREENS
    SHEETS = FOLDER_SHEETS
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 30, 4, 150
    EXTRA = _ReceiptScreens.EXTRA.replace("for (const r of root.querySelectorAll('.row')) {", "for (const r of root.querySelectorAll('.row')) { if (r.closest('details:not([open])') && !r.closest('summary')) continue;")

    def open_sheet(self, page, tap):
        for t in (tap if isinstance(tap, tuple) else (tap,)):
            page.click(t); page.wait_for_timeout(350)


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FolderLinkTargetsChromium(_FolderScreens, _LinkTargets, _FolderServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class FolderLinkTargetsWebKit(_FolderScreens, _LinkTargets, _FolderServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FolderControlTargetsChromium(_FolderScreens, _ControlTargets, _FolderServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class FolderControlTargetsWebKit(_FolderScreens, _ControlTargets, _FolderServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FolderLayoutChromium(_FolderScreens, _Layout, _FolderServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class FolderLayoutWebKit(_FolderScreens, _Layout, _FolderServer):
    engine = "webkit"


class _Folders:
    engine = "chromium"
    CTRL, SIZES, OVERLAP_ALL, TALL, WIDE = _ControlTargets.CTRL, _ControlTargets.SIZES, _ControlTargets.OVERLAP_ALL, _LinkTargets.TALL, _ControlTargets.WIDE

    def page(self, p, engine=None, scheme="light"):
        b = _launch(p, engine or self.engine)
        ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True, color_scheme=scheme)
        page = ctx.new_page()
        self.errors = []
        noise = ("Failed to load resource", "interactive-widget", "due to access control checks")
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and not any(n in m.text for n in noise) else None)
        return b, ctx, page

    def go(self, page, route, sel=".card, .empty, .txl"):
        page.goto("about:blank"); page.goto(self.base + "/" + route); page.wait_for_selector(sel); page.wait_for_timeout(350)

    def members(self, slug):
        return sorted((m["kind"], m["ref"], m["mode"]) for m in self.api("GET", f"/api/folders/{slug}")["members"])

    def toast_undo(self, page, has=None):
        page.wait_for_selector(f"{NOTICE} .toast-undo")
        if has:
            self.assertIn(has, page.inner_text(NOTICE))
        page.click(f"{NOTICE} .toast-undo")
        page.wait_for_function(UNDONE, arg=NOTICE)

    def lens(self, page):
        return page.eval_on_selector_all(".f-chips > a, .f-chips > button", "els => els.map((e) => [e.getAttribute('aria-label') || e.textContent.trim(), e.getAttribute('href'), e.classList.contains('on'), e.getBoundingClientRect().height, parseFloat(getComputedStyle(e).fontSize)])")

    def test_lens_row_order_targets_shape_and_one_tap_switch(self):
        lst = self.api("GET", "/api/folders")["folders"]
        self.assertNotIn("old", [f["slug"] for f in lst])
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page = self.page(p, scheme=scheme)
                self.go(page, "#/spending?view=folders", ".f-chips")
                lens = self.lens(page)
                self.assertEqual([x[0] for x in lens], ["All"] + [f["name"] for f in lst] + ["New folder"])
                self.assertEqual([x[1] for x in lens[1:-1]], [f"#/folder?id={f['slug']}" for f in lst])
                self.assertTrue(lens[0][2], "All is on: the folder list")
                for name, _, _, h, px in lens:
                    self.assertGreaterEqual(h, 44, name); self.assertGreaterEqual(px, 14, name)
                self.assertEqual(page.evaluate(SHAPES), [], scheme)
                self.assertEqual(page.inner_text(".band [role=tab][aria-selected=true]"), "Folders", "the one picker sits under the Folders tab")
                self.assertTrue(page.evaluate("(() => { const l = document.querySelector('.f-chips'); return l.scrollWidth > l.clientWidth; })()"))
                self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
                page.click(".f-chips a[href='#/folder?id=ai']"); page.wait_for_selector(".fhero .hero")
                page.click(".f-chips a[href='#/folder?id=house']")
                page.wait_for_function("() => location.hash === '#/folder?id=house' && document.querySelector('.f-chips .on').textContent === 'House' && !!document.querySelector('.fhero .hero')")
                page.wait_for_timeout(200)
                house = self.api("GET", "/api/folders/house")
                self.assertEqual(page.inner_text(".fhero .hero").strip(), money0(house["spend_cents"]))
                self.assertEqual(page.evaluate("document.querySelector('.f-chips').getBoundingClientRect().top < document.querySelector('.fhero').getBoundingClientRect().top"), True)
                self.assertEqual(page.evaluate(SHAPES), [], scheme)
                page.click(".f-chips a[href='#/spending?view=folders']"); page.wait_for_selector("[data-k=folder]")
                ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_folder_page_figures_tie_to_the_api(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            for slug in ("ai", "house"):
                d = self.api("GET", f"/api/folders/{slug}")
                self.go(page, f"#/folder?id={slug}", ".fhero .hero")
                self.assertEqual(page.inner_text(".fhero .hero").strip(), money0(d["spend_cents"]))
                self.assertIn("as of", page.inner_text(".fhero .asof-chip"))
                due = next(f for f in self.api("GET", "/api/category-bars", query={"period": "month"})["folders"] if f["slug"] == slug)["due_cents"]
                dc = d["delta_cents"] + due  # this month: spent plus still due, vs typical
                self.assertEqual(page.inner_text(".fhero .delta").strip(), ("▲ " if dc > 0 else "▼ " if dc < 0 else "= ") + money0(abs(dc)))
                self.assertEqual(page.locator(".fhero [data-k=due]").count(), 1 if due else 0)
                v, mx = page.evaluate("(() => { const m = document.querySelector('.fhero .meter'); return [+m.dataset.v, +m.dataset.max]; })()")
                self.assertEqual((v, mx), (d["spend_cents"], max(d["spend_cents"], d["typical_cents"])))
                self.assertIn(f"typical {money0(d['typical_cents'])}", page.inner_text(".fhero .meter-ends").replace("\n", " "))
                cnt = next(m["count"] for m in d["months"] if m["month"] == d["month"])
                self.assertTrue(page.inner_text(".fhero .meter-ends").startswith(f"{cnt} charge"))
                self.assertEqual(page.get_attribute(".fhero a.hero", "href"), f"#/transactions?folder={slug}&month={d['month']}")
                self.assertEqual(len(page.query_selector_all(".fbars .mhc-k-bars .mhc-bar")), 12)
                tops = page.eval_on_selector_all("h2.section:has-text('Top merchants') + .card .row", "els => els.map((e) => [e.querySelector('.t').textContent, e.querySelector('.amt').textContent])")
                self.assertEqual(tops, [[m["label"], money0(m["cents"])] for m in d["top_merchants"]])
                amts = page.eval_on_selector_all("h2.section:has-text('Charges') + .card .row .amt", "els => els.map((e) => e.textContent)")
                self.assertEqual(len(amts), min(5, len(d["charges"])))
                self.assertNotIn("Top merchants + Charges", page.inner_text("#view"))
            d = self.api("GET", "/api/folders/ai")
            self.go(page, "#/folder?id=ai", ".fnote")
            self.assertIn(f"{d['not_counted']['count']} not counted (income)", page.inner_text(".fnote"))
            page.focus(".fbars .mhc.mhc-k-bars"); page.keyboard.press("End"); page.keyboard.press("ArrowLeft"); page.keyboard.press("Enter")
            page.wait_for_url("**month=2030-05**"); page.wait_for_selector(".fhero .hero-label:has-text('May 2030')")
            may = self.api("GET", "/api/folders/ai", query={"month": "2030-05"})
            self.assertEqual(page.inner_text(".fhero .hero").strip(), money0(may["spend_cents"]))
            self.assertIn("May 2030", page.inner_text(".fhero .hero-label"))
            page.click(".fhero a.hero"); page.wait_for_selector(".band .chip[data-toggle=folder]")
            self.assertEqual(page.inner_text(".band .chip[data-toggle=folder]").strip(), "AI ×")
            foot = page.inner_text("[data-foot]")
            self.assertIn(f"${may['spend_cents'] // 100:,}.{may['spend_cents'] % 100:02d} spent", foot)
            txn = self.api("GET", "/api/transactions", query={"folder": "ai", "month": "2030-05"})
            self.assertEqual(len(page.query_selector_all("#txn-list .row")), txn["total"])
            self.assertEqual(txn["spend_cents"], may["spend_cents"])
            page.click(".band .chip[data-toggle=folder]"); page.wait_for_function("() => !location.hash.includes('folder=')")
            self.assertIn("month=2030-05", page.url)
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_empty_states_never_show_zero_as_a_fact(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/folder?id=trips", ".action")
            self.assertEqual(self.api("GET", "/api/folders/trips")["empty"], "no-members")
            self.assertIn("Add what belongs here", page.inner_text(".action"))
            self.assertIsNone(page.query_selector("#view .hero"))
            self.assertNotIn("$", page.inner_text("#view"))
            page.click(".action[data-act=f-add-cat]"); page.wait_for_selector(".sheet .cs-q")
            self.assertEqual(page.inner_text(".sheet .sheet-head .title"), "Add to Trips")
            page.keyboard.press("Escape")
            self.go(page, "#/folder?id=pets", ".hero-none")
            self.assertEqual(self.api("GET", "/api/folders/pets")["empty"], "no-matches")
            self.assertEqual(page.inner_text(".hero-none"), "No charges yet")
            self.assertNotIn("$", page.inner_text("#view"))
            self.assertTrue(page.evaluate("document.querySelector('.fin details').open"), "the members show at once")
            self.go(page, "#/folder?id=old", ".card")
            self.assertIsNone(page.query_selector("[data-act=f-remove], [data-act=f-add-cat], [data-act=f-archive]"))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_add_to_folder_from_every_teach_sheet_then_undo(self):
        rec = self.api("GET", "/api/recurring")
        series = next(s for s in rec["series"] if s["kind"] == "subscription" and s["active"])
        bill = next(b for b in rec["bills"] if not b["matched"])
        t = next(x for x in self.api("GET", "/api/transactions", query={"category": "dining", "limit": "50"})["items"] if not x["split_of"])
        before = self.members("house")
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, f"#/transactions?merchant={t['merchant_key'].replace(' ', '%20')}", f".row[data-id='{t['id']}']")
            page.click(f".row[data-id='{t['id']}']"); page.click(MORE); page.click(".sheet [data-act=f-pick]")
            page.wait_for_selector(".sheet [data-picker-kind=folders] .cs-q")
            self.assertTrue(page.evaluate("document.activeElement.matches('.sheet .cs-q')"))
            heads = page.eval_on_selector_all(".sheet .cs-h", "els => els.map((e) => e.textContent)")
            self.assertIn("Most used", heads)
            page.fill(".sheet .cs-q", "hous"); page.wait_for_selector(".sheet .cs-row[data-cat=house] mark")
            self.assertEqual(page.evaluate(SHAPES), [])
            page.click(".sheet .cs-row[data-cat=house]")
            page.wait_for_selector(f"{NOTICE} .toast-undo")
            self.assertIn("to House", page.inner_text(NOTICE))
            self.assertIn(("txn", t["id"], "in"), self.members("house"))
            self.toast_undo(page)
            self.assertEqual(self.members("house"), before)
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            page.click(f".row[data-id='{t['id']}']"); page.click(MORE); page.click(".sheet [data-act=f-pick]"); page.wait_for_selector(".sheet .cs-h")
            self.assertEqual(page.eval_on_selector_all(".sheet .cs-list > *", "els => els.slice(0, 2).map((e) => e.dataset.cat || e.textContent)"), ["Recent", "house"])
            page.keyboard.press("Escape")
            for kind, route, open_ in (("merchant", "#/merchant?key=voltforge", "[data-teach-open]"), ("series", f"#/merchant?key={series['merchant_key'].replace(' ', '%20')}", "[data-teach-open]"),
                                       ("bill", "#/recurring?view=list", f"[data-sheet=bill-edit][data-id='{bill['id']}']"), ("category", "#/category?id=dining&open=1", "[data-teach-open]")):
                self.go(page, route)
                if kind == "bill":
                    page.click(open_, button="right")
                else:
                    page.click(open_)
                page.wait_for_selector(".sheet [data-act=f-pick]")
                with self.subTest(kind=kind):
                    self.assertEqual(page.get_attribute(".sheet [data-act=f-pick]", "data-kind"), kind)
                    self.assertEqual(page.inner_text(".sheet [data-act=f-pick]").strip(), "Add to folder…")
                if kind == "category":
                    page.click(".sheet [data-act=f-pick]"); page.wait_for_selector(".sheet .cs-row[data-cat=ai]")
                    ai0 = self.members("ai")
                    page.click(".sheet .cs-row[data-cat=ai]")
                    page.wait_for_selector(f"{NOTICE} .toast-undo")
                    self.assertIn(("category", "dining", "in"), self.members("ai"))
                    self.toast_undo(page)
                    self.assertEqual(self.members("ai"), ai0)
                else:
                    page.keyboard.press("Escape")
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_create_from_the_picker_and_new_folder_flow(self):
        t = next(x for x in self.api("GET", "/api/transactions", query={"category": "groceries", "limit": "20"})["items"] if not x["split_of"])
        last = max(r["id"] for r in self.api("GET", "/api/feedback", query={"limit": "1"})["items"])
        try:
            with sync_playwright() as p:
                b, ctx, page = self.page(p)
                self.go(page, f"#/transactions?merchant={t['merchant_key'].replace(' ', '%20')}", f".row[data-id='{t['id']}']")
                page.click(f".row[data-id='{t['id']}']"); page.click(MORE); page.click(".sheet [data-act=f-pick]"); page.wait_for_selector(".sheet .cs-q")
                page.fill(".sheet .cs-q", "Gifts"); page.click(".sheet [data-cs-create]")
                page.wait_for_selector(f"{NOTICE} .toast-undo")
                self.assertEqual(self.members("gifts"), [("txn", t["id"], "in")])
                self.go(page, "#/spending?view=folders", "[data-k=folder]")
                page.click(".card [data-act=f-new]"); page.wait_for_selector("#f-new-form input[name=name]")
                page.fill("#f-new-form input[name=name]", "Coffee runs"); page.click("#f-new-form button[type=submit]")
                page.wait_for_selector(".sheet .cs-q"); page.wait_for_function("() => location.hash === '#/folder?id=coffee-runs'")
                self.assertEqual(page.inner_text(".sheet .sheet-head .title"), "Add to Coffee runs")
                page.fill(".sheet .cs-q", "coffee"); page.wait_for_selector(".sheet .cs-row[data-cat='dining.coffee']")
                page.click(".sheet .cs-row[data-cat='dining.coffee']"); page.wait_for_selector(".fhero .hero")
                self.assertEqual(self.members("coffee-runs"), [("category", "dining.coffee", "in")])
                self.assertEqual(page.inner_text(".f-chips .on"), "Coffee runs")
                self.assertEqual(page.inner_text(".fhero .hero").strip(), money0(self.api("GET", "/api/folders/coffee-runs")["spend_cents"]))
                ctx.close(); b.close()
        finally:
            for r in self.api("GET", "/api/feedback", query={"limit": "100"})["items"]:
                if r["id"] <= last:
                    break
                if not r.get("undone_at"):
                    self.api("POST", f"/api/feedback/{r['id']}/undo", {})
        self.assertNotIn("gifts", [f["slug"] for f in self.api("GET", "/api/folders")["folders"]])
        self.assertEqual(self.errors, [])

    def test_whats_in_it_remove_and_suggestion_are_one_tap_and_undo(self):
        ai0 = self.members("ai")
        sugg = self.api("GET", "/api/folders/house")["suggestions"][0]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/folder?id=ai", ".fin summary")
            page.click(".fin summary"); page.wait_for_selector(".fin [data-act=f-remove][data-ref=promptly]")
            seen = _ControlTargets.check(self, page, "#/folder?id=ai (What's in it open)")
            self.assertGreater(seen, 10)
            page.click(".fin [data-act=f-remove][data-ref=promptly]")
            page.wait_for_selector(f"{NOTICE} .toast-undo")
            self.assertNotIn(("merchant", "promptly", "in"), self.members("ai"))
            self.toast_undo(page)
            self.assertEqual(self.members("ai"), ai0)
            self.go(page, "#/folder?id=house", ".fin summary")
            page.click(".fin summary"); page.click(f".fin .fsugg[data-ref='{sugg['ref']}']")
            page.wait_for_selector(f"{NOTICE} .toast-undo")
            self.assertIn(("merchant", sugg["ref"], "in"), self.members("house"))
            page.wait_for_function("(r) => !document.querySelector(`.fin .fsugg[data-ref='${r}']`)", arg=sugg["ref"])
            self.toast_undo(page)
            self.assertNotIn(("merchant", sugg["ref"], "in"), self.members("house"))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FoldersChromium(_Folders, _FolderServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class FoldersWebKit(_Folders, _FolderServer):
    engine = "webkit"

