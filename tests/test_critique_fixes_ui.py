"""What a user sees after the December critique fixes, on the synthetic fixture."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from tests.test_browser_ux import _Server, _available, sync_playwright
from tests.test_security import PW, SignedIn


def contrast(fg: str, bg: str) -> float:
    def lum(rgb: str) -> float:
        parts = [float(x) for x in rgb[rgb.index("(") + 1:rgb.index(")")].split(",")[:3]]
        c = [v / 255 for v in parts]
        c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    a, b = sorted((lum(fg), lum(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class CritiqueFixesChromium(_Server):
    def setUp(self):
        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)

    def open(self, scheme="dark"):
        b, ctx, page, errors = self.page(self.pw, "chromium", scheme)
        self.addCleanup(b.close)  # cleanups run last-in first-out, so before pw.stop
        return ctx, page, errors

    def test_agents_back_link_is_readable_and_follows_the_appearance_setting(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                _, page, _ = self.open(scheme)
                page.goto(self.base + "/agents")
                page.wait_for_selector("input[name=preset]")
                fg, bg = page.evaluate("""() => [getComputedStyle(document.querySelector('.band .back')).color,
                    getComputedStyle(document.querySelector('.top')).backgroundColor]""")
                self.assertGreater(contrast(fg, bg), 4.5, (scheme, fg, bg))
        _, page, _ = self.open("dark")
        page.goto(self.base + "/#/dashboard")
        page.evaluate("localStorage.setItem('mh-theme', JSON.stringify('light'))")
        page.goto(self.base + "/agents")
        page.wait_for_selector("input[name=preset]")
        self.assertEqual(page.evaluate("getComputedStyle(document.body).backgroundColor"), "rgb(247, 247, 247)")

    def test_a_checked_switch_shows_its_thumb_in_both_themes(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                _, page, _ = self.open(scheme)
                page.goto(self.base + "/#/dashboard")
                page.wait_for_selector(".hero")
                thumb, track = page.evaluate("""() => { const s = document.createElement('div'); s.className = 'sheet';
                    s.innerHTML = '<div class="toggle"><label for="t1">On</label><input id="t1" type="checkbox" role="switch" checked></div>';
                    document.body.append(s); const i = s.querySelector('input');
                    return [getComputedStyle(i, '::after').backgroundColor, getComputedStyle(i).backgroundColor]; }""")
                self.assertGreater(contrast(thumb, track), 3, (scheme, thumb, track))

    def test_a_calendar_day_with_pay_and_a_bill_shows_both(self):
        calendar = {"as_of": "2030-06-15", "history_from": "2030-01-01", "horizon": "2030-12-31",
                    "days": {"2030-06-18": {"count": 2, "charges_cents": 8500, "pay_cents": 183498},
                             "2030-06-19": {"count": 1, "charges_cents": 0, "pay_cents": 183498},
                             "2030-06-20": {"count": 1, "charges_cents": 8500, "pay_cents": 0}},
                    "occurrences": [{"date": "2030-06-18", "kind": "pay", "amount_cents": 183498},
                                    {"date": "2030-06-18", "kind": "bill", "amount_cents": 8500},
                                    {"date": "2030-06-19", "kind": "pay", "amount_cents": 183498},
                                    {"date": "2030-06-20", "kind": "bill", "amount_cents": 8500}]}
        _, page, _ = self.open("dark")
        # Swap in a fixed calendar; the rest of the reply (totals for the month summary) stays the server's.
        page.route("**/api/recurring", lambda route: route.fulfill(response=(r := route.fetch()), content_type="application/json",
                                                                     body=json.dumps({**r.json(), "calendar": calendar})))
        page.goto(self.base + "/#/recurring?view=calendar&month=2030-06")
        page.wait_for_selector(".cal-day[data-date='2030-06-18']")
        cell = lambda d: page.inner_text(f".cal-day[data-date='{d}']").split()
        self.assertEqual(cell("2030-06-18"), ["18", "+$1.8K", "$85"])
        self.assertEqual(cell("2030-06-19"), ["19", "+$1.8K"])
        self.assertEqual(cell("2030-06-20"), ["20", "$85"])

    def test_a_preset_key_shows_once_with_setup_filled_in_for_this_server(self):
        _, page, _ = self.open("light")
        page.goto(self.base + "/agents")
        page.wait_for_selector("input[name=preset]")
        self.assertIn("Assistants can't move money", page.inner_text("main"))
        self.assertTrue(page.is_checked("input[name=preset][value=read]"))
        self.assertFalse(page.is_visible("#custom"))
        page.check("input[name=preset][value=custom]")
        toggles = page.eval_on_selector_all("#custom input", "els => els.map(e => [e.id, e.labels[0].textContent])")
        self.assertEqual([t[0] for t in toggles], ["scope-accounts-read", "scope-balances-read", "scope-transactions-read",
                                                   "scope-transactions-write", "scope-bills-read", "scope-views-read", "scope-views-write"])
        self.assertTrue(all(t[1] and ":" not in t[1] for t in toggles))  # plain words, not data_type:mode
        page.check("input[name=preset][value=read]")
        page.click("#issue-form button[type=submit]")
        self.assertIn("name", page.inner_text("#issue-err"))
        page.fill("#label", "Synthetic reader")
        page.click("#issue-form button[type=submit]")
        page.wait_for_selector("#fresh:not([hidden])")
        made = next(t for t in self.api("GET", "/api/agents/tokens")["tokens"] if t["label"] == "Synthetic reader")
        self.assertEqual(sorted((s["data_type"], s["mode"]) for s in made["scopes"]),
                         [("accounts", "read"), ("balances", "read"), ("bills", "read"), ("transactions", "read")])
        raw = page.inner_text("#raw").strip()
        self.assertTrue(raw.startswith("mha_"))
        self.assertIn("won't see this key again", page.inner_text("#fresh"))
        mcp = json.loads(page.inner_text("#snip"))["mcpServers"]["plainbook"]
        self.assertEqual(mcp["url"], self.base + "/mcp")
        self.assertEqual(mcp["headers"]["Authorization"], "Bearer " + raw)
        page.click("#tab-local")
        local = json.loads(page.inner_text("#snip"))["mcpServers"]["plainbook"]
        self.assertEqual((local["command"], local["args"]), ("plainbook", ["mcp", "--stdio"]))
        self.assertNotIn(raw, page.inner_text("#snip"))  # the local app reads the key from a file
        page.click("#tab-curl")
        self.assertIn(self.base + "/api/agent/v1/tools", page.inner_text("#snip"))
        self.assertEqual(page.get_attribute("#tab-curl", "aria-selected"), "true")
        self.assertTrue(page.is_visible("#copy-snip"))
        self.assertTrue(page.is_visible("#copy"))
        tools = page.request.get(self.base + "/api/agent/v1/tools", headers={"Authorization": "Bearer " + raw}).json()
        self.assertIn("safe_to_spend", {t["name"] for t in tools["tools"]})  # Read only can answer "what can I spend"
        row = page.locator(".key-row", has_text="Synthetic reader")
        self.assertIn("Read only", row.inner_text())
        self.assertNotIn(str(made["id"]) + " ", row.locator(".t").inner_text())
        page.click("#done")
        self.assertTrue(page.is_hidden("#fresh"))
        self.assertEqual(page.inner_text("#raw"), "")

    def test_agent_activity_reads_plainly_with_undo_and_revoke_asks_first(self):
        made = self.api("POST", "/api/agents/tokens", {"label": "Synthetic helper", "ttl_days": 7, "scopes": [
            {"data_type": "transactions", "mode": "read"}, {"data_type": "transactions", "mode": "write"},
            {"data_type": "views", "mode": "write"}]})
        _, page, _ = self.open("light")
        page.goto(self.base + "/agents")
        page.wait_for_selector("input[name=preset]")
        auth = {"Authorization": "Bearer " + made["token"]}
        found = page.request.post(self.base + "/api/agent/v1/call/search_transactions", data={"limit": 1}, headers=auth).json()
        txn = found["result"]["items"][0]["id"]
        wrote = page.request.post(self.base + "/api/agent/v1/call/add_note", data={"transaction_id": txn, "note": "synthetic"}, headers=auth)
        self.assertEqual(wrote.status, 200, wrote.text())
        layout = {"version": 1, "pages": [{"id": "home", "title": "Synthetic", "cards": []}]}
        saved = page.request.post(self.base + "/api/agent/v1/call/set_view", data={"id": "synthetic-page", "layout": layout}, headers=auth)
        self.assertEqual(saved.status, 200, saved.text())
        page.reload()
        page.wait_for_selector(".log-row button")
        rows = page.locator(".log-row")
        self.assertIn("Saved a custom page", rows.nth(0).inner_text())
        self.assertEqual(rows.nth(0).locator("button").count(), 0)  # a view revision is not a feedback id
        note = rows.nth(1)
        self.assertIn("Added a note", note.inner_text())
        who, at = note.locator(".s").inner_text().split(" · ")[:2]
        self.assertEqual(who, "Synthetic helper")
        self.assertNotIn("T", at)  # local time, not an ISO stamp
        note.locator("button").click()
        page.wait_for_selector(".log-row button:has-text('Undone')")
        page.once("dialog", lambda d: d.dismiss())
        page.click(".key-row button:has-text('Revoke')")
        page.wait_for_timeout(300)
        self.assertEqual(page.locator(".key-row .tag").first.inner_text(), "on")
        page.once("dialog", lambda d: d.accept())
        page.click(".key-row button:has-text('Revoke')")
        page.wait_for_selector(".key-row .tag:has-text('revoked')")

    def test_every_bills_tab_counts_the_same_bills(self):
        rec = self.api("GET", "/api/recurring")
        added = [b for b in rec["bills"] if not b["matched"] and b.get("active") is not False and not b.get("ended")
                 and b.get("kind") != "subscription"]
        self.assertTrue(added, "the fixture has a bill on your list the bank doesn't show")
        total = rec["summary"]["bills_monthly_cents"] + sum(b.get("amount_cents") or 0 for b in added)
        self.assertEqual(rec["summary"]["bills_total"]["monthly_cents"], total)
        _, page, _ = self.open()
        page.goto(self.base + "/#/recurring")
        page.wait_for_selector("[data-k=bills-month]")
        self.assertTrue(page.locator("[data-k=bills-month] .t-caption").first.inner_text().startswith("Bills"))
        self.assertEqual(page.inner_text("[data-k=bills-month] .stat-mo").replace("≈", ""), f"${total / 100:,.2f}")
        page.goto(self.base + "/#/recurring?view=all")
        page.wait_for_selector("[data-k=bill-month]")
        self.assertEqual(page.inner_text("[data-k=bill-month]"), f"${total / 100:,.2f} a month", "All's one bills list has Upcoming's total")
        for b in added:
            self.assertEqual(page.locator(f"[data-k=bill] [data-id='{b['id']}']").count(), 1, b["label"])

    def test_net_income_is_income_minus_spend_as_shown(self):
        _, page, _ = self.open()
        page.goto(self.base + "/#/spending")
        page.wait_for_selector("[data-k=net] .amt")
        def dollars(sel):
            text = page.inner_text(sel)
            return int(re.sub(r"[^0-9]", "", text)) * (-1 if "−" in text else 1)
        self.assertEqual(dollars("[data-k=income] .amt") - dollars("[data-k=spend] .amt"), dollars("[data-k=net] .amt"))
        self.assertEqual(dollars("[data-k=bills] .amt") + dollars("[data-k=rest] .amt"), dollars("[data-k=spend] .amt"))

    def test_a_fixed_cost_paid_in_full_is_not_a_warning(self):
        self.api("POST", "/api/plan/suggest")
        month = self.api("GET", "/api/plan")["month"]
        row = next(r for r in self.api("GET", "/api/plan", query={"month": month})["rows"] if r["role"] == "fixed" and r["spent_cents"] > 0)
        self.api("PUT", "/api/plan", {"category": row["category"], "amount_cents": row["spent_cents"] - row["carried_cents"], "month_from": month})
        _, page, _ = self.open()
        page.goto(self.base + "/#/spending?view=plan")
        meter = page.locator(f".plan-row[data-cat='{row['category']}'] .meter")
        meter.wait_for()
        self.assertTrue(meter.get_attribute("aria-label").startswith(f"${row['spent_cents'] // 100:,}"), meter.get_attribute("aria-label"))
        self.assertNotIn("warn", meter.locator("i").get_attribute("class"))

    def test_long_account_and_category_lists_show_fifty_at_a_time(self):
        acct = max(self.api("GET", "/api/accounts")["accounts"], key=lambda a: a["txn_count"])
        self.assertGreater(acct["txn_count"], 100)
        _, page, _ = self.open()
        page.goto(self.base + "/#/account?id=" + acct["account_id"])
        page.wait_for_selector("[data-paged=account] .row")
        self.assertEqual(page.locator("[data-paged=account] .row").count(), 50)
        page.click("[data-act=page-more]")
        self.assertEqual(page.locator("[data-paged=account] .row").count(), 100)
        cat = self.api("GET", "/api/category/essentials")
        self.assertGreater(len(cat["transactions"]), 50)
        page.goto(self.base + "/#/category?id=essentials")
        page.wait_for_selector("[data-paged=cat] .row")
        self.assertEqual(page.locator("[data-paged=cat] .row").count(), 50)
        page.click("[data-act=page-more]")
        self.assertEqual(page.locator("[data-paged=cat] .row").count(), min(100, len(cat["transactions"])))

    def test_a_balance_chart_across_years_labels_months_with_years(self):
        acct = max(self.api("GET", "/api/accounts")["accounts"], key=lambda a: a["txn_count"])
        _, page, _ = self.open()
        page.goto(self.base + "/#/account?id=" + acct["account_id"])
        page.wait_for_selector(".hero-card .mhc-xlab")
        labels = page.eval_on_selector_all(".hero-card .mhc-xlab", "els => els.map((e) => e.textContent)")
        self.assertGreaterEqual(len(labels), 3, labels)
        for label in labels:
            self.assertRegex(label, r"^[A-Z][a-z]{2} ’\d\d$")
        xs = page.eval_on_selector_all(".hero-card .mhc-xlab", "els => els.map((e) => +e.getAttribute('x'))")
        gaps = [b - a for a, b in zip(xs, xs[1:])]
        self.assertLess(max(gaps) - min(gaps), 0.25 * max(gaps), f"labels spread evenly: {xs}")

    def test_quick_wins_exact_balances_plain_words_and_full_numbers(self):
        _, page, _ = self.open()
        page.goto(self.base + "/#/dashboard")
        page.wait_for_selector("[data-k=balance] [data-k=available] b")
        for k in ("available", "posted", "pending"):
            self.assertNotIn("≈", page.inner_text(f"[data-k=balance] [data-k={k}] b"), k)
        page.goto(self.base + "/#/spending")
        page.wait_for_selector("#view .band [role=tab]:has-text('Folders')")
        page.click("#view .band [role=tab]:has-text('Folders')")
        page.wait_for_selector("[data-k=folder]")
        self.assertIn("folders", page.inner_text(".eyebrow-row"))
        acct = max(self.api("GET", "/api/accounts")["accounts"], key=lambda a: a["txn_count"])
        self.assertGreater(acct["txn_count"], 999)
        page.goto(self.base + "/#/account?id=" + acct["account_id"])
        page.wait_for_selector("[data-k=count] .k-n")
        self.assertEqual(page.inner_text("[data-k=count] .k-n"), f"{acct['txn_count']:,}")
        page.goto(self.base + "/#/checks")
        page.wait_for_timeout(800)
        self.assertNotRegex(page.inner_text("#view"), r"\d%")

    def test_the_numbers_check_button_shows_only_when_something_needs_a_look(self):
        for ok, shown in ((True, False), (False, True)):
            ctx, page, _ = self.open()
            def meta(route, _request=None, ok=ok):
                r = route.fetch(); body = r.json()
                (body["meta"] if "/api/home" in route.request.url else body)["checks_ok"] = ok
                route.fulfill(response=r, json=body)
            ctx.route("**/api/meta*", meta); ctx.route("**/api/home*", meta)
            page.goto(self.base + "/#/dashboard")
            page.wait_for_function("() => document.querySelector('#checks-badge').className.includes(%s)" % json.dumps("ok" if ok else "bad"))
            self.assertEqual(page.is_visible("#checks-badge"), shown, ok)
            ctx.unroute_all(behavior="ignoreErrors")  # the page may still be asking when the browser closes

    def test_what_youve_taught_it_names_the_merchant(self):
        txn = self.api("GET", "/api/transactions", query={"limit": "1"})["items"][0]
        self.api("POST", "/api/feedback", {"target": "txn", "id": txn["id"], "action": "note", "note": "synthetic note"})
        self.assertEqual(self.api("GET", "/api/feedback")["items"][0]["label"], txn["merchant"])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class NoWorkerUploadChromium(_Server):
    def test_with_no_jobs_worker_an_uploaded_file_still_imports(self):
        with sync_playwright() as p:
            b, _, page, errors = self.page(p, "chromium", "dark")
            page.goto(self.base + "/#/connections")
            page.click(".card.add-file")
            page.set_input_files("#bf-file", str(Path(__file__).parent / "data" / "banks" / "ofx-qfx" / "statement.ofx"))
            page.click(".sheet button[type=submit]")
            page.wait_for_selector("[data-file-done]", timeout=30000)
            self.assertEqual(page.inner_text("[data-file-done]"), "39 transactions added · 0 updated · 0 already here · 1 account")
            self.assertEqual(errors, [])
            b.close()



@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class SignInPageChromium(SignedIn):
    def test_the_sign_in_page_asks_for_nothing_it_cannot_have(self):
        base = f"http://127.0.0.1:{self.port}"
        with sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page()
            refused = []
            page.on("response", lambda r: refused.append(r.url) if r.status == 401 else None)
            page.goto(base + "/")
            page.wait_for_selector("#login #pin")
            page.wait_for_timeout(500)
            self.assertEqual(refused, [])
            page.fill("#pin", PW)
            page.click("#login [type=submit]")
            page.wait_for_selector("#tabs a, #tabs button")
            self.assertEqual(refused, [])
            b.close()


if __name__ == "__main__":
    unittest.main()
