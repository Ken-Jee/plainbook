from __future__ import annotations

import unittest

from tests.test_browser_ux import _ControlTargets, _Layout, _LinkTargets, _Server, _available, money0

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

SCREENS = ["#/spending?period=week", "#/spending?period=month", "#/spending?period=quarter", "#/spending?period=year", "#/spending?period=all", "#/category?id=utilities&period=year",
           "#/category?id=subscriptions&period=month"]
ROWS = """() => [...document.querySelectorAll('.buckets .cbars, .cbfolders .cbars')].map((c) => {
    const row = c.closest('summary, .row'), id = (row.dataset.teachId || (row.dataset.href || '').split('id=')[1] || '').split('&')[0];
    const bars = [...c.querySelectorAll('.cb')].map((b) => ({ cls: b.className, n: b.querySelector('.cb-n').textContent.trim(),
      w: [...b.querySelectorAll('.cb-t > i')].map((i) => parseFloat(i.style.width)) }));
    return { id: decodeURIComponent(id), folder: !!c.closest('.cbfolders'), bars }; })"""


class _BarsServer(_Server):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        node = cls.hub.handle("POST", "/api/taxonomy", {}, {"label": "Pet care", "parent_id": "essentials"})[1]
        cls.pet = node["id"]
        txns = cls.hub.handle("GET", "/api/transactions", {"limit": "2000"}, None)[1]["items"]
        t = next(x for x in txns if x["date"] >= "2030-06-10" and x["amount_cents"] < 0 and x.get("category", "").startswith("shopping"))
        st, out = cls.hub.handle("PATCH", f"/api/transactions/{t['id']}", {}, {"category": cls.pet})
        assert st < 400, out


class _Screens:
    SCREENS = ROUTES = SCREENS
    SHEETS = [("#/spending?period=month", ".cb-legend .info"), ("#/spending?period=month", "[data-sheet=period]")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 10, 0, 80

    def open_sheet(self, page, tap):
        page.evaluate("document.querySelectorAll('details:has(.buckets)').forEach((d) => { d.open = true; })"); page.wait_for_timeout(200)
        page.click(tap)


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BarsLinkTargetsChromium(_Screens, _LinkTargets, _BarsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BarsLinkTargetsWebKit(_Screens, _LinkTargets, _BarsServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BarsControlTargetsChromium(_Screens, _ControlTargets, _BarsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BarsControlTargetsWebKit(_Screens, _ControlTargets, _BarsServer):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BarsLayoutChromium(_Screens, _Layout, _BarsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BarsLayoutWebKit(_Screens, _Layout, _BarsServer):
    engine = "webkit"


class _Bars:
    engine = "chromium"

    def spend(self, page, period=None):
        page.goto("about:blank"); page.goto(self.base + "/#/spending" + (f"?period={period}" if period else ""))
        page.wait_for_selector(".sp-summary"); self.open_due(page)

    def open_due(self, page):
        page.locator("details:has(> summary:has-text('Typical and still due')), details:has(> summary:has-text('Average a month by category'))").first.evaluate("(d) => d.open = true")
        page.wait_for_selector(".buckets"); page.wait_for_timeout(300)

    def check_rows(self, page, period):
        api = self.api("GET", "/api/category-bars", query={"period": period})
        rows = page.evaluate(ROWS)
        dues = page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('.buckets .cbars, .cbfolders .cbars')].map((c) => {
            const row = c.closest('summary, .row'), id = (row.dataset.teachId || (row.dataset.href || '').split('id=')[1] || '').split('&')[0];
            const due = c.parentElement.querySelector(':scope > .cb-due');
            return [decodeURIComponent(id), due ? due.textContent.replace(/\\s+/g, ' ').trim() : null]; }))""")
        self.assertTrue(rows, period)
        seen_over = seen_none = 0
        for r in rows:
            f = next(x for x in api["folders"] if x["slug"] == r["id"]) if r["folder"] else api["nodes"][r["id"]]
            with self.subTest(period=period, row=r["id"]):
                b = r["bars"]
                self.assertEqual(len(b), 2)
                if period == "all":
                    self.assertEqual(b[0]["n"], money0(f["spent_cents"]))
                    self.assertEqual(b[1]["n"], money0(f["average_cents"]) if f["average_cents"] is not None else "no full month")
                    vals = [f["spent_cents"], f["average_cents"] or 0]
                else:
                    self.assertEqual(b[0]["n"], money0(f["spent_cents"]))
                    self.assertEqual(b[1]["n"], money0(f["typical_cents"]) if f["typical_cents"] is not None else "no history")
                    over = f["typical_cents"] is not None and f["projected_cents"] > f["typical_cents"]
                    self.assertEqual("over" in b[0]["cls"], over)
                    seen_over += over and bool(f["due_cents"])
                    seen_none += f["typical_cents"] is None
                    vals = [f["projected_cents"], f["typical_cents"] or 0]
                    if f["due_cents"]:
                        self.assertEqual(len(b[0]["w"]), 2)
                        self.assertAlmostEqual(b[0]["w"][1], 100 * f["due_cents"] / max(vals), delta=0.1)
                        first = sorted(f["due"], key=lambda x: (x["date"], x["label"]))[0]
                        text = dues[r["id"]] or ""
                        self.assertTrue(text.lstrip("≈").startswith(f"+{money0(f['due_cents'])} due · {first['label']} {money0(first['cents'])} · "), text)
                        more = len(f["due"]) - 1
                        self.assertEqual(text.endswith(f"+{more} more"), more > 0, text)
                    else:
                        self.assertEqual(len(b[0]["w"]), 1)
                        self.assertIsNone(dues[r["id"]])
                if max(vals) > 0:
                    widths = [sum(x["w"]) for x in b if x["w"]]
                    self.assertAlmostEqual(max(widths), 100, delta=0.2)
        return seen_over, seen_none

    def test_every_period_matches_the_api_and_is_remembered(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            over = none = 0
            for period in ("week", "month", "quarter", "year", "all"):
                self.spend(page, period)
                self.assertEqual(page.locator(".sp-chips .chip[aria-pressed=true]").get_attribute("data-period"), period)
                self.assertEqual(page.locator(".period-ctl").count(), 0)
                o, n = self.check_rows(page, period)
                over, none = over + o, none + n
                tones = page.evaluate("""() => { const probe = (v) => { const e = document.createElement('i'); e.style.color = v; document.body.append(e); const c = getComputedStyle(e).color; e.remove(); return c; };
                    return { amber: probe('var(--amber)'), cols: [...document.querySelectorAll('.cb-due-n.over')].map((e) => getComputedStyle(e).color) }; }""")
                self.assertTrue(all(c == tones["amber"] for c in tones["cols"]), tones)
            self.assertGreater(over, 0, "a row the due items take above typical, on the fixture")
            self.assertGreater(none, 0, "the no-history row")
            self.spend(page, "year")
            tot = self.api("GET", "/api/category-bars", query={"period": "year"})["total"]
            self.assertEqual(page.locator(".sp-ring .t-hero").inner_text(), money0(tot["spent_cents"]))
            self.spend(page, "month")
            page.click(".sp-chips .chip[data-period=year]"); page.wait_for_timeout(600)
            self.assertNotIn("period=", page.url)
            page.reload(); page.wait_for_selector(".sp-summary"); self.open_due(page)
            self.assertEqual(page.locator(".sp-chips .chip[aria-pressed=true]").get_attribute("data-period"), "year")
            self.check_rows(page, "year")
            page.click("[data-sheet=period]"); page.wait_for_selector(".sheet"); page.click(".sheet [data-act=sort][data-sort=az]"); page.wait_for_timeout(600)
            names = page.locator(".buckets > details > summary .main > .t").all_inner_texts()
            self.assertTrue(names)
            self.assertEqual(names, sorted(names), names)
            page.click("[data-sheet=period]"); page.wait_for_selector(".sheet"); page.click(".sheet [data-act=sort][data-sort=big]"); page.wait_for_timeout(400)
            page.goto(self.base + "/#/spending?month=2030-05"); page.wait_for_selector(".sp-summary"); page.wait_for_timeout(400)
            self.assertEqual(page.locator(".cbars").count(), 0)
            self.assertEqual(page.locator(".sp-tile.on").get_attribute("data-at"), "2030-05-01")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_due_list_folders_and_split(self):
        api = self.api("GET", "/api/category-bars", query={"period": "month"})
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, scheme="dark")
            self.spend(page, "month")
            bucket = next(k for k in ("bills", "subscriptions") if api["nodes"][k]["due"])
            f = api["nodes"][bucket]
            summary = page.locator(f".buckets details.cbucket > summary[data-teach-id={bucket}]")
            line = summary.locator(".cb-due")
            self.assertTrue(line.is_visible())
            lst = summary.locator("xpath=..").locator(".disc-body > .cb-due-list")
            self.assertFalse(lst.is_visible())
            summary.click(); page.wait_for_timeout(300)
            items = lst.locator("li").all_inner_texts()
            self.assertEqual(len(items), len(f["due"]))
            first = sorted(f["due"], key=lambda x: (x["date"], x["label"]))[0]
            self.assertIn(first["label"], items[0])
            self.assertIn(money0(first["cents"]), items[0])
            names = page.locator(".cbfolders .row .t").all_inner_texts()
            self.assertEqual(names, [x["name"] for x in api["folders"] if not x["empty"]])
            page.click(".cbfolders .row >> nth=0"); page.wait_for_timeout(500)
            self.assertIn("#/folder?id=", page.url)
            page.goto(self.base + "/#/category?id=utilities"); page.wait_for_selector(".hero"); page.wait_for_timeout(300)
            page.click("summary:has-text('Split')"); page.wait_for_timeout(300)
            kids = page.locator(".cbrow .cbars").count()
            self.assertEqual(kids, len([k for k in self.api("GET", "/api/category/utilities")["kids"] if k["id"] in api["nodes"]]))
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BarsChromium(_Bars, _BarsServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BarsWebKit(_Bars, _BarsServer):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
