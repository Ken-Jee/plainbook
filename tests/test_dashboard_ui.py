from __future__ import annotations

import unittest
import sqlite3
from contextlib import closing
from datetime import date

from tests.test_browser_ux import _ControlTargets, _Layout, _LinkTargets, _Server, _available, money0, money_cents

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

SCREENS = ["#/dashboard", "#/more", "#/networth"]


class _Screens:
    SCREENS = ROUTES = SCREENS
    SHEETS = [("#/dashboard", "[data-card=safe] .db-label .info"), ("#/dashboard", "[data-k=net-cash] .info"),
              ("#/recurring?view=paychecks", ".pcol .amt-edit"), ("#/recurring?view=paychecks", "[data-sheet=adjust]")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 8, 0, 12


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class DashboardLinkTargetsChromium(_Screens, _LinkTargets, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class DashboardLinkTargetsWebKit(_Screens, _LinkTargets, _Server):
    engine = "webkit"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class DashboardControlTargetsChromium(_Screens, _ControlTargets, _Server):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class DashboardLayoutChromium(_Screens, _Layout, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class DashboardLayoutWebKit(_Screens, _Layout, _Server):
    engine = "webkit"


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


class _Dashboard:
    engine = "chromium"

    def go(self, page, h="#/dashboard", wait=".db-carousel"):
        page.goto("about:blank"); page.goto(self.base + "/" + h); page.wait_for_selector(wait); page.wait_for_timeout(300)

    def txt(self, page, sel):
        return " ".join(page.locator(sel).first.inner_text().replace("≈", "").split())

    def test_carousel_cards_match_the_api(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            h = self.api("GET", "/api/home")
            mo = self.api("GET", "/api/periods", query={"kind": "month"})
            self.go(page)
            self.assertEqual(self.txt(page, "[data-card=spend] .hero"), money0(mo["spend_cents"]))
            d = mo["spend_cents"] - mo["prev"]["to_date_cents"]
            self.assertEqual(self.txt(page, "[data-card=spend] .db-delta"), f"{money0(abs(d))} {'above' if d >= 0 else 'below'} last month")
            self.assertEqual(page.locator("[data-card=spend] .db-chart .db-dot").count(), 1)
            self.assertIn("LAST MONTH", self.txt(page, "[data-card=spend] .db-lab"))
            nw, hist = h["net_worth"], h["net_worth_history"]
            self.assertEqual(self.txt(page, "[data-card=net-worth] .hero"), money0(nw["total_cents"]))
            partial = [x for x in hist if x.get("partial")][-31:]
            if partial:
                self.assertIn("Reconstructed partial history", self.txt(page, "[data-card=net-worth] .nw-partial"))
                self.assertEqual(page.locator("[data-card=net-worth] .db-delta").count(), 0)
            elif len(hist) > 30:
                dn = nw["total_cents"] - hist[-31]["cents"]
                self.assertEqual(self.txt(page, "[data-card=net-worth] .db-delta"), f"{money0(abs(dn))} {'above' if dn >= 0 else 'below'} 30 days ago")
            self.assertEqual(hist[-1]["cents"], nw["total_cents"])
            self.assertEqual(self.txt(page, "[data-card=safe] .hero"), money0(h["safe"]["safe_cents"]))
            self.assertEqual(page.locator(".db-dots i").count(), 3)
            self.assertEqual(page.evaluate("[...document.querySelectorAll('.db-dots i')].map((i) => i.classList.contains('on'))"), [True, False, False])
            page.evaluate("(() => { const c = document.querySelector('.db-carousel'); c.scrollLeft = c.children[1].offsetLeft - c.children[0].offsetLeft; })()")
            page.wait_for_selector(".db-dots i:nth-child(2).on")
            peek = page.evaluate("(() => { const c = document.querySelector('.db-carousel'); c.scrollLeft = 0; const r = c.children[1].getBoundingClientRect(); return innerWidth - r.left; })()")
            self.assertGreaterEqual(peek, 6); self.assertLessEqual(peek, 10)
            for card, want in (("spend", "#/spending?period=month"), ("net-worth", "#/networth"), ("safe", "#/recurring?view=paychecks")):
                self.assertEqual(page.get_attribute(f"[data-card={card}] a.db-go", "href"), want)
            page.click("[data-card=spend] a.db-go"); page.wait_for_selector(".sp-summary")
            self.assertEqual(page.get_attribute(".sp-chips .chip.on", "data-period"), "month")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_balance_tile_and_safe_math(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            h = self.api("GET", "/api/home")
            bal, s = h["balance"], h["safe"]
            self.assertEqual(bal["available_cents"], s["available_cents"])
            self.assertEqual(bal["posted_cents"] + bal["pending_cents"], bal["available_cents"])
            self.go(page)
            self.assertEqual(self.txt(page, "[data-k=balance] [data-k=available] b"), money0(bal["available_cents"]))
            self.assertEqual(self.txt(page, "[data-k=balance] [data-k=posted] b"), money0(bal["posted_cents"]))
            self.assertEqual(self.txt(page, "[data-k=balance] [data-k=pending] b").replace("−", "-"), money0(bal["pending_cents"]).replace("−", "-"))
            order = page.evaluate("[...document.querySelectorAll('[data-k=balance], .db-carousel, .db-tiles, .db-accts')].map((e) => e.className.split(' ').pop())")
            self.assertEqual(order[:2], ["bal-tile", "db-carousel"])
            self.assertLess(order.index("db-tiles"), order.index("db-accts"))
            self.assertEqual(page.get_attribute(".db-carousel > .db-card:first-child", "data-card"), "safe")
            eq = "[data-card=safe] .safe-eq"
            self.assertEqual(self.txt(page, f"{eq} [data-k=available] b"), money0(s["available_cents"]))
            self.assertEqual(self.txt(page, f"{eq} [data-k=bills] b"), money0(max(0, s["bills_cents"])))
            self.assertEqual(self.txt(page, f"{eq} [data-k=safe] b"), money0(s["safe_cents"]))
            self.assertEqual(s["available_cents"] - s["bills_cents"], s["safe_cents"])
            if page.locator(".card.action .t").count():
                xs = page.evaluate("""() => { const x = (s) => document.querySelector(s).getBoundingClientRect().left;
                  return [x('.card.action .eyebrow'), x('[data-card=safe] .db-go .main .t, [data-card=safe] .db-go .t'), x('.db-accts .row .main .t')]; }""")
                self.assertLessEqual(max(xs) - min(xs), 0.6, xs)
            page.click(f"{eq} button[data-k=bills]"); page.wait_for_selector(".sheet .kv")
            self.assertEqual(page.locator(".sheet .kv").count() >= s["bills_count"] + 2, True)
            if any(x.get("estimate") for x in s["bills"]):
                self.assertIn("Estimated", self.txt(page, "[data-card=safe] .legend"))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_safe_row_figures_are_whole_dollars_and_fit_a_phone(self):
        """Available − bills = Safe on Home and Paychecks: all three figures round like each other and none is cut off at 390px."""
        def approx(cents):
            return ("≈" if cents % 100 else "") + money0(cents)
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.assertEqual(page.viewport_size["width"], 390)
            s, cur = self.api("GET", "/api/home")["safe"], self.api("GET", "/api/planner")["current"]
            for route, wait, bills in (("#/dashboard", "[data-card=safe] .safe-eq", s["bills_cents"]),
                                       ("#/recurring?view=paychecks", ".pnow .safe-eq", cur["bills_cents"])):
                self.go(page, route, wait)
                got = page.eval_on_selector(wait, """(eq) => [...eq.querySelectorAll('.eq-cell b')].map((b) => [b.textContent.trim(), b.scrollWidth, b.clientWidth])""")
                self.assertEqual(len(got), 3, route)
                self.assertEqual(got[1][0], approx(max(0, bills)), route)
                for text, scroll, client in got:
                    self.assertLessEqual(scroll, client, f"{route}: {text} is cut off")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_accounts_groups(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            accts = self.api("GET", "/api/accounts")["accounts"]
            self.go(page)
            groups = page.evaluate("""[...document.querySelectorAll('.db-acct')].map((g) => ({ k: g.dataset.k,
                amt: g.querySelector('summary .amt').textContent.trim(),
                ids: [...g.querySelectorAll('.db-acct-list a')].map((a) => decodeURIComponent(a.getAttribute('href').split('id=')[1])) }))""")
            ids = [i for g in groups for i in g["ids"]]
            self.assertEqual(sorted(ids), sorted(a["account_id"] for a in accts))
            by = {a["account_id"]: a for a in accts}
            for g in groups:
                with self.subTest(group=g["k"]):
                    self.assertEqual(g["amt"], money0(sum(by[i]["current_cents"] or 0 for i in g["ids"])))
            chk = sum(a["current_cents"] for a in accts if a["type"] == "depository" and a["subtype"] == "checking")
            cards = sum(a["current_cents"] for a in accts if a["type"] == "credit")
            self.assertEqual(self.txt(page, "[data-k=net-cash] .amt"), money0(chk - cards))
            self.assertEqual([g["k"] for g in groups], ["checking", "cards", "savings"])
            page.click(".db-acct[data-k=cards] > summary")
            page.wait_for_selector(".db-acct[data-k=cards][open] .db-acct-list a")
            page.click(".db-acct[data-k=cards] .db-acct-list a"); page.wait_for_selector(".band .back")
            self.assertIn("#/account?id=", page.url)
            self.go(page)
            self.assertEqual(page.get_attribute(".eyebrow-row a[href='#/connections']", "href"), "#/connections")
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_sync_line_and_attention(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.go(page)
            self.assertEqual(page.locator(".db-attn").count(), 0)
            self.assertTrue(self.txt(page, ".db-sync"))  # Home still says when it last synced
            # Resync lives in one place: Settings › Sync and checks, which the "as of" pill opens
            self.assertEqual(page.locator("#view [data-act=resync], .top [data-act=resync]").count(), 0)
            posts = []
            page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/api/sync") else None)
            page.click("#asof")
            page.click(".sheet [data-k=sync-status][open] [data-act=resync]")
            page.wait_for_selector("#toast.show")
            self.assertEqual(len(posts), 1)
            with closing(sqlite3.connect(self.hub.cfg.bank_db)) as db, db:
                original = db.execute("SELECT item_id, last_sync_ok FROM items").fetchall()
                db.execute("UPDATE items SET last_sync_ok=0")
            try:
                self.go(page)
                self.assertEqual(page.locator(".db-attn").count(), 1)
                self.assertEqual(page.get_attribute(".db-attn", "href"), "#/connections")
                box = page.locator(".db-attn").bounding_box()
                self.assertGreaterEqual(box["height"], 44)
            finally:
                with closing(sqlite3.connect(self.hub.cfg.bank_db)) as db, db:
                    db.executemany("UPDATE items SET last_sync_ok=? WHERE item_id=?", [(ok, key) for key, ok in original])
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_upcoming_recent_plan_and_more(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            h = self.api("GET", "/api/home")
            today = h["meta"]["today"]
            rec = self.api("GET", "/api/recurring")
            self.go(page)
            wk = sum(u["amount_cents"] for u in rec["upcoming"] if not u.get("late") and 0 <= _days(today, u["date"]) <= 7)
            self.assertIn(f"{money_cents(wk)} next 7 days", self.txt(page, ".eyebrow-row:has(+ .db-tiles)"))
            self.assertLessEqual(page.locator(".db-tile").count(), 6)
            tx = self.api("GET", "/api/transactions", query={"limit": "5"})["items"]
            self.assertEqual(page.eval_on_selector_all(".db-recent [data-sheet=txn]", "els => els.map((e) => e.dataset.id)"), [t["id"] for t in tx][:5])
            week = self.api("GET", "/api/periods", query={"kind": "week"})
            self.assertEqual(week["spend_cents"], h["week"]["spent_cents"])
            self.assertIn(f"{money0(week['spend_cents'])} spent this week", self.txt(page, ".eyebrow-row:has(+ .db-recent)"))
            self.assertEqual(page.get_attribute(".db-recent a.btn.outline", "href"), "#/transactions")
            for t in tx:
                amt = self.txt(page, f".db-recent [data-id='{t['id']}'] .amt")
                self.assertEqual(amt.startswith("+"), t["amount_cents"] > 0, amt)
            self.assertEqual(page.locator(".sp-plan").count(), 0)
            self.api("POST", "/api/plan/suggest", body={})
            try:
                self.go(page, wait=".sp-plan")
                self.assertEqual(page.locator(".sp-plan").count(), 1)
            finally:
                self.hub.hub.execute("DELETE FROM budgets"); self.hub.hub.commit(); self.hub._version += 1
            self.go(page)
            self.assertEqual(self.txt(page, ".db-more [data-k=cash]"), money0(h["net_worth"]["cash_cents"]))
            self.assertEqual(self.txt(page, ".db-more [data-k=month]"), money0(h["month"]["spent_cents"]))
            ctx.close(); b.close()
        self.assertEqual(errors, [])

    def test_more_screen(self):
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page, errors = self.page(p, self.engine, scheme)
                d = self.api("GET", "/api/accounts")
                self.go(page, "#/networth", ".nw-hero")
                self.assertEqual(self.txt(page, ".band-title"), "Net worth")
                self.assertEqual(page.locator(".nw-tabs, .nw-summary").count(), 0, "one page: no Summary / Assets / Debt tabs and no Summary list")
                hero = page.evaluate("(() => { const h = getComputedStyle(document.querySelector('.hero-card .hero')).color, b = getComputedStyle(document.body).color; return [h, b]; })()")
                self.assertEqual(hero[0], hero[1], scheme)
                self.assertEqual(self.txt(page, ".nw-hero .hero"), money0(d["net_worth"]["total_cents"]))
                order = page.evaluate("() => [...document.querySelectorAll('.nw-hero, .nw-sec')].map((e) => e.dataset.k || 'hero')")
                self.assertEqual(order, ["hero", "nw-assets", "nw-debt"], "the figure and chart, then Assets, then Debt")
                self.assertIn(money0(d["net_worth"]["assets_cents"]), self.txt(page, "[data-k=nw-assets]"))
                self.assertIn(money0(d["net_worth"]["liabilities_cents"]), self.txt(page, "[data-k=nw-debt]"))
                for key, types in (("nw-assets", ("depository", "investment")), ("nw-debt", ("credit", "loan"))):
                    ids = page.evaluate("""(key) => { const out = []; let e = document.querySelector(`[data-k=${key}]`).nextElementSibling;
                      for (; e && !e.classList.contains('nw-sec') && !e.classList.contains('nw-utilization') && !(e.nextElementSibling && e.nextElementSibling.dataset.group === 'Needs classification'); e = e.nextElementSibling)
                        e.querySelectorAll("a[href^='#/account?id=']").forEach((a) => out.push(decodeURIComponent(a.hash.split('id=')[1])));
                      return out; }""", key)
                    expected = [a for a in d["accounts"] if a["type"] in types]
                    self.assertEqual(sorted(ids), sorted(a["account_id"] for a in expected), key)
                    for account in expected:
                        self.assertEqual(self.txt(page, f"a[href='#/account?id={account['account_id']}'] .amt"), money0(account["current_cents"]))
                by_id = {a["account_id"]: a for a in d["accounts"]}
                for group in page.locator(".mo-accts").all():
                    group_ids = group.locator("a[href^='#/account?id=']").evaluate_all("els => els.map(e => decodeURIComponent(e.hash.split('id=')[1]))")
                    if group_ids and all(by_id[k]["current_cents"] is not None and by_id[k].get("valuation_bucket") != "unclassified" for k in group_ids):
                        self.assertIn(money0(sum(by_id[k]["current_cents"] for k in group_ids)), group.locator("xpath=preceding-sibling::*[1]").inner_text())
                page.click("#settings-btn"); page.wait_for_selector(".sheet .title:text-is('Settings')")
                ctx.close(); b.close()
                self.assertEqual(errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class DashboardChromium(_Dashboard, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class DashboardWebKit(_Dashboard, _Server):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
