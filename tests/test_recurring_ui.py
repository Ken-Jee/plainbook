from __future__ import annotations

import unittest
from datetime import date, timedelta

from tests.test_browser_ux import AS_OF, _ControlTargets, _Layout, _LinkTargets, _Server, _available, money0
from tests.test_trials_ui import _TrialServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

DAY = date.fromisoformat(AS_OF)
iso = lambda n: (DAY + timedelta(days=n)).isoformat()
days = lambda a: (date.fromisoformat(a) - DAY).days


def cents(c: int) -> str:
    return f"${c / 100:,.2f}"


class _Screens:
    SCREENS = ROUTES = ["#/recurring", "#/recurring?view=all"]
    SHEETS = [("#/recurring", "[data-sheet=paydays]"), ("#/recurring", ".rec-row .kebab")]
    MIN_LINKS, MIN_CHIPS, MIN_CONTROLS = 3, 0, 8


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class RecurringLinkTargetsChromium(_Screens, _LinkTargets, _TrialServer):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class RecurringControlTargetsChromium(_Screens, _ControlTargets, _TrialServer):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class RecurringLayoutChromium(_Screens, _Layout, _TrialServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class RecurringLayoutWebKit(_Screens, _Layout, _TrialServer):
    engine = "webkit"


class _Helpers:
    engine = "chromium"

    def go(self, page, h="#/recurring", wait=".coming"):
        page.goto("about:blank"); page.goto(self.base + "/" + h); page.wait_for_selector(wait); page.wait_for_timeout(300)

    def txt(self, page, sel):
        return " ".join(page.locator(sel).first.inner_text().replace("≈", "").split())


class _Upcoming(_Helpers):
    def test_coming_up_calendar_each_month_and_sections(self):
        rec = self.api("GET", "/api/recurring")
        sm = rec["summary"]
        ups = [u for u in rec["upcoming"] if u["date"] >= AS_OF or u.get("late")]
        wk = [u for u in ups if not u.get("late") and days(u["date"]) <= 7]
        self.assertTrue(any(u.get("keyed") for u in rec["upcoming"]), "keyed plans are in the one upcoming list")
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            self.go(page)
            self.assertEqual(self.txt(page, ".band .band-title"), "Bills")
            self.assertEqual(page.eval_on_selector_all(".band-tabs [role=tab]", "els => els.map((e) => [e.textContent, e.getAttribute('aria-selected')])"),
                             [["Upcoming", "true"], ["Calendar", "false"], ["Paychecks", "false"], ["All", "false"]])
            self.assertEqual(page.locator(".band [data-sheet=bill-edit]").count(), 1)
            line = f"{len(wk)} recurring charge{'' if len(wk) == 1 else 's'} for {cents(sum(u['amount_cents'] for u in wk))} in the next 7 days"
            self.assertEqual(self.txt(page, "[data-k=coming-line]"), line)
            self.assertEqual(self.txt(page, ".coming h2"), "Next 7 days")
            self.assertEqual(page.locator(".coming [data-k=soon]").count(), 1, "the 7-day list is the card's agenda")
            self.assertEqual(page.locator(".ccal").count(), 0, "Upcoming has no calendar; the Calendar tab keeps it")
            added = [x for x in rec["bills"] if not x.get("matched") and x.get("active") is not False and not x.get("ended") and x.get("kind") != "subscription"]
            notes = page.evaluate("() => [...document.querySelectorAll('.view *')].filter((e) => !e.children.length && e.textContent.includes('you added')).map((e) => e.closest('.card.stats') ? 'in-card' : 'outside')")
            self.assertEqual(notes, ["in-card"] if added else [], "the added-bills caveat is said once, inside the card")
            if added:
                foot = page.evaluate("() => { const f = document.querySelector('[data-k=bills-gap]').getBoundingClientRect(), card = document.querySelector('.card.stats').getBoundingClientRect(), last = [...document.querySelectorAll('.card.stats .stat')].map((s) => s.getBoundingClientRect().bottom); return [f.width, card.width, f.top, Math.max(...last), f.bottom, card.bottom]; }")
                self.assertAlmostEqual(foot[0], foot[1], delta=1, msg="the caveat runs the full width of the card")
                self.assertGreaterEqual(foot[2], foot[3] - 0.5, "the caveat sits below both columns")
                self.assertAlmostEqual(foot[4], foot[5], delta=1.5, msg="at the foot of the card")
            soon = sorted((u for u in ups if u.get("late") or days(u["date"]) <= 7), key=lambda u: (not u.get("late"), u["date"]))
            heads = page.eval_on_selector_all(".agenda .ag-day", "els => els.map((e) => [e.dataset.day, e.textContent.trim()])")
            self.assertEqual([h[0] for h in heads], list(dict.fromkeys("late" if u.get("late") else u["date"] for u in soon)), "one heading per day that has a charge, in order")
            for k, text in heads:
                if k != "late":
                    d = date.fromisoformat(k)
                    self.assertIn(f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}", text)
                    if k == AS_OF:
                        self.assertTrue(text.startswith("Today · "), text)
            per_day = page.evaluate("() => [...document.querySelectorAll('.agenda .ag-day')].map((h) => { let n = 0; for (let e = h.nextElementSibling; e && !e.classList.contains('ag-day'); e = e.nextElementSibling) n += e.classList.contains('rec-row'); return n; })")
            self.assertEqual(per_day, [sum(1 for u in soon if ("late" if u.get("late") else u["date"]) == h[0]) for h in heads], "each day lists its bills")
            running = [k for k in rec["keyed"] if k["kind"] == "subscription" and not k["ended"] and k["trial"] and k["trial"]["trial_ends_on"] > AS_OF]
            self.assertTrue(running, "the fixture has a running trial")
            ryr = sum(k["yearly_cents"] for k in running)
            subs_yr = sm["subs_yearly_cents"] - ryr
            self.assertEqual(cents(sm["bills_monthly_cents"]), self.txt(page, "[data-k=bills-month] .stat-mo"))
            self.assertIn(f"{cents(sm['bills_yearly_cents'])} a year", self.txt(page, "[data-k=bills-month]"))
            self.assertIn(f"Subscriptions · {sm['subs_count'] - len(running)}", self.txt(page, "[data-k=subs]"))
            self.assertEqual(cents(subs_yr // 12), self.txt(page, "[data-k=subs] .stat-mo"))
            self.assertEqual(self.txt(page, "[data-k=trial-plus]"), f"+{cents(round(ryr / 12))} a month if {len(running)} trial{'s convert' if len(running) > 1 else ' converts'}")
            self.assertEqual(self.txt(page, "[data-k=each-month]"), f"{cents(sm['bills_monthly_cents'] + subs_yr // 12)} a month")
            self.assertEqual(self.txt(page, "[data-k=each-year]"), f"{cents(sm['bills_yearly_cents'] + subs_yr)} a year")
            self.assertEqual(page.locator("[data-k=soon] .rec-row").count(), len([u for u in ups if u.get("late") or days(u["date"]) <= 7]))
            self.assertIn("Free trial ends", self.txt(page, "[data-k=soon] .rec-row:has-text('Streamly+')"))
            later = [u for u in ups if not u.get("late") and days(u["date"]) > 7]
            self.assertEqual(page.locator("[data-k=later] .rec-row").count(), min(6, len(later)))
            first = date.fromisoformat(later[0]["date"])
            end = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            tot = sum(u["amount_cents"] for u in later if u["date"] <= end.isoformat())
            self.assertEqual(self.txt(page, "[data-k=later-total]"), f"{cents(tot)} more by {end.strftime('%b')} {end.day}")
            if len(later) > 6:
                page.click(".see-more"); page.wait_for_timeout(800); page.wait_for_function(f"document.querySelectorAll('[data-k=later] .rec-row').length === {len(later)}")
                self.assertEqual(page.locator(".see-more").count(), 0)
                self.go(page)
            rc = rec["recent_charges"]
            self.assertTrue(rc)
            self.assertEqual(page.eval_on_selector_all("[data-k=recent] .rec-row", "els => els.map((e) => e.dataset.id)"), [x["txn_id"] for x in rc])
            self.assertEqual(self.txt(page, "[data-k=recent-total]"), f"{money0(sum(x['amount_cents'] for x in rc))} last 7 days")
            self.go(page, "#/dashboard", ".db-carousel")
            self.assertIn(f"{cents(sum(u['amount_cents'] for u in wk))} next 7 days", self.txt(page, ".eyebrow-row:has(+ .db-tiles)"))
            self.go(page)
            page.click("[data-k=soon] .rec-row[data-href] .kebab"); page.wait_for_selector("#sheet-root .sheet", timeout=3000)
            self.assertTrue(page.url.endswith("#/recurring"), page.url)
            self.go(page)
            href = page.get_attribute("[data-k=soon] .rec-row[data-href]", "data-href")
            page.click("[data-k=soon] .rec-row[data-href] .main"); page.wait_for_function(f"location.hash === {href!r}")
            self.go(page)
            page.click("[data-k=payday]"); page.wait_for_selector("#sheet-root .sheet", timeout=3000)
            self.assertTrue(page.locator(".sheet").count() > 0)
            self.assertEqual(errors, [])
            ctx.close(); b.close()

    def test_all_view(self):
        rec = self.api("GET", "/api/recurring")
        sm = rec["summary"]
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine)
            for h in ("#/recurring?view=all", "#/recurring?view=subs"):
                self.go(page, h, "[data-k=subscriptions]")
                self.assertEqual(page.eval_on_selector_all(".band-tabs [role=tab]", "els => els.map((e) => e.getAttribute('aria-selected'))"), ["false", "false", "false", "true"])
                self.assertEqual(page.locator(".band .trial").count(), 0, "the banner sits on Upcoming only")
                self.assertEqual(page.locator("[data-confirm-subs]").count(), 1 if rec["suggested"] else 0)
            for k in rec["keyed"]:
                if k["kind"] == "subscription" and not k["ended"]:
                    self.assertEqual(page.locator(f"[data-k=subscriptions] .row[data-id='{k['bill_id']}']").count(), 1, k["merchant"])
            running = [k for k in rec["keyed"] if k["kind"] == "subscription" and not k["ended"] and k["trial"] and k["trial"]["trial_ends_on"] > AS_OF]
            self.assertEqual(self.txt(page, "[data-k=subs-month]"), f"{cents((sm['subs_yearly_cents'] - sum(k['yearly_cents'] for k in running)) // 12)} a month")
            self.assertEqual(self.txt(page, "[data-k=subs-count]"), f"{sm['subs_count'] - len(running)} + {len(running)} trial{'s' if len(running) > 1 else ''}")
            live = lambda r: r["active"] and r.get("status") not in ("cancelled", "notbill") and not r.get("ended")
            for kind in ("bill", "debt_payment"):
                items = [r for r in rec["series"] if r["kind"] == kind and live(r)]
                if items:
                    self.assertEqual(page.locator(f"[data-k={kind}] .row").count(), len(items))
                    self.assertEqual(self.txt(page, f"[data-k={kind}-month]"), f"{money0(sum(r['yearly_cents'] for r in items) // 12)} a month")
            self.assertIn(f"{sm['matched']} of {sm['listed']} found in the bank", self.txt(page, "[data-k=your-list]"))
            page.click("[data-k=your-list]"); page.wait_for_function("location.hash === '#/recurring?view=list'")
            page.wait_for_selector(".billlist")
            self.assertEqual(errors, [])
            ctx.close(); b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class RecurringChromium(_Upcoming, _TrialServer):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class RecurringWebKit(_Upcoming, _TrialServer):
    engine = "webkit"


class _OneTrial(_Server):
    ENDS = 5

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        st, out = cls.hub.handle("POST", "/api/bills", {}, {"label": "Streamly+", "amount_cents": 1499, "kind": "subscription", "cadence": "monthly",
                                                            "trial": True, "trial_ends_on": iso(cls.ENDS)})
        assert st < 400, out
        cls.hub._bump()


class _Converted(_OneTrial):
    ENDS = -3


class _BannerStates(_Helpers):
    WANT = None

    def test_banner_in_both_themes(self):
        with sync_playwright() as p:
            for scheme in ("light", "dark"):
                b, ctx, page, errors = self.page(p, self.engine, scheme)
                self.go(page)
                n = page.locator(".band .trial").count()
                if self.WANT is None:
                    self.assertEqual(n, 0, scheme)
                    self.assertEqual(page.locator(".band-tabs + .coming, .band-tabs").count(), 1)
                else:
                    self.assertEqual(n, 1, scheme)
                    self.assertTrue(self.txt(page, ".trial .eyebrow").startswith(self.WANT), self.txt(page, ".trial .eyebrow"))
                    bg, alert = page.evaluate("""() => [getComputedStyle(document.querySelector('.trial')).backgroundColor,
                      (() => { const s = document.createElement('i'); s.style.color = 'var(--alert)'; document.body.append(s); const c = getComputedStyle(s).color; s.remove(); return c; })()]""")
                    self.assertEqual(bg, alert, scheme)
                    hs = page.eval_on_selector_all(".trial .acts button", "els => els.map((e) => e.getBoundingClientRect().height)")
                    self.assertEqual(len(hs), 2); self.assertTrue(all(h >= 44 for h in hs), hs)
                    order = page.evaluate("""() => { const t = document.querySelector('.band-tabs').getBoundingClientRect().bottom, tr = document.querySelector('.trial').getBoundingClientRect(),
                      c = document.querySelector('.coming').getBoundingClientRect().top; return [t <= tr.top, tr.bottom <= c]; }""")
                    self.assertEqual(order, [True, True], scheme)
                self.assertFalse(page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"))
                self.assertEqual(errors, [])
                ctx.close(); b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BannerNoneChromium(_BannerStates, _Server):
    pass


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BannerUpcomingChromium(_BannerStates, _OneTrial):
    WANT = "FREE TRIAL ENDS"


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class BannerConvertedChromium(_BannerStates, _Converted):
    WANT = "FREE TRIAL ENDED"


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class BannerUpcomingWebKit(_BannerStates, _OneTrial):
    engine = "webkit"
    WANT = "FREE TRIAL ENDS"


if __name__ == "__main__":
    unittest.main()
