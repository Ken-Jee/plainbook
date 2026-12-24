from __future__ import annotations

import unittest

from tests.test_browser_ux import NOTICE, _Server, _available, _launch, money0
from tests.test_subs_ui import _SubsServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

PLAN = "#/recurring?view=paychecks"


def rounded_money(cents):
    return ("≈" if cents % 100 else "") + money0(cents)


class _Planner:
    engine = "chromium"

    def tearDown(self):
        self.api("POST", "/api/planner/carry", {"on": True})
        for r in self.api("GET", "/api/planner")["rules"]:
            if not r["undone_at"]:
                self.api("POST", f"/api/series-rules/{r['id']}/undo", {})

    def open(self, p, route=PLAN, scheme="light", motion="no-preference"):
        b = _launch(p, self.engine)
        ctx = b.new_context(viewport={"width": 440, "height": 956}, device_scale_factor=1, color_scheme=scheme, reduced_motion=motion)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(self.base + "/" + route)
        page.wait_for_selector(".card")
        page.wait_for_timeout(300)
        return b, page, errors

    def plan(self):
        return self.api("GET", "/api/planner")

    def until(self, page, ok, ms=5000):
        for _ in range(ms // 100):
            if ok():
                return
            page.wait_for_timeout(100)
        self.assertTrue(ok())

    def active_rules(self):
        return [r for r in self.plan()["rules"] if not r["undone_at"]]

    def test_paychecks_segment_matches_the_planner_in_both_themes(self):
        self.api("POST", "/api/planner/carry", {"on": False})
        p = self.plan()
        self.assertFalse(p["carry"])
        self.assertTrue(any(c["state"] == "short" for c in p["columns"]), [c["state"] for c in p["columns"]])
        with sync_playwright() as pw:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(pw, scheme=scheme)
                self.assertEqual(page.locator(".band-tabs [role=tab]").all_inner_texts(), ["Upcoming", "Calendar", "Paychecks", "All"])
                self.assertEqual(page.get_attribute(".band-tabs [aria-selected=true]", "data-q-view"), "paychecks")
                cur = p["current"]
                self.assertEqual(page.inner_text(".pnow [data-k=safe] b"), rounded_money(cur["safe_cents"]))
                self.assertEqual(page.locator(".pnow .prow").count(), len(cur["bills"]))
                cols = page.locator(".pcol")
                self.assertEqual(cols.count(), len(p["columns"]))
                self.assertTrue(4 <= cols.count() <= 6)
                for i, c in enumerate(p["columns"]):
                    col = cols.nth(i)
                    want = f"Short {rounded_money(c['short_cents'])}" if c["state"] == "short" else c["state"].title()
                    self.assertEqual(col.locator("[data-k=state]").inner_text(), want)
                    self.assertEqual(col.locator("[data-k=left]").inner_text(), rounded_money(c["left_cents"]))
                    self.assertEqual(col.locator(".prow").count(), len(c["bills"]))
                rose = page.evaluate("""() => { const v = getComputedStyle(document.querySelector('.pstate.short') || document.body).color;
                  return [...document.querySelectorAll('.pcols *')].filter((e) => getComputedStyle(e).color === v && e.children.length === 0 && e.textContent.trim()).map((e) => e.className); }""")
                self.assertEqual(set(rose), {"pstate short"})
                self.assertEqual(page.locator(".pcol.short").count(), sum(c["state"] == "short" for c in p["columns"]))
                self.assertTrue(page.evaluate("[...document.querySelectorAll('.prow .t')].every((t) => getComputedStyle(t).whiteSpace === 'nowrap')"))
                self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('.pcols')).overflowX"), "auto")
                self.assertEqual(errors, [])
                b.close()

    def test_dashboard_card_is_this_paycheck_with_the_short_chip(self):
        self.api("POST", "/api/planner/carry", {"on": False})
        p = self.plan()
        self.assertIsNotNone(p["short"])
        with sync_playwright() as pw:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(pw, "#/dashboard", scheme=scheme)
                self.assertIn("This paycheck", page.inner_text("[data-card=safe] .db-label"))
                chip = page.inner_text("[data-k=short-chip]")
                self.assertTrue(chip.endswith(rounded_money(p["short"]["short_cents"])), chip)
                self.assertIn("short", chip)
                self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('[data-k=short-chip]')).color"),
                                 page.evaluate("(() => { const e = document.createElement('i'); e.style.color = 'var(--rose)'; document.body.append(e); const c = getComputedStyle(e).color; e.remove(); return c; })()"))
                page.click("[data-k=short-chip]")
                page.wait_for_selector(".pcols")
                self.assertIn("view=paychecks", page.url)
                self.assertGreaterEqual(page.locator(".pcol.short").count(), 1)
                self.assertEqual(errors, [])
                b.close()

    def test_carry_on_shows_no_false_short(self):
        p = self.plan()
        self.assertTrue(p["carry"])
        self.assertIsNone(p["short"])
        self.assertEqual([c for c in p["columns"] if c["state"] == "short"], [])
        with sync_playwright() as pw:
            b, page, errors = self.open(pw, "#/dashboard")
            self.assertEqual(page.locator("[data-k=short-chip]").count(), 0)
            page.click("[data-card=safe] .db-top .hero")
            page.wait_for_selector(".pcols")
            self.assertEqual(page.locator(".pstate.short, .pcol.short").count(), 0)
            self.assertEqual(page.locator(".pcol [data-k=state]").all_inner_texts(), [c["state"].title() for c in p["columns"]])
            self.assertEqual(errors, [])
            b.close()

    def test_edit_sheet_this_one_from_now_on_undo_and_focus_trap(self):
        with sync_playwright() as pw:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(pw, scheme=scheme)
                btn = page.locator(".pcol .prow .amt-edit").first
                key, orig, amt = btn.get_attribute("data-key"), btn.get_attribute("data-orig"), int(btn.get_attribute("data-amt"))
                btn.click()
                page.wait_for_selector(".sheet [data-edit-form]")
                self.assertEqual(page.get_attribute(".sheet", "aria-modal"), "true")
                for k in ["Tab"] * 25 + ["Shift+Tab"] * 25:
                    page.keyboard.press(k)
                    self.assertTrue(page.evaluate("!!document.activeElement.closest('.sheet')"), k)
                page.fill(".sheet input[name=amt]", f"{(amt + 1234) / 100:.2f}")
                page.click(".sheet [data-k=save]")
                page.wait_for_selector(".sheet [data-k=undo]")
                page.wait_for_selector(f".prow[data-key='{key}'][data-orig='{orig}'] .amt-edit[data-amt='{amt + 1234}']")
                rules = self.active_rules()
                self.assertEqual([(r["series_key"], r["field"], r["scope"], r["from_date"], r["value"]) for r in rules],
                                 [(key, "amount", "one", orig, str(amt + 1234))])
                row = page.locator(f".prow[data-key='{key}'][data-orig='{orig}'] .amt-edit")
                self.assertEqual(int(row.get_attribute("data-amt")), amt + 1234)
                page.click(".sheet [data-k=undo]")
                page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(self.active_rules(), [])
                page.locator(f".prow[data-key='{key}'][data-orig='{orig}'] .amt-edit").click()
                page.wait_for_selector(".sheet [data-edit-form]")
                self.assertTrue(page.is_hidden(".sheet [data-from]"))
                page.click(".sheet [data-scope=forward]")
                self.assertTrue(page.is_visible(".sheet [data-from]"))
                later = page.evaluate(f"(() => {{ const d = new Date('{orig}T12:00:00'); d.setDate(d.getDate() + 9); return d.toISOString().slice(0, 10); }})()")
                page.fill(".sheet input[name=from]", later)
                page.fill(".sheet input[name=amt]", "20.00")
                page.click(".sheet [data-k=save]")
                page.wait_for_selector(".sheet [data-k=undo]")
                self.assertEqual([(r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules()], [("amount", "forward", later, "2000")])
                page.keyboard.press("Escape")
                page.wait_for_selector(".sheet", state="detached")
                self.tearDown()
                self.assertEqual(errors, [])
                b.close()

    def test_dashboard_upcoming_tiles_open_the_edit_sheet_with_the_dotted_cue(self):
        rec = self.api("GET", "/api/recurring")
        tiles0 = [u for u in self.api("GET", "/api/recurring")["upcoming"] if u.get("key")]
        series = {r["series_key"]: r for r in rec["series"]}
        target = next(u for u in sorted(tiles0, key=lambda u: u["date"])[:6] if u["series_key"] in series and series[u["series_key"]]["typical_cents"] >= 1000)
        with sync_playwright() as pw:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(pw, "#/dashboard", scheme=scheme)
                page.wait_for_selector(".db-tile")
                tiles = page.evaluate("""[...document.querySelectorAll('.db-tile')].map((t) => ({ tag: t.tagName, sheet: t.dataset.sheet, key: t.dataset.key,
                  unsure: t.dataset.unsure, cue: !!t.querySelector('.unsure'), h: t.getBoundingClientRect().height, w: t.getBoundingClientRect().width }))""")
                self.assertTrue(tiles)
                self.assertTrue(all(t["tag"] == "BUTTON" and t["sheet"] == "edit" and t["key"] for t in tiles), tiles)
                self.assertTrue(all(t["h"] >= 44 and t["w"] >= 44 for t in tiles), tiles)
                self.assertTrue(all(bool(t["unsure"]) == t["cue"] for t in tiles), tiles)
                self.assertEqual(page.get_attribute(".db-sum a", "href"), "#/recurring")
                tile = page.locator(f".db-tile[data-key='{target['key']}']")
                orig, amt = tile.get_attribute("data-orig"), int(tile.get_attribute("data-amt"))
                tile.click()
                page.wait_for_selector(".sheet [data-edit-form]")
                self.assertIn("#/dashboard", page.url)
                self.assertEqual(page.input_value(".sheet input[name=amt]"), f"{amt / 100:.2f}")
                page.fill(".sheet input[name=amt]", f"{(amt + 500) / 100:.2f}")
                page.click(".sheet [data-k=save]")
                page.wait_for_selector(".sheet [data-k=undo]")
                self.assertEqual([(r["series_key"], r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules()],
                                 [(target["key"], "amount", "one", orig, str(amt + 500))])
                page.wait_for_selector(f".db-tile[data-key='{target['key']}'][data-amt='{amt + 500}']")
                page.click(".sheet [data-k=undo]")
                page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(self.active_rules(), [])
                page.wait_for_selector(f".db-tile[data-key='{target['key']}'][data-amt='{amt}']")
                self.assertEqual(errors, [])
                b.close()
            st, out = self.hub.handle("POST", "/api/series-rules", {}, {"series_key": target["key"], "field": "amount", "scope": "forward",
                                                                         "from_date": target["orig_date"], "value": series[target["key"]]["typical_cents"] // 2})
            self.assertEqual(st, 201, out)
            self.hub._bump()
            b, page, errors = self.open(pw, "#/dashboard")
            page.wait_for_selector(".db-tile")
            t = page.locator(f".db-tile[data-key='{target['key']}']")
            self.assertIn("drifted", t.get_attribute("data-unsure"))
            self.assertEqual(t.locator(".unsure").count(), 1)
            self.assertIn("dotted", page.evaluate(f"getComputedStyle(document.querySelector(\".db-tile[data-key='{target['key']}'] .unsure\")).textDecorationStyle"))
            self.assertTrue(page.evaluate("[...document.querySelectorAll('.db-tile')].every((t) => !!t.dataset.unsure === !!t.querySelector('.unsure'))"))
            self.assertEqual(errors, [])
            b.close()

    def test_sheet_repeats_and_skip_this_one_save_and_undo(self):
        p = self.plan()
        b0 = next(r for r in p["columns"][1]["bills"] if r["cadence"] == "monthly" and r["source"] == "detected")
        n_rows = lambda pl, k: sum(r["key"] == k for c in [pl["current"]] + pl["columns"] for r in c["bills"])
        with sync_playwright() as pw:
            for scheme in ("light", "dark"):
                b, page, errors = self.open(pw, scheme=scheme)
                sel = f".prow[data-key='{b0['key']}'][data-orig='{b0['orig_date']}'] .amt-edit"
                page.click(sel)
                page.wait_for_selector(".sheet [data-edit-form]")
                opts = page.evaluate("[...document.querySelectorAll('.sheet [data-k=repeats] option')].map((o) => [o.value, o.textContent])")
                self.assertEqual(opts[0], ["", "Monthly (as now)"])
                self.assertEqual([v for v, _ in opts[1:]], ["weekly", "biweekly", "quarterly", "yearly"])
                self.assertEqual(page.get_attribute(".sheet input[name=date]", "max"), p["horizon"])
                self.assertLessEqual(page.get_attribute(".sheet input[name=date]", "min"), b0["date"])
                page.select_option(".sheet [data-k=repeats]", "weekly")
                page.click(".sheet [data-k=save]")
                page.wait_for_selector(".sheet [data-k=undo]")
                self.assertEqual([(r["series_key"], r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules()],
                                 [(b0["key"], "cadence", "forward", b0["orig_date"], "weekly")])
                after = self.plan()
                self.assertGreater(n_rows(after, b0["key"]), n_rows(p, b0["key"]))
                self.until(page, lambda: page.locator(f".prow[data-key='{b0['key']}']").count() == n_rows(after, b0["key"]))
                page.click(".sheet [data-k=undo]")
                page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(self.active_rules(), [])
                self.until(page, lambda: page.locator(f".prow[data-key='{b0['key']}']").count() == n_rows(p, b0["key"]))
                page.click(sel)
                page.wait_for_selector(".sheet [data-k=skip]")
                page.click(".sheet [data-k=skip]")
                page.wait_for_selector(".sheet [data-k=undo]")
                self.assertEqual([(r["series_key"], r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules()],
                                 [(b0["key"], "skip", "one", b0["orig_date"], "1")])
                page.wait_for_selector(f".prow[data-key='{b0['key']}'][data-orig='{b0['orig_date']}']", state="detached")
                self.assertTrue(page.is_hidden(".sheet [data-k=skip]"))
                page.click(".sheet [data-k=undo]")
                page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(self.active_rules(), [])
                page.wait_for_selector(sel)
                pay = page.locator(".pcol[data-col='0'] .pcol-pay .amt-edit")
                pkey = pay.get_attribute("data-key")
                self.assertEqual(pkey, p["pay"][0]["key"])
                pay.click()
                page.wait_for_selector(".sheet [data-edit-form]")
                self.assertEqual(page.locator(".sheet [data-act=e-move]").count(), 0)
                vals = page.evaluate("[...document.querySelectorAll('.sheet [data-k=repeats] option')].map((o) => o.value)")
                self.assertEqual(vals, ["", "weekly", "semimonthly:15,31", "monthly"])
                page.select_option(".sheet [data-k=repeats]", "weekly")
                page.click(".sheet [data-k=save]")
                page.wait_for_selector(".sheet [data-k=undo]")
                self.assertEqual([(r["series_key"], r["field"], r["scope"], r["value"]) for r in self.active_rules()], [(pkey, "cadence", "forward", "weekly")])
                weekly = [c["payday"] for c in self.plan()["columns"]]
                self.until(page, lambda: page.evaluate("[...document.querySelectorAll('.pcol')].map((c) => c.dataset.payday)") == weekly)
                page.click(".sheet [data-k=undo]")
                page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(self.active_rules(), [])
                self.assertEqual([c["payday"] for c in self.plan()["columns"]], [c["payday"] for c in p["columns"]])
                self.assertEqual(errors, [])
                b.close()

    def test_pay_repeats_shows_the_cadence_in_force_and_reverts_after_done(self):
        p = self.plan()
        biweekly = [c["payday"] for c in p["columns"]]
        paydays = lambda page: page.evaluate("[...document.querySelectorAll('.pcol')].map((c) => c.dataset.payday)")
        opts = lambda page: page.evaluate("[...document.querySelectorAll('.sheet [data-k=repeats] option')].map((o) => [o.value, o.textContent])")
        fig = ".pcol[data-col='0'] .pcol-pay .amt-edit"
        with sync_playwright() as pw:
            b, page, errors = self.open(pw)
            pkey = page.get_attribute(fig, "data-key")
            page.click(fig)
            page.wait_for_selector(".sheet [data-edit-form]")
            self.assertEqual(opts(page)[0], ["", "Every 2 weeks (as now)"])
            page.select_option(".sheet [data-k=repeats]", "weekly")
            page.click(".sheet [data-k=save]")
            page.wait_for_selector(".sheet [data-k=undo]")
            weekly = [c["payday"] for c in self.plan()["columns"]]
            self.assertNotEqual(weekly, biweekly)
            self.until(page, lambda: paydays(page) == weekly)
            page.click(".sheet [data-act=close]")
            page.wait_for_selector(".sheet", state="detached")
            page.click(fig)
            page.wait_for_selector(".sheet [data-edit-form]")
            self.assertEqual(page.get_attribute(fig, "data-cad"), "weekly")
            o = opts(page)
            self.assertEqual(o[0], ["", "Weekly (as now)"])
            self.assertIn(["biweekly", "Every 2 weeks, from this one on"], o)
            self.assertNotIn("weekly", [v for v, _ in o])
            page.select_option(".sheet [data-k=repeats]", "biweekly")
            page.click(".sheet [data-k=save]")
            page.wait_for_selector(".sheet [data-k=undo]")
            self.assertEqual([(r["series_key"], r["field"], r["scope"], r["value"]) for r in self.active_rules()],
                             [(pkey, "cadence", "forward", "biweekly"), (pkey, "cadence", "forward", "weekly")])
            self.assertEqual([c["payday"] for c in self.plan()["columns"]], biweekly)
            self.until(page, lambda: paydays(page) == biweekly)
            self.assertEqual(next(x for x in self.plan()["pay"] if x["key"] == pkey)["cadence_in_force"], "biweekly")
            self.assertEqual(errors, [])
            b.close()

    def test_pay_figure_on_a_weekend_rolled_payday_edits_the_nominal_one(self):
        p = self.plan()
        pkey = p["pay"][0]["key"]
        semi = self.api("POST", "/api/series-rules", {"series_key": pkey, "field": "cadence", "scope": "forward",
                                                      "from_date": p["columns"][0]["payday"], "value": "semimonthly:15,31"})["rule"]["id"]
        mine = lambda: [(r["series_key"], r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules() if r["id"] != semi]
        fig = ".pcol[data-payday='2030-09-13'] .pcol-pay .amt-edit"
        with sync_playwright() as pw:
            b, page, errors = self.open(pw)
            self.assertEqual((page.get_attribute(fig, "data-date"), page.get_attribute(fig, "data-orig")), ("2030-09-13", "2030-09-15"))
            amt = int(page.get_attribute(fig, "data-amt"))

            def save(fill):
                page.click(fig)
                page.wait_for_selector(".sheet [data-edit-form]")
                fill()
                page.click(".sheet [data-k=save]")
                page.wait_for_selector(".sheet [data-k=undo]")

            def undo():
                page.click(".sheet [data-k=undo]")
                page.wait_for_selector(".sheet", state="detached")
                self.assertEqual(mine(), [])
                page.wait_for_selector(fig)

            save(lambda: page.fill(".sheet input[name=amt]", f"{(amt + 1234) / 100:.2f}"))
            self.assertEqual(mine(), [(pkey, "amount", "one", "2030-09-15", str(amt + 1234))])
            page.wait_for_selector(f"{fig}[data-amt='{amt + 1234}']")
            undo()
            save(lambda: page.fill(".sheet input[name=date]", "2030-09-12"))
            self.assertEqual(mine(), [(pkey, "day", "one", "2030-09-15", "2030-09-12")])
            page.wait_for_selector(".pcol[data-payday='2030-09-12']")
            undo()
            page.click(fig)
            page.wait_for_selector(".sheet [data-k=skip]")
            page.click(".sheet [data-k=skip]")
            page.wait_for_selector(".sheet [data-k=undo]")
            self.assertEqual(mine(), [(pkey, "skip", "one", "2030-09-15", "1")])
            page.wait_for_selector(".pcol[data-payday='2030-09-13']", state="detached")
            undo()
            save(lambda: page.select_option(".sheet [data-k=repeats]", "monthly"))
            self.assertEqual(mine(), [(pkey, "cadence", "forward", "2030-09-15", "monthly")])
            orig = next(x for x in self.plan()["pay"] if x["key"] == pkey)["orig_by_payday"]
            later = sorted((d, o) for d, o in orig.items() if o >= "2030-09-15")
            self.assertEqual(later[:4], [("2030-09-13", "2030-09-15"), ("2030-10-15", "2030-10-15"), ("2030-11-15", "2030-11-15"),
                                         ("2030-12-13", "2030-12-15")])
            self.assertTrue(all(o[8:] == "15" for _, o in later), later)
            undo()
            self.assertEqual(errors, [])
            b.close()

    def test_pay_cadence_from_offers_only_paydays_and_a_weekend_start_pays_once(self):
        p = self.plan()
        pkey, cents = p["pay"][0]["key"], p["columns"][0]["pay_cents"]
        self.assertEqual([c["payday"] for c in p["columns"][:2]], ["2030-06-28", "2030-07-12"])
        fig = ".pcol[data-col='0'] .pcol-pay .amt-edit"

        def one_each(page, plan):
            cols = plan["columns"]
            for k, c in enumerate(cols):
                self.assertEqual((c["pay_series"], c["pay_cents"]), ([pkey], cents), c["payday"])
                if k:
                    self.assertEqual(c["carry_in_cents"], cols[k - 1]["left_cents"], c["payday"])
            want = [(c["payday"], str(cents), rounded_money(c["left_cents"])) for c in cols]
            got = lambda: page.evaluate("""[...document.querySelectorAll('.pcol')].map((c) => {
                const f = c.querySelector('.pcol-pay .amt-edit');
                return [c.dataset.payday, f ? f.dataset.amt : null, c.querySelector('[data-k=left]').textContent]; })""")
            for _ in range(50):
                if [tuple(x) for x in got()] == want:
                    break
                page.wait_for_timeout(100)
            self.assertEqual([tuple(x) for x in got()], want)

        def stored(value, frm):
            with self.hub.lock:
                rid = self.hub.hub.execute("INSERT INTO series_rules(series_key, field, value, scope, from_date, created_at) VALUES(?,?,?,?,?,?)",
                                           (pkey, "cadence", value, "forward", frm, "2030-06-15T00:00:00")).lastrowid
                self.hub._bump()
            return rid

        with sync_playwright() as pw:
            b, page, errors = self.open(pw)
            page.click(fig)
            page.wait_for_selector(".sheet [data-edit-form]")
            page.click(".sheet [data-scope=forward]")
            self.assertTrue(page.is_visible(".sheet [data-from]"))
            self.assertEqual(page.evaluate("document.querySelector('.sheet [name=from]').tagName"), "SELECT")
            vals = page.evaluate("[...document.querySelectorAll('.sheet [name=from] option')].map((o) => o.value)")
            orig = sorted(v for v in next(x for x in p["pay"] if x["key"] == pkey)["orig_by_payday"].values() if v >= "2030-06-28")
            self.assertEqual(vals, orig)
            self.assertEqual(vals[:3], ["2030-06-28", "2030-07-12", "2030-07-26"])
            self.assertNotIn("2030-06-30", vals)
            self.assertNotIn("2030-07-13", vals)
            self.assertEqual(page.input_value(".sheet [name=from]"), "2030-06-28")
            page.select_option(".sheet [data-k=repeats]", "semimonthly:15,31")
            page.click(".sheet [data-k=save]")
            page.wait_for_selector(".sheet [data-k=undo]")
            self.assertEqual([(r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules()],
                             [("cadence", "forward", "2030-06-28", "semimonthly:15,31")])
            ref = self.plan()
            one_each(page, ref)
            page.click(".sheet [data-k=undo]")
            page.wait_for_selector(".sheet", state="detached")
            self.assertEqual(self.active_rules(), [])
            rid = stored("semimonthly:15,31", "2030-06-30")
            page.reload()
            page.wait_for_selector(".pcol")
            q = self.plan()
            self.assertEqual([(c["payday"], c["left_cents"]) for c in q["columns"]], [(c["payday"], c["left_cents"]) for c in ref["columns"]])
            one_each(page, q)
            self.api("POST", f"/api/series-rules/{rid}/undo", {})
            rid = stored("monthly", "2030-07-13")
            page.reload()
            page.wait_for_selector(".pcol[data-payday='2030-08-13']")
            m = self.plan()
            one_each(page, m)
            f12 = ".pcol[data-payday='2030-07-12'] .pcol-pay .amt-edit"
            self.assertEqual(page.get_attribute(f12, "data-orig"), "2030-07-13")
            page.click(f12)
            page.wait_for_selector(".sheet [data-edit-form]")
            page.fill(".sheet input[name=amt]", f"{(cents + 1234) / 100:.2f}")
            page.click(".sheet [data-k=save]")
            page.wait_for_selector(".sheet [data-k=undo]")
            self.assertEqual([(r["field"], r["scope"], r["from_date"]) for r in self.active_rules() if r["id"] != rid], [("amount", "one", "2030-07-13")])
            page.wait_for_selector(f"{f12}[data-amt='{cents + 1234}']")
            page.click(".sheet [data-k=undo]")
            page.wait_for_selector(".sheet", state="detached")
            self.api("POST", f"/api/series-rules/{rid}/undo", {})
            self.assertEqual(errors, [])
            b.close()

    def test_move_to_and_paid_early_from_the_sheet_and_the_same_sheet_on_other_screens(self):
        p = self.plan()
        with sync_playwright() as pw:
            b, page, errors = self.open(pw)
            r = p["columns"][1]["bills"][0]
            page.locator(f".prow[data-key='{r['key']}'][data-orig='{r['orig_date']}'] .amt-edit").click()
            page.click(".sheet [data-act=e-move]")
            page.click(f".sheet [data-act=e-move-to][data-v='{p['columns'][0]['payday']}']")
            page.wait_for_selector(f".pcol[data-col='0'] .prow[data-key='{r['key']}']")
            self.assertEqual([(x["field"], x["value"]) for x in self.active_rules()], [("paycheck", p["columns"][0]["payday"])])
            self.tearDown()
            page.goto("about:blank"); page.goto(self.base + "/" + PLAN); page.wait_for_selector(".pcols")
            page.locator(f".prow[data-key='{r['key']}'][data-orig='{r['orig_date']}'] .amt-edit").click()
            page.click(".sheet [data-act=e-paid]")
            page.wait_for_selector(f".pnow .prow[data-key='{r['key']}']")
            self.assertEqual([(x["field"], x["value"]) for x in self.active_rules()], [("paycheck", "paid")])
            self.tearDown()
            for route, sel in (("#/recurring", "[data-k=soon] .amt-edit"), ("#/recurring?view=all", "[data-k=subscriptions] .amt-edit"),
                               ("#/dashboard@how", ".sheet .kv .amt-edit")):
                page.goto("about:blank"); page.goto(self.base + "/" + route.split("@")[0]); page.wait_for_selector(".card")
                if route.endswith("@how"):
                    page.click("[data-card=safe] .info"); page.wait_for_selector(".sheet .kv")
                page.locator(sel).first.click()
                page.wait_for_selector(".sheet [data-edit-form] [data-scope=forward]")
                page.keyboard.press("Escape")
            self.assertEqual(errors, [])
            b.close()

    def test_drift_chip_and_the_dotted_cue_only_on_uncertain_values(self):
        p = self.plan()
        sure = [x for c in [p["current"]] + p["columns"] for x in c["bills"] if x["source"] == "detected" and not x["uncertain"]]
        s = self.api("GET", "/api/recurring")["series"]
        target = next(r for r in s if r["series_key"] in {x["key"] for x in sure} and r["typical_cents"] >= 1000)
        st, out = self.hub.handle("POST", "/api/series-rules", {}, {"series_key": target["series_key"], "field": "amount", "scope": "forward",
                                                                     "from_date": target["next_orig_date"], "value": target["typical_cents"] // 2})
        self.assertEqual(st, 201, out)
        self.hub._bump()
        d = next(x for x in self.plan()["drift"] if x["key"] == target["series_key"])
        with sync_playwright() as pw:
            b, page, errors = self.open(pw)
            chip = page.locator(f".prow[data-key='{target['series_key']}'] .drift").first
            self.assertEqual(chip.inner_text(), f"Use ${d['charged_cents'] / 100:,.2f} from now on?")
            cues = page.evaluate("[...document.querySelectorAll('.amt-edit')].map((b) => [b.dataset.unsure, !!b.querySelector('.unsure')])")
            self.assertTrue(cues)
            self.assertTrue(all(bool(u) == has for u, has in cues), cues)
            self.assertTrue(any(has for _, has in cues))
            chip.click()
            page.wait_for_selector(f".prow[data-key='{target['series_key']}'] .drift", state="detached")
            self.assertFalse([x for x in self.plan()["drift"] if x["key"] == target["series_key"]])
            self.assertEqual(errors, [])
            b.close()

    def test_drag_with_the_pointer_the_keyboard_and_reduced_motion(self):
        p = self.plan()
        with sync_playwright() as pw:
            for motion in ("no-preference", "reduce"):
                b, page, errors = self.open(pw, motion=motion)
                r = p["columns"][0]["bills"][0]
                grip = page.locator(f".pcol[data-col='0'] .prow[data-key='{r['key']}'] .grip").first
                page.evaluate("window.scrollTo(0, document.querySelector('.pcols').getBoundingClientRect().top + scrollY - 480)")
                page.wait_for_timeout(200)
                g = grip.bounding_box()
                page.mouse.move(g["x"] + g["width"] / 2, g["y"] + g["height"] / 2)
                page.mouse.down()
                if motion == "reduce":
                    self.assertTrue(page.evaluate("document.getAnimations().every((a) => (a.effect.getComputedTiming().duration || 0) <= 0.01)"))
                tgt = page.locator(".pnow").bounding_box()
                page.mouse.move(tgt["x"] + 60, tgt["y"] + tgt["height"] - 40, steps=8)
                self.assertEqual(page.locator(".pnow.drop").count(), 1)
                page.mouse.up()
                page.wait_for_selector(f".pnow .prow[data-key='{r['key']}']")
                self.assertEqual([(x["field"], x["value"]) for x in self.active_rules()], [("paycheck", p["current"]["from"])])
                self.tearDown()
                page.goto("about:blank"); page.goto(self.base + "/" + PLAN); page.wait_for_selector(".pcols")
                grip = page.locator(f".pcol[data-col='0'] .prow[data-key='{r['key']}'] .grip").first
                grip.focus()
                page.keyboard.press("Space")
                self.assertEqual(grip.get_attribute("aria-pressed"), "true")
                page.keyboard.press("ArrowRight"); page.keyboard.press("ArrowRight"); page.keyboard.press("ArrowLeft")
                self.assertEqual(page.get_attribute(".drop", "data-col"), "1")
                page.keyboard.press("Space")
                page.wait_for_selector(f".pcol[data-col='1'] .prow[data-key='{r['key']}']")
                self.assertEqual([(x["field"], x["value"]) for x in self.active_rules()], [("paycheck", p["columns"][1]["payday"])])
                self.assertIn("moved", page.inner_text("#drag-live"))
                self.tearDown()
                self.assertEqual(errors, [])
                b.close()

    def test_from_now_on_date_earlier_keeps_the_paycheck_and_the_bill(self):
        p = self.plan()
        pkey, cents = p["pay"][0]["key"], p["columns"][0]["pay_cents"]
        self.assertEqual(p["columns"][0]["payday"], "2030-06-28")
        cols = lambda: [(c["payday"], c["pay_cents"]) for c in self.plan()["columns"]]
        before = cols()

        def sheet_date(page, fig, day):
            page.click(fig)
            page.wait_for_selector(".sheet [data-edit-form]")
            page.click(".sheet [data-scope=forward]")
            page.fill(".sheet [name=date]", day)
            page.click(".sheet [data-k=save]")

        with sync_playwright() as pw:
            b, page, errors = self.open(pw)
            sheet_date(page, ".pcol[data-col='0'] .pcol-pay .amt-edit", "2030-06-27")
            page.wait_for_selector(".sheet [data-k=undo]")
            self.assertEqual([(r["field"], r["scope"], r["from_date"], r["value"]) for r in self.active_rules()],
                             [("day", "forward", "2030-06-28", "2030-06-27")])
            q = self.plan()
            self.assertEqual((q["columns"][0]["payday"], q["columns"][0]["pay_cents"]), ("2030-06-27", cents))
            self.assertEqual(len(q["columns"]), len(p["columns"]))
            self.until(page, lambda: page.get_attribute(".pcol[data-col='0']", "data-payday") == "2030-06-27")
            page.click(".sheet [data-k=undo]")
            page.wait_for_selector(".sheet", state="detached")
            self.assertEqual(cols(), before)
            self.until(page, lambda: page.get_attribute(".pcol[data-col='0']", "data-payday") == "2030-06-28")
            sheet_date(page, ".pcol[data-col='0'] .pcol-pay .amt-edit", "2030-06-27")
            page.wait_for_selector(".sheet [data-k=undo]")
            home = self.api("GET", "/api/home")
            self.assertEqual(home["safe"]["until"], "2030-06-27")
            page.click(".sheet [data-act=close]")
            page.wait_for_selector(".sheet", state="detached")
            page.goto(self.base + "/#/dashboard")
            page.wait_for_selector("[data-card=safe] [data-k=safe] b")
            self.until(page, lambda: page.inner_text("[data-card=safe] [data-k=safe] b") == rounded_money(home["safe"]["safe_cents"]))
            for r in self.active_rules():
                self.api("POST", f"/api/series-rules/{r['id']}/undo", {})
            page.goto(self.base + "/" + PLAN)
            page.wait_for_selector(".pcol")
            rent = next(r for c in [self.plan()["current"]] + self.plan()["columns"] for r in c["bills"] if r["key"] == "riverbend apartments|out")
            self.assertEqual(rent["orig_date"], "2030-07-01")
            sheet_date(page, "[data-sheet=edit][data-key='riverbend apartments|out'][data-orig='2030-07-01']", "2030-06-29")
            page.wait_for_selector(".sheet [data-k=undo]")
            rows = [r["date"] for c in [self.plan()["current"]] + self.plan()["columns"] for r in c["bills"] if r["key"] == "riverbend apartments|out"]
            self.assertEqual(rows.count("2030-06-29"), 1)
            self.assertNotIn("2030-07-01", rows)
            page.click(".sheet [data-k=undo]")
            page.wait_for_selector(".sheet", state="detached")
            sheet_date(page, ".pcol[data-col='0'] .pcol-pay .amt-edit", "2030-07-13")
            page.wait_for_selector(".sheet-notice", state="visible")
            self.assertIn("before the next one", page.inner_text(".sheet-notice"))
            self.assertEqual(self.active_rules(), [])
            self.assertEqual(cols(), before)
            self.assertEqual(errors, [])
            b.close()

    def test_add_your_paycheck_by_ticking_the_deposits(self):
        pay = next(x for x in self.plan()["pay"] if x["active"])
        self.api("POST", "/api/pay-series", {"series_key": pay["key"], "active": False})
        self.hub._bump()
        try:
            self.assertTrue(self.plan()["needs_pay"])
            with sync_playwright() as pw:
                b, page, errors = self.open(pw)
                page.click("[data-k=add-pay] [data-sheet=pick-pay]")
                rows = page.locator(".pick-row", has_text=pay["label"])
                rows.first.wait_for()
                self.assertTrue(page.is_disabled("#pick-save"))
                for i in range(3):
                    rows.nth(i).click()
                page.wait_for_function("() => !document.querySelector('#pick-save').disabled")
                summary = page.inner_text("#pick-sum")
                for part in (pay["label"], "every 2 weeks", "about $", "next "):
                    self.assertIn(part, summary)
                page.click("#pick-save")
                page.wait_for_selector("[data-k=add-pay]", state="detached")
                page.wait_for_selector(".pcols")
                q = self.plan()
                self.assertFalse(q["needs_pay"])
                self.assertEqual(next(x for x in q["pay"] if x["active"])["key"], pay["key"], "the same payer, tracked from its deposits")
                self.assertEqual(errors, [])
                b.close()
        finally:
            for x in self.plan()["pay"]:
                if x["source"] == "hand" and x["active"]:
                    self.api("PATCH", f"/api/pay-series/{x['pay_id']}", {"active": False})
            self.api("POST", "/api/pay-series", {"series_key": pay["key"], "active": True})
            self.hub._bump()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class MoneyEntryChromium(_SubsServer):
    def check_amount(self, page, field, submit, endpoint):
        writes = []
        page.on("request", lambda r: writes.append(r.post_data_json) if r.url.endswith(endpoint) and r.method == "POST" else None)
        for raw in ("12,34", "123abc", "1.234,56", "1,2,345", "12.345", "1 23", "1e3", "90071992547409.92"):
            field.fill(raw)
            submit.click()
            self.assertIn("1,234.56", page.locator(NOTICE).first.inner_text(timeout=3000), raw)
            self.assertEqual(writes, [], raw)
        field.fill("1,234.56")
        with page.expect_response(lambda r: r.url.endswith(endpoint) and r.request.method == "POST") as sent:
            submit.click()
        self.assertTrue(sent.value.ok, sent.value.text())
        self.assertEqual(len(writes), 1)
        return writes[0]

    def test_add_pay_rejects_unclear_amounts_before_writing(self):
        with sync_playwright() as pw:
            browser, _, page, errors = self.page(pw)
            page.goto(self.base + "/" + PLAN)
            for action in ("adjust", "pick-pay", "add-pay"):
                page.click(f"[data-sheet={action}]")
            page.fill("#ap-date", "2030-06-26")
            body = self.check_amount(page, page.locator("#ap-amt"), page.locator("[data-addpay] button[type=submit]"), "/api/pay-series")
            self.assertEqual(body["amount_cents"], 123456)
            self.assertEqual(errors, [])
            browser.close()

    def test_edit_pay_rejects_unclear_amounts_before_writing(self):
        with sync_playwright() as pw:
            browser, _, page, errors = self.page(pw)
            page.goto(self.base + "/" + PLAN)
            page.locator(".pcol-pay .amt-edit:not([data-amt='123456'])").first.click(timeout=5000)
            form = page.locator("[data-edit-form]")
            body = self.check_amount(page, form.locator("[name=amt]"), form.locator("[data-k=save]"), "/api/series-rules")
            self.assertEqual((body["field"], body["value"]), ("amount", 123456))
            self.assertEqual(errors, [])
            browser.close()

    def test_subscription_rejects_unclear_amounts_before_writing(self):
        with sync_playwright() as pw:
            browser, _, page, errors = self.page(pw)
            page.goto(self.base + "/#/recurring?view=subs")
            row = page.locator("[data-csub]", has_text="Paperwing")
            row.locator("[data-yn='1']").click(timeout=5000)
            body = self.check_amount(page, row.locator("[data-amt]"), page.locator("[data-act=subs-save]"), "/api/subscriptions/confirm")
            self.assertEqual(body["items"][0]["amount_cents"], 123456)
            self.assertEqual(errors, [])
            browser.close()

    def test_one_digit_after_the_point_is_tenths_of_a_dollar(self):
        with sync_playwright() as pw:
            browser, _, page, _ = self.page(pw)
            page.goto(self.base + "/" + PLAN)
            for action in ("adjust", "pick-pay", "add-pay"):
                page.click(f"[data-sheet={action}]")
            page.fill("#ap-date", "2030-06-26")
            page.fill("#ap-amt", "12.5")
            with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/pay-series")) as sent:
                page.click("[data-addpay] button[type=submit]")
            self.assertEqual(sent.value.post_data_json["amount_cents"], 1250)
            browser.close()

    def test_a_refused_save_says_so_and_keeps_the_form(self):
        with sync_playwright() as pw:
            browser, _, page, _ = self.page(pw)
            page.goto(self.base + "/" + PLAN)
            for action in ("adjust", "pick-pay", "add-pay"):
                page.click(f"[data-sheet={action}]")
            page.fill("#ap-date", "2030-06-26")
            page.fill("#ap-amt", "1500")
            page.route("**/api/pay-series", lambda r: r.fulfill(status=400, content_type="application/json", body='{"error": "Synthetic refusal"}'))
            page.click("[data-addpay] button[type=submit]")
            self.assertIn("Synthetic refusal", page.locator(NOTICE).first.inner_text(timeout=3000))
            self.assertEqual(page.input_value("#ap-amt"), "1500")
            browser.close()

    def test_edit_rollover_preserves_cents_and_removal_uses_the_selected_month(self):
        with sync_playwright() as pw:
            browser, _, page, errors = self.page(pw)
            for month, amount in [("2030-03", 12345), ("2030-06", 12355)]:
                self.api("PUT", "/api/plan", {"month_from": month, "amount_cents": amount, "category": "dining", "rollover": True})
                page.goto(self.base + "/#/spending?view=plan&month=" + month)
                page.click(f".plan-row[data-cat=dining][data-month='{month}']", timeout=5000)
                page.uncheck("#roll")
                with page.expect_request(lambda r: r.method == "PUT" and r.url.endswith("/api/plan")) as sent:
                    page.click("#cat-form button[type=submit]")
                self.assertNotIn("amount_cents", sent.value.post_data_json, "only what the person changed is sent")
                self.assertFalse(sent.value.post_data_json["rollover"])
                page.wait_for_selector("#cat-form", state="detached")
                self.assertEqual(self.api("GET", "/api/plan", query={"month": month})["rows"][0]["planned_cents"], amount)
            self.api("PUT", "/api/plan", {"month_from": "2030-03", "amount_cents": 500, "category": "dining.coffee"})
            page.goto(self.base + "/#/spending?view=plan&month=2030-03")
            page.wait_for_selector("text=Overlapping budgets", timeout=5000)
            page.click(".plan-row[data-cat=dining][data-month='2030-03']")
            self.assertIn("later plans stay", page.inner_text("[data-act=del-budget]").lower())
            with page.expect_response(lambda r: r.request.method == "DELETE" and "/api/plan/" in r.url) as removed:
                page.click("[data-act=del-budget]")
            self.assertTrue(removed.value.url.endswith("/api/plan/dining?month=2030-03"))
            self.assertEqual([r["category"] for r in self.api("GET", "/api/plan", query={"month": "2030-03"})["rows"]], ["dining.coffee"])
            self.assertEqual(self.api("GET", "/api/plan", query={"month": "2030-06"})["rows"][0]["planned_cents"], 12355)
            self.assertEqual(errors, [])
            browser.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class PlannerChromium(_Planner, _Server):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available (set MONEYHUB_WEBKIT_EXEC)")
class PlannerWebKit(_Planner, _Server):
    engine = "webkit"


class _PayData:
    """The fixture's paycheck reported as a plain transfer in, so none is set and one is found in the deposits."""
    engine = "chromium"

    @classmethod
    def edit_bank(cls, path):
        from tests.test_paysuggest import transfer_labelled_pay
        transfer_labelled_pay(path)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.hub.hub.execute("DELETE FROM merchants WHERE source='model' AND category='other'")  # the fixture's stand-in model files unknowns as "other"
        cls.hub._bump()


class _PayFound(_PayData):
    def test_a_paycheck_found_in_the_deposits_takes_one_tap(self):
        found = self.api("GET", "/api/planner")["pay_suggestion"]
        with sync_playwright() as pw:
            b = _launch(pw, self.engine)
            page = b.new_context(viewport={"width": 390, "height": 844}).new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(self.base + "/" + PLAN)
            card = page.locator("[data-k=pay-found]")
            card.wait_for()
            self.assertEqual(page.locator("[data-k=add-pay]").count(), 0)
            text = card.inner_text()
            for part in ("Is this your paycheck?", "Northwind Staffing", "Every 2 weeks", "next Jun 28", money0(found["amount_cents"])):
                self.assertIn(part, text)
            page.click("[data-k=pay-found] [data-sheet=pick-pay]")
            page.wait_for_selector(".pick-row")
            ticked = page.locator(".pick-row:has(input:checked)")
            self.assertGreater(ticked.count(), 3)
            self.assertEqual(ticked.count(), page.locator(".pick-row", has_text="Northwind Staffing").count(), "that payer's deposits come ticked")
            page.wait_for_function("() => !document.querySelector('#pick-save').disabled")
            self.assertIn("Northwind Staffing · every 2 weeks", page.inner_text("#pick-sum"))
            page.click(".sheet [data-sheet=add-pay]")
            page.wait_for_selector(".sheet #ap-date")
            self.assertEqual(page.input_value(".sheet #ap-date"), "2030-06-28", "by hand starts from the picks")
            self.assertEqual(page.get_attribute(".sheet [data-cad][aria-checked=true]", "data-cad"), "biweekly")
            page.click(".sheet [data-act=close]")
            page.wait_for_selector(".sheet", state="detached")
            page.click("[data-act=pay-no]")
            page.locator("[data-k=pay-found]", has_text="Lumen Tutoring").wait_for()
            self.assertNotIn("Northwind", card.inner_text())
            page.click("[data-act=pay-yes]")
            page.wait_for_selector("[data-k=pay-found]", state="detached")
            self.assertEqual(page.locator("[data-k=pay-found]").count() + page.locator("[data-k=add-pay]").count(), 0)
            q = self.api("GET", "/api/planner")
            self.assertFalse(q["needs_pay"])
            self.assertEqual(q["columns"][0]["pay_cents"], 42000)
            self.assertIn(money0(42000), page.locator(".pcol").first.inner_text())
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class PayFoundChromium(_PayFound, _Server):
    pass


class _PayHome(_PayData):
    def test_home_asks_for_the_paycheck_first_and_the_rest_waits(self):
        self.assertTrue(self.api("GET", "/api/planner")["needs_pay"])  # also starts the native server when one is under test
        with sync_playwright() as pw:
            b = _launch(pw, self.engine)
            page = b.new_context(viewport={"width": 390, "height": 844}).new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(self.base + "/#/dashboard")
            card = page.locator("[data-k=pay-found]")
            card.wait_for()
            self.assertLess(card.bounding_box()["y"], page.locator("[data-k=balance]").bounding_box()["y"], "the question comes first on Home")
            text = card.inner_text()
            for part in ("Is this your paycheck?", "Northwind Staffing", "Every 2 weeks", "Yes, it's my pay", "No", "Pick them myself"):
                self.assertIn(part, text)
            self.assertNotIn("Deposit", text)
            waiting = page.locator(".card.action", has_text="to confirm")
            self.assertEqual(waiting.count(), 0, "one question at a time")
            self.assertIn("Check these", page.locator(".db-more").inner_text(), "what waits stays one tap away")

            page.click("[data-k=pay-found] [data-act=pay-no]")
            page.locator("[data-k=pay-found]", has_text="Lumen Tutoring").wait_for()
            page.click("[data-k=pay-found] [data-act=pay-no]")
            page.wait_for_selector("[data-k=pay-found]", state="detached")
            ask = page.locator("[data-k=add-pay-ask]")
            ask.wait_for()
            self.assertIn("Add your paycheck", ask.inner_text())
            self.assertLess(ask.bounding_box()["y"], page.locator("[data-k=balance]").bounding_box()["y"])
            self.assertEqual(waiting.count(), 0)

            ask.click()
            page.wait_for_selector(".pick-row")
            self.assertEqual(page.locator(".pick-row input:checked").count(), 0)
            dates = [d.split("\n")[-1] for d in page.locator(".pick-row .s").all_inner_texts()]
            self.assertEqual(dates[0], "Jun 14", "newest first")
            side = page.locator(".pick-row", has_text="Lumen Tutoring")
            side.first.click()
            page.wait_for_selector("#pick-cad:not([hidden])")
            self.assertIn("No clear rhythm", page.inner_text("#pick-sum"))
            self.assertTrue(page.is_disabled("#pick-save"))
            page.locator(".pick-row", has_text="Northwind Staffing").first.click()
            page.wait_for_function("() => /different payers/.test(document.querySelector('#pick-sum').textContent)")
            side.first.click()
            rows = page.locator(".pick-row", has_text="Northwind Staffing")
            for i in range(1, 4):
                rows.nth(i).click()
            page.wait_for_function("() => !document.querySelector('#pick-save').disabled")
            self.assertEqual(page.inner_text("#pick-sum").split(" · ")[:2], ["Northwind Staffing", "every 2 weeks"])
            self.assertTrue(page.locator("#pick-cad").is_hidden())
            page.click("#pick-save")
            page.wait_for_selector("[data-k=add-pay-ask]", state="detached")
            waiting.wait_for()
            self.assertEqual(page.locator("[data-k=pay-found]").count(), 0)
            self.assertFalse(self.api("GET", "/api/planner")["needs_pay"])
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class PayHomeChromium(_PayHome, _Server):
    pass


if __name__ == "__main__":
    unittest.main()
