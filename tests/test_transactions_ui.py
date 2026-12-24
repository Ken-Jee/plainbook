from __future__ import annotations

import re
import unittest
from collections import defaultdict

from moneyhub_oss import engine
from tests.test_browser_ux import _ControlTargets, _Layout, _LinkTargets, _Server, _available

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


def cents(text: str) -> int:
    m = re.search(r"([−-])?\+?\$([\d,]+)(?:\.(\d\d))?", text)
    v = int(m.group(2).replace(",", "")) * 100 + int(m.group(3) or 0)
    return -v if m.group(1) else v


def spend(rows) -> int:
    return -sum(t["amount_cents"] for t in rows if engine.is_spend({**t, "role": t["role"]}))


class Api(_Server):
    def all_rows(self, **q):
        out, off = [], 0
        while True:
            d = self.api("GET", "/api/transactions", query={**q, "limit": "500", "offset": str(off)})
            out += d["items"]
            if d["next_offset"] is None:
                return out
            off = d["next_offset"]

    def test_unfiltered_strips_are_spendings_month_figures(self):
        d = self.api("GET", "/api/transactions", query={"limit": "100"})
        self.assertFalse(d["filtered"])
        tiles = {t["start"][:7]: t["spend_cents"] for t in self.api("GET", "/api/periods", query={"kind": "month"})["tiles"]}
        self.assertTrue(d["months"])
        for m, v in d["months"].items():
            self.assertEqual(v["spend_cents"], tiles[m], m)
        rows = self.all_rows()
        by_day = defaultdict(int)
        for t in rows:
            if t["spend"]:
                by_day[t["date"][:10]] += -t["amount_cents"]
        for day, v in d["days"].items():
            self.assertEqual(v, by_day[day], day)
        self.assertEqual(set(d["days"]), {t["date"][:10] for t in d["items"]})

    def test_filtered_strips_and_days_cover_every_matching_row(self):
        q = {"category": "dining"}
        d = self.api("GET", "/api/transactions", query={**q, "limit": "5"})
        self.assertTrue(d["filtered"])
        rows = self.all_rows(**q)
        for m, v in d["months"].items():
            got = [t for t in rows if t["date"].startswith(m)]
            self.assertEqual(v["count"], len(got))
            self.assertEqual(v["spend_cents"], -sum(t["amount_cents"] for t in got if t["spend"]))
        self.assertTrue(self.api("GET", "/api/transactions", query={"q": "a"})["filtered"])
        dm = self.api("GET", "/api/transactions", query={"month": "2030-05"})
        self.assertFalse(dm["filtered"])

    def test_footer_covers_the_rows_shown_so_far(self):
        p1 = self.api("GET", "/api/transactions", query={"limit": "40"})
        p2 = self.api("GET", "/api/transactions", query={"limit": "40", "offset": "40"})
        rows = p1["items"] + p2["items"]
        for page, shown in ((p1, p1["items"]), (p2, rows)):
            s = page["shown"]
            self.assertEqual(s["count"], len(shown))
            self.assertEqual(s["spent_cents"], -sum(t["amount_cents"] for t in shown if t["spend"]))
            self.assertEqual(s["income_cents"], sum(t["amount_cents"] for t in shown if t["role"] == "income" and t["amount_cents"] > 0))
        self.assertTrue(any(t["amount_cents"] > 0 and t["role"] != "income" for t in rows))

    def test_category_footer_equals_its_rows_and_spendings_figure(self):
        p = self.api("GET", "/api/periods", query={"kind": "month"})
        for b in p["buckets"]:
            c = self.api("GET", f"/api/category/{b['id']}", query={"period": "month"})
            self.assertEqual(c["range"], {"from": p["start"], "to": min(p["end"], "2030-06-15"), "period": "month"})
            self.assertEqual(c["foot"]["spent_cents"], b["cents"], b["id"])
            self.assertEqual(c["foot"]["count"], c["transactions_total"])
            self.assertEqual(c["foot"]["spent_cents"], -sum(t["amount_cents"] for t in c["transactions"] if t["spend"]))
        q = self.api("GET", "/api/periods", query={"kind": "quarter", "at": "2030-02-01"})
        for b in q["buckets"]:
            c = self.api("GET", f"/api/category/{b['id']}", query={"from": q["start"], "to": q["end"]})
            self.assertEqual(c["foot"]["spent_cents"], b["cents"], b["id"])
        c = self.api("GET", "/api/category/dining", query={"month": "2030-05"})
        self.assertEqual(c["foot"]["spent_cents"], next(m["cents"] for m in c["monthly"] if m["month"] == "2030-05"))

    def test_category_filters_and_sort(self):
        base = self.api("GET", "/api/category/dining")
        self.assertEqual(base["range"], {})
        dates = [t["date"] for t in base["transactions"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        old = self.api("GET", "/api/category/dining", query={"sort": "old"})["transactions"]
        self.assertEqual([t["date"] for t in old], sorted(t["date"] for t in old))
        big = self.api("GET", "/api/category/dining", query={"sort": "big"})["transactions"]
        self.assertEqual([t["amount_cents"] for t in big], sorted(t["amount_cents"] for t in big))
        out = self.api("GET", "/api/category/dining", query={"amount": "out"})
        self.assertTrue(all(t["amount_cents"] < 0 for t in out["transactions"]))
        acct = base["accounts"][0]["account_id"]
        one = self.api("GET", "/api/category/dining", query={"account": acct})
        self.assertTrue(all(t["account_id"] == acct for t in one["transactions"]))
        self.assertEqual(one["foot"]["count"], self.api("GET", "/api/transactions", query={"category": "dining", "account": acct})["total"])
        rng = self.api("GET", "/api/category/dining", query={"from": "2030-05-01", "to": "2030-05-10"})
        self.assertTrue(all("2030-05-01" <= t["date"] <= "2030-05-10" for t in rng["transactions"]))
        for bad in ({"sort": "x"}, {"amount": "x"}, {"from": "junk"}):
            st, _ = self.hub.handle("GET", "/api/category/dining", bad, None)
            self.assertEqual(st, 400, bad)


class _Browser:
    engine = "chromium"

    def open(self, p, route, scheme="light"):
        b, ctx, page, errors = self.page(p, self.engine, scheme)
        page.goto(self.base + "/" + route)
        page.wait_for_selector(".txl, .empty")
        page.wait_for_timeout(300)
        return b, ctx, page, errors

    def test_transactions_totals_and_taps(self):
        d = self.api("GET", "/api/transactions", query={"limit": "100"})
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page, errors = self.open(p, "#/transactions", scheme)
                strips = page.eval_on_selector_all(".mstrip", "els => els.map(e => [e.dataset.month, e.querySelector('span').textContent, e.getAttribute('href')])")
                self.assertEqual([s[0] for s in strips], sorted(d["months"], reverse=True))
                for m, text, href in strips:
                    self.assertEqual(cents(text), d["months"][m]["spend_cents"], m)
                    self.assertTrue(text.endswith("spent overall"))
                    self.assertEqual(href, f"#/spending?month={m}")
                heads = page.eval_on_selector_all(".dhead", "els => els.map(e => [e.dataset.day, e.querySelector('span:last-child').textContent, e.getAttribute('href')])")
                for day, text, href in heads:
                    self.assertEqual(cents(text) if text else 0, d["days"][day], day)
                    self.assertIn(f"from={day}&to={day}", href)
                rows = page.query_selector_all(".txl .row.tx")
                self.assertEqual(len(rows), len(d["items"]))
                box = rows[1].bounding_box()
                self.assertGreaterEqual(round(box["height"]), 72)
                self.assertEqual(round(box["x"]), 0)
                self.assertEqual(round(box["width"]), page.evaluate("innerWidth"))
                for t, r in zip(d["items"], rows):
                    amt = r.query_selector(".amt")
                    txt, green = amt.inner_text(), amt.query_selector(".pos") is not None
                    self.assertEqual(cents(txt), abs(t["amount_cents"]))
                    self.assertEqual(txt.startswith("+"), t["amount_cents"] > 0)
                    self.assertEqual(green, t["amount_cents"] > 0 and t["role"] == "income", t["merchant"])
                foot = page.inner_text("[data-foot]")
                s = d["shown"]
                self.assertIn(f"{s['count']} newest shown", foot)
                self.assertEqual(cents(foot.split("·")[0].split("shown")[1]), s["spent_cents"])
                self.assertEqual(cents(foot.split("·")[1]), s["income_cents"])
                if scheme == "light":
                    page.click("[data-act=more]"); page.wait_for_function("() => document.querySelectorAll('.txl .row.tx').length > 100")
                    d2 = self.api("GET", "/api/transactions", query={"limit": "100", "offset": "100"})
                    n = len(d["items"]) + len(d2["items"])
                    self.assertEqual(len(page.query_selector_all(".txl .row.tx")), n)
                    foot = page.inner_text("[data-foot]")
                    self.assertEqual(cents(foot.split("·")[0].split("shown")[1]), d2["shown"]["spent_cents"])
                    months = {**d["months"], **d2["months"]}
                    for m, text in page.eval_on_selector_all(".mstrip", "els => els.map(e => [e.dataset.month, e.querySelector('span').textContent])"):
                        self.assertEqual(cents(text), months[m]["spend_cents"])
                    self.assertEqual(len(page.query_selector_all(".mstrip")), len({t["date"][:7] for t in d["items"] + d2["items"]}))
                    self.assertEqual(len(page.query_selector_all(".dhead")), len({t["date"][:10] for t in d["items"] + d2["items"]}))
                    first = page.query_selector(".txl .row.tx")
                    while page.query_selector("[data-act=more]"):
                        n = len(page.query_selector_all(".txl .row.tx"))
                        page.click("[data-act=more]"); page.wait_for_function("(n) => document.querySelectorAll('.txl .row.tx').length > n", arg=n)
                    self.assertEqual(len(page.query_selector_all(".txl .row.tx")), d["total"])
                    days = page.eval_on_selector_all(".txl-day", "els => els.map(e => [e.previousElementSibling.dataset.day, [...e.querySelectorAll('.row.tx')].map(r => r.dataset.id)])")
                    want = defaultdict(list)
                    for t in Api.all_rows(self):
                        want[t["date"][:10]].append(t["id"])
                    self.assertEqual(days, [[k, ids] for k, ids in want.items()])
                    strips = page.eval_on_selector_all(".mstrip", "els => els.map(e => e.dataset.month)")
                    self.assertEqual(strips, list(dict.fromkeys(k[:7] for k in want)))
                    self.assertTrue(first.evaluate("e => e.isConnected"), "Show more redrew the rows already shown")
                    day = heads[0][0]
                    page.click(f".dhead[data-day='{day}']"); page.wait_for_url(f"**from={day}&to={day}")
                    page.wait_for_selector(".mstrip span"); page.wait_for_timeout(300)
                    self.assertTrue(page.inner_text(".mstrip span").endswith("spent"))
                ctx.close(); b.close()
                self.assertEqual(errors, [], scheme)

    def test_filtered_footer_equals_the_rows(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.open(p, "#/transactions?category=dining&month=2030-05")
            rows = self.api("GET", "/api/transactions", query={"category": "dining", "month": "2030-05", "limit": "100"})
            self.assertLess(rows["total"], 100)
            foot = page.inner_text("[data-foot]")
            n = len(page.query_selector_all(".txl .row.tx"))
            self.assertEqual(n, rows["total"])
            self.assertTrue(foot.startswith(f"{n} transactions"), foot)
            shown = sum(cents(a) for a in page.eval_on_selector_all(".txl .row.tx .amt", "els => els.map(e => e.textContent)") if not a.startswith("+"))
            refunds = sum(cents(a) for a in page.eval_on_selector_all(".txl .row.tx .amt", "els => els.map(e => e.textContent)") if a.startswith("+"))
            self.assertEqual(cents(foot.split("transactions")[1]), shown - refunds)
            page.click(".search-clear"); page.wait_for_url("**#/transactions")
            page.wait_for_function("() => !document.querySelector('.search-clear') && document.querySelector('.mstrip span').textContent.endsWith('spent overall')")
            ctx.close(); b.close()
            self.assertEqual(errors, [])

    def test_category_page(self):
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page, errors = self.open(p, "#/category?id=dining&period=month", scheme)
                c = self.api("GET", "/api/category/dining", query={"period": "month"})
                bg = page.evaluate("[getComputedStyle(document.querySelector('.band.wnav')).backgroundImage, getComputedStyle(document.querySelector('.top')).backgroundColor, getComputedStyle(document.body).getPropertyValue('--surface')]")
                surface = page.evaluate("(() => { const e = document.createElement('i'); e.style.color = 'var(--surface)'; document.body.append(e); const c = getComputedStyle(e).color; e.remove(); return c; })()")
                self.assertEqual(bg[1], surface)
                self.assertIn(surface, bg[0])
                self.assertEqual(page.inner_text(".band.wnav .band-title").strip(), c["node"]["label"])
                cells = page.eval_on_selector_all(".fcell", "els => els.map(e => e.innerText.replace(/\\s+/g, ' ').trim())")
                self.assertEqual([x.split(" ")[0] for x in cells], ["Dates", "Amounts", "Accounts"])
                self.assertIn("Jun 1 – Jun 15", cells[0])
                rows = page.query_selector_all(".catrows .row.tx")
                self.assertEqual(len(rows), c["transactions_total"])
                foot = page.inner_text("[data-foot]")
                self.assertTrue(foot.startswith(f"{c['foot']['count']} transactions"), foot)
                self.assertEqual(cents(foot.split("transactions")[1]), c["foot"]["spent_cents"])
                self.assertEqual(sum(cents(r.query_selector(".amt").inner_text()) for r in rows), c["foot"]["spent_cents"])
                self.assertTrue(rows[0].query_selector(".s").inner_text().startswith("June "))
                if scheme == "light":
                    page.click(".sortchip"); page.wait_for_selector(".sheet"); page.click(".sheet [data-v=old]"); page.wait_for_url("**sort=old**")
                    page.wait_for_function("() => document.querySelector('.sortchip').textContent.startsWith('Oldest')")
                    first = page.eval_on_selector(".catrows .row.tx", "e => e.dataset.id")
                    self.assertEqual(first, self.api("GET", "/api/category/dining", query={"period": "month", "sort": "old"})["transactions"][0]["id"])
                    page.click(".fcell[data-k=dates]"); page.wait_for_selector(".sheet"); page.click(".sheet [data-k=month][data-v='']")
                    page.wait_for_function("() => document.querySelector('.fcell[data-k=dates] b').textContent === 'All dates'")
                    allc = self.api("GET", "/api/category/dining", query={"sort": "old"})
                    self.assertTrue(page.inner_text("[data-foot]").startswith(f"{allc['foot']['count']} transactions"))
                    page.click(".fcell[data-k=amount]"); page.wait_for_selector(".sheet"); page.click(".sheet [data-v=out]")
                    page.wait_for_function("() => document.querySelector('.fcell[data-k=amount] b').textContent === 'Charges'")
                    out = self.api("GET", "/api/category/dining", query={"sort": "old", "amount": "out"})
                    self.assertEqual(len(page.query_selector_all(".catrows .row.tx")), min(50, out["transactions_total"]))
                    bb = page.query_selector(".nav-back").bounding_box()
                    self.assertGreaterEqual(min(bb["width"], bb["height"]), 44)
                    page.click(".cat-more summary >> text=Per month"); page.wait_for_selector(".cat-hero .hero", state="visible")
                    self.assertEqual(page.inner_text("[data-k=count] .k-n"), str(allc["stats"]["count"]))
                ctx.close(); b.close()
                self.assertEqual(errors, [], scheme)


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TransactionsChromium(_Browser, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class TransactionsWebKit(_Browser, _Server):
    engine = "webkit"


class _Screens:
    SCREENS = ROUTES = ["#/transactions", "#/transactions?category=dining", "#/category?id=dining&period=month", "#/category?id=dining&month=2030-05&sort=big"]
    SHEETS = [("#/category?id=dining&period=month", ".fcell[data-k=dates]"), ("#/category?id=dining&period=month", ".sortchip"),
              ("#/category?id=dining&period=month", ".fcell[data-k=account]")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 20, 6, 60


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TransactionsLinkTargets(_Screens, _LinkTargets, _Server):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TransactionsControlTargets(_Screens, _ControlTargets, _Server):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class TransactionsLayout(_Screens, _Layout, _Server):
    pass


if __name__ == "__main__":
    unittest.main()
