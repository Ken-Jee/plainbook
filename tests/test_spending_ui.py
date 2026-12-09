from __future__ import annotations

import unittest

from tests.test_browser_ux import _ControlTargets, _Layout, _LinkTargets, _Server, _available, money0

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

KINDS = ("week", "month", "quarter", "year", "all")
SCREENS = [f"#/spending?period={k}" for k in KINDS] + ["#/spending?period=month&at=2030-04-01"]


class _Screens:
    SCREENS = ROUTES = SCREENS
    SHEETS = [("#/spending?period=month", ".sp-row .info")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 10, 0, 20


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SpendingLinkTargetsChromium(_Screens, _LinkTargets, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SpendingLinkTargetsWebKit(_Screens, _LinkTargets, _Server):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SpendingControlTargetsChromium(_Screens, _ControlTargets, _Server):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SpendingLayoutChromium(_Screens, _Layout, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SpendingLayoutWebKit(_Screens, _Layout, _Server):
    engine = "webkit"


class _Spending:
    engine = "chromium"

    def go(self, page, h):
        page.goto("about:blank"); page.goto(self.base + "/" + h); page.wait_for_selector(".sp-summary"); page.wait_for_timeout(300)

    def txt(self, page, sel):
        return " ".join(page.locator(sel).first.inner_text().split())

    def amounts(self, page):
        return page.evaluate("() => Object.fromEntries([...document.querySelectorAll('.sp-summary [data-k]')].map((r) => [r.dataset.k, r.querySelector('.amt').textContent.trim()]))")

    def test_largest_purchases_name_their_merchant(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            for period in ("month", "year"):
                self.go(page, f"#/spending?period={period}")
                names = page.evaluate("() => [...document.querySelectorAll('.row[data-sheet=txn] .t')].map((e) => e.textContent.trim())")
                self.assertTrue(names, period)
                self.assertFalse([n for n in names if n in ("", "undefined")], (period, names))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_every_period_matches_the_api(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            for k in KINDS:
                with self.subTest(kind=k):
                    api = self.api("GET", "/api/periods", query={"kind": k})
                    self.go(page, f"#/spending?period={k}")
                    self.assertEqual(page.locator(".sp-chips .chip[aria-pressed=true]").get_attribute("data-period"), k)
                    self.assertEqual(self.txt(page, ".sp-ring .t-hero"), money0(api["spend_cents"]))
                    a = self.amounts(page)
                    self.assertEqual((a["income"], a["spend"]), (money0(api["income_cents"]), money0(api["spend_cents"])))
                    self.assertEqual("net" in a, k != "week")
                    tiles = page.locator(".sp-tile")
                    self.assertEqual(tiles.count(), len(api["tiles"]))
                    self.assertEqual(page.locator(".sp-tile.on").count(), len(api["tiles"]) if k == "all" else 1)
                    if k == "week":
                        n = page.locator(".sp-break .list .sp-row").count()
                        self.assertEqual(n, min(12, len(api["rows"])))
                        self.assertIn(f"{len(api['rows'])} charges · {money0(api['spend_cents'])}", self.txt(page, ".eyebrow-row:has-text('By category') .total"))
                        continue
                    self.assertEqual(self.txt(page, ".eyebrow-row:has-text('By category') .total"), f"{len(api['buckets'])} categories · {money0(api['spend_cents'])}")
                    rows = page.evaluate("() => [...document.querySelectorAll('.sp-row.cat')].map((r) => [r.dataset.teachId, r.querySelector('.amt').firstChild.textContent, r.querySelector('.s').textContent, r.getAttribute('href')])")
                    self.assertEqual([r[0] for r in rows], [x["id"] for x in api["buckets"]])
                    for (rid, amt, meta, href), x in zip(rows, api["buckets"]):
                        self.assertEqual(amt, money0(x["cents"]), rid)
                        self.assertEqual(meta, f"{round(100 * x['cents'] / api['spend_cents'])}% of spend · {x['count']} charge{'' if x['count'] == 1 else 's'}", rid)
                        self.assertTrue(href.startswith(f"#/category?id={rid}&period={k}"), href)
                    if k == "all":
                        self.assertIn(f"{money0(api['avg_month_cents'])} a month", self.txt(page, ".sp-ring .sp-head"))
                    else:
                        d = api["spend_cents"] - api["prev"]["to_date_cents"]
                        self.assertIn(f"{'▲' if d >= 0 else '▼'} {money0(abs(d))} vs last {k}", self.txt(page, ".sp-summary [data-k=spend] .s"))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_chips_tiles_and_memory(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.go(page, "#/spending?period=month")
            page.click(".sp-chips .chip[data-period=quarter]"); page.wait_for_function("() => document.querySelector('.sp-chips .chip[aria-pressed=true]').dataset.period === 'quarter'")
            self.assertNotIn("period=", page.url)
            self.go(page, "#/spending")
            self.assertEqual(page.locator(".sp-chips .chip[aria-pressed=true]").get_attribute("data-period"), "quarter")
            page.click(".sp-chips .chip[data-period=month]"); page.wait_for_function("() => document.querySelector('.sp-chips .chip[aria-pressed=true]').dataset.period === 'month'")
            tiles = self.api("GET", "/api/periods", query={"kind": "month"})["tiles"]
            past = tiles[-3]
            page.click(f".sp-tile[data-at='{past['start']}']"); page.wait_for_function(f"() => location.hash.includes('at={past['start']}')"); page.wait_for_timeout(400)
            self.assertEqual(page.locator(".sp-tile.on").get_attribute("data-at"), past["start"])
            self.assertEqual(self.txt(page, ".sp-ring .t-hero"), money0(past["spend_cents"]))
            spend = {r["month"]: r for r in self.api("GET", "/api/spend")["table"]}
            self.assertEqual(past["spend_cents"], spend[past["start"][:7]]["spend_cents"])
            self.assertIn("Total spend", self.txt(page, ".sp-ring .cap2"))
            page.click(".sp-tile[data-cur]"); page.wait_for_function("() => !location.hash.includes('at=')")
            self.go(page, "#/spending?month=2030-05")
            self.assertEqual(page.locator(".sp-tile.on").get_attribute("data-at"), "2030-05-01")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_bills_toggle_and_total_spend_split(self):
        api = self.api("GET", "/api/periods", query={"kind": "month"})
        bills = [x for x in api["buckets"] if x["bill"]]
        self.assertTrue(bills)
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, scheme="dark")
            self.go(page, "#/spending?period=month")
            self.assertFalse(page.locator("#sp-split").is_visible())
            page.click(".sp-summary [data-k=spend]")
            self.assertTrue(page.locator("#sp-split").is_visible())
            a = self.amounts(page)
            self.assertEqual((a["bills"], a["rest"]), (money0(api["bills_cents"]), money0(api["spend_cents"] - api["bills_cents"])))
            page.click("#sp-bills"); page.wait_for_timeout(500)
            rest = api["spend_cents"] - api["bills_cents"]
            self.assertEqual(self.txt(page, ".sp-ring .t-hero"), money0(rest))
            ids = page.evaluate("() => [...document.querySelectorAll('.sp-row.cat')].map((r) => r.dataset.teachId)")
            self.assertEqual(ids, [x["id"] for x in api["buckets"] if not x["bill"]])
            self.go(page, "#/spending?period=month")
            self.assertFalse(page.locator("#sp-bills").is_checked())
            self.assertEqual(self.txt(page, ".sp-ring .t-hero"), money0(rest))
            page.click("#sp-bills"); page.wait_for_timeout(500)
            self.assertEqual(self.txt(page, ".sp-ring .t-hero"), money0(api["spend_cents"]))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_each_ring_segment_takes_its_rows_icon_colour_and_month_tiles_fit_a_phone(self):
        cents = {x["id"]: x["cents"] for x in self.api("GET", "/api/periods", query={"kind": "month"})["buckets"]}
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            page.set_viewport_size({"width": 390, "height": 844})
            self.go(page, "#/spending?period=month")
            ids = page.evaluate("() => [...document.querySelectorAll('.sp-row.cat')].map((r) => r.dataset.teachId)")
            ranked = sorted((i for i in ids if cents[i] > 0), key=lambda i: -cents[i])
            self.assertGreaterEqual(len(ranked), 3)
            rows = dict(page.evaluate("() => [...document.querySelectorAll('.sp-row.cat')].map((r) => [r.dataset.teachId, "
                                      "[r.querySelector('.tile').style.getPropertyValue('--c').trim(), r.querySelector('.sw').style.background]])"))
            want = [rows[i][0] for i in ranked[:6]] + (["var(--other)"] if len(ranked) > 6 else [])
            self.assertEqual(page.eval_on_selector_all(".sp-ring svg circle", "els => els.map((e) => e.getAttribute('stroke')).filter(Boolean)"), want,
                             "largest first, each segment in its row's icon colour")
            self.assertEqual(len(set(want[:6])), len(want[:6]), "the top segments are told apart by colour")
            self.assertEqual([rows[i][1] for i in ranked[:6]], want[:6], "each row swatch matches its ring segment")
            self.assertTrue(all(rows[i][1] == "var(--other)" for i in ranked[6:]))
            labels = page.eval_on_selector_all(".sp-summary .sp-row .t, .sp-legend span, .sp-plan .t", "els => els.map((e) => e.textContent.trim())")
            self.assertIn("Total spend", labels)
            self.assertEqual([t for t in labels if any(w[:1].isupper() for w in t.split()[1:])], [], "labels are in sentence case")
            spend = page.inner_text(".sp-summary [data-k=spend] .s")
            if "so far" in spend.replace("\u00a0", " "):
                self.assertIn("\u00a0so\u00a0far", spend, "'so far' never wraps onto a line of its own")
            for kind in ("week", "month", "quarter", "year"):
                self.go(page, f"#/spending?period={kind}")
                t = page.evaluate("""() => { const row = document.querySelector('.sp-tiles'), on = row.querySelector('.sp-tile.on').getBoundingClientRect();
                  const ts = [...row.querySelectorAll('.sp-tile')].map((x) => x.getBoundingClientRect());
                  return { vw: document.documentElement.clientWidth, cls: row.className, scrolls: row.scrollWidth > row.clientWidth + 1,
                    on: [on.left, on.right], first: ts[0].left, last: ts[ts.length - 1].right, widths: ts.map((x) => x.width) }; }""")
                with self.subTest(kind=kind):
                    self.assertTrue(all(47.5 <= w <= 56.5 for w in t["widths"]), t["widths"])
                    self.assertTrue(16 <= t["on"][0] and t["on"][1] <= t["vw"] - 16, "the chosen tile is whole and clear of the edges")
                    if t["scrolls"]:
                        self.assertIn("fade-l", t["cls"], "a fade shows the row scrolls back to earlier periods")
                        self.assertNotIn("fade-r", t["cls"], "scrolled to the current period, nothing is hidden on the right")
                    else:
                        self.assertNotIn("fade-", t["cls"], "no fade when every tile fits")
                        self.assertAlmostEqual(t["first"], t["vw"] - t["last"], delta=1, msg="the row is centred")
            self.go(page, "#/spending?period=month")
            if page.evaluate("() => { const r = document.querySelector('.sp-tiles'); return r.scrollWidth > r.clientWidth + 1; }"):
                page.evaluate("() => { const r = document.querySelector('.sp-tiles'); r.scrollLeft = 0; r.dispatchEvent(new Event('scroll')); }")
                page.wait_for_function("() => document.querySelector('.sp-tiles').classList.contains('fade-r')")
                self.assertNotIn("fade-l", page.get_attribute(".sp-tiles", "class"))
            page.set_viewport_size({"width": 440, "height": 956})
            self.go(page, "#/spending?period=year")
            self.assertEqual(page.evaluate("() => { const r = document.querySelector('.sp-tiles'); return r.scrollWidth > r.clientWidth + 1 ? r.className : 'fits'; }"), "fits",
                             "a short row fits a large phone without fades")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_week_order_folders_and_plan(self):
        w = self.api("GET", "/api/periods", query={"kind": "week"})
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.go(page, "#/spending?period=week")
            amts = page.evaluate("() => [...document.querySelectorAll('.sp-break .list .sp-row .amt')].map((a) => a.textContent)")
            want = sorted(w["rows"], key=lambda t: t["amount_cents"])[:12]
            self.assertEqual(len(amts), len(want))
            page.click(".sp-seg button[data-sort=date]"); page.wait_for_timeout(400)
            self.assertEqual(page.locator(".sp-seg button[aria-pressed=true]").get_attribute("data-sort"), "date")
            foot = self.txt(page, ".sp-foot")
            self.assertTrue(foot.startswith(f"{len(w['rows'])} charges"), foot)
            self.assertTrue(foot.endswith("$" + f"{-sum(t['amount_cents'] for t in w['rows']) / 100:,.2f}"), foot)
            page.locator(".sp-break .list .sp-row").first.click(); page.wait_for_selector(".sheet")
            page.keyboard.press("Escape")
            self.go(page, "#/spending?period=month")
            page.click("#view .band [role=tab]:has-text('Folders')"); page.wait_for_selector("[data-k=folder]")
            names = page.locator("a[data-k=folder] .t").all_inner_texts()
            self.assertTrue(names)
            self.assertEqual(page.locator(".card [data-act=f-new]").count(), 1)
            self.go(page, "#/spending?period=month")
            self.assertEqual(page.locator(".sp-plan").count(), 0)
            self.api("POST", "/api/plan/suggest", {})
            try:
                self.go(page, "#/spending?period=month")
                pl = self.api("GET", "/api/plan", query={"month": "2030-06"})
                self.assertEqual(self.txt(page, ".sp-left"), money0(pl["left_cents"]))
                self.assertEqual(page.locator(".sp-mring").count(), min(6, len([r for r in pl["rows"] if r["planned_cents"] > 0])))
                self.assertEqual(page.locator(".sp-plan a").first.get_attribute("href"), "#/spending?view=plan")
                self.go(page, "#/spending?period=quarter")
                self.assertEqual(page.locator(".sp-plan").count(), 0)
            finally:
                self.hub.hub.execute("DELETE FROM budgets"); self.hub.hub.commit(); self.hub._version += 1
            ctx.close(); b.close()
        self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SpendingChromium(_Spending, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class SpendingWebKit(_Spending, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
