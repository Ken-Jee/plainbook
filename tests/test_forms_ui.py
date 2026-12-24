"""Saving a form: once per form, also when the answer is lost, and only what was changed. Runs against either program."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from urllib.parse import quote

from moneyhub_oss.api import Hub
from tests.native_browser_fixture import ensure_native, stop_native
from tests.test_browser_ux import AS_OF, _Server, _available

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

NATIVE = bool(os.environ.get("MONEYHUB_TEST_NATIVE_BIN"))
d = lambda n: (date.fromisoformat(AS_OF) + timedelta(days=n)).isoformat()


CHECKS = ["CK 99", "CHK 104", "DDA CHECK 104", "SUBSTITUTE CHECK", "CHECK 104 CLEARED", "CHECK WITHDRAWAL 104", "IN-CLEARING CHECK"]  # as banks write them; the next ones are shops
SHOPS = ["Checkers", "CHECKCARD 104", "Check Into Cash"]


class _Forms(_Server):
    @classmethod
    def edit_bank(cls, path):
        with sqlite3.connect(path) as db:
            aid, iid = db.execute("SELECT account_id, item_id FROM accounts WHERE account_id='acc_chk_synthetic'").fetchone()
            for i, name in enumerate(["CHECK 1234", "CHECK #1235", "", ""]):
                db.execute("INSERT INTO transactions(transaction_id, account_id, item_id, date, amount_cents, currency, name, pending, category_primary, updated_at) "
                           "VALUES(?,?,?,?,?,'USD',?,0,'GENERAL_SERVICES','x')", (f"paper-{i}", aid, iid, d(-i - 1), 7000 + i, name))
            for name in CHECKS + SHOPS:
                for i in range(2):
                    db.execute("INSERT INTO transactions(transaction_id, account_id, item_id, date, amount_cents, currency, name, pending, category_primary, updated_at) "
                               "VALUES(?,?,?,?,?,'USD',?,0,'GENERAL_SERVICES','x')", (f"{name}-{i}".replace(" ", "-"), aid, iid, d(-i - 1), 500 + i, name))

    def post(self, path, body, key=None, method="POST"):
        ensure_native(type(self))
        headers = {"Content-Type": "application/json", "Origin": self.base, **({"Idempotency-Key": key} if key else {})}
        req = urllib.request.Request(self.base + path, method=method, headers=headers, data=json.dumps(body).encode())
        try:
            res = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as error:
            res = error
        with res:
            return res.status, json.load(res)

    def sql(self, text, *args):
        with sqlite3.connect(self.srv.app.cfg.hub_db, timeout=10) as db:
            return db.execute(text, args).fetchall()

    def total(self):
        tables = ["bills", "goals", "pay_series", "rules", "entries", "txn_splits", "feedback", "folders", "taxonomy"]
        return sum(self.sql(f"SELECT count(*) FROM {t}")[0][0] for t in tables + (["assets", "debts", "manual_valuations"] if NATIVE else []))


class SavedOnce(_Forms):
    def adds(self):
        txns = self.api("GET", "/api/transactions", query={"limit": 500})["items"]
        big = next(t for t in txns if t["spend"] and not t["pending"] and not t["split_of"] and t["amount_cents"] <= -1000)
        series = next(s["series_key"] for s in self.api("GET", "/api/recurring")["series"] if s["kind"] == "bill")
        yield "/api/bills", {"label": "Daycare", "amount_cents": 40000, "due_day": 18}
        yield "/api/pay-series", {"label": "Paycheck", "cadence": "biweekly", "amount_cents": 90000, "anchor_date": d(9)}
        yield "/api/goals", {"name": "Trip", "target_cents": 100000}
        yield "/api/rules", {"pattern": "synthetic once", "category": "groceries"}
        yield "/api/entries", {"text": "$20 cash lunch"}
        yield "/api/taxonomy", {"label": "Kites", "parent_id": "groceries"}
        yield "/api/feedback", {"target": "folder", "action": "create", "name": "Once"}
        yield "/api/feedback", {"target": "rule", "action": "create", "pattern": "synthetic twice", "category": "groceries", "field": "any"}
        yield "/api/feedback", {"target": "series", "id": series, "action": "bill"}
        yield "/api/feedback", {"target": "txn", "id": big["id"], "action": "split", "parts": [
            {"category": "groceries", "amount_cents": -big["amount_cents"] - 100}, {"category": "dining", "amount_cents": 100}]}
        if NATIVE:  # the Python copy keeps no manual items
            yield "/api/manual-assets", {"name": "House", "category": "Property", "balance_cents": 30000000, "balance_as_of": AS_OF}
            yield "/api/manual-debts", {"name": "Loan", "category": "Debt", "balance_cents": 500000, "balance_as_of": AS_OF}

    def test_a_repeated_key_adds_once_and_gets_the_first_answer(self):
        for i, (path, body) in enumerate(self.adds()):
            with self.subTest(path=path, body=body):
                key, n0 = f"form-{i}-0123456789abcdef", self.total()
                first = self.post(path, body, key)
                self.assertIn(first[0], (200, 201), first)
                n1 = self.total()
                self.assertGreater(n1, n0)
                if NATIVE and i % 4 == 0:
                    stop_native(type(self))  # an update or a power cut between the two tries
                self.assertEqual(self.post(path, body, key), first)
                self.assertEqual(self.total(), n1)
                # The same key with something else in the form: nothing is saved, and it says so.
                status, out = self.post(path, {**body, "label": "Other", "name": "Other", "pattern": "other", "text": "$9 cash other"}, key)
                self.assertEqual((status, self.total()), (422, n1), out)
                self.assertIn("already saved", out["error"])

    def test_a_refused_try_does_not_use_up_the_key(self):
        self.assertEqual(self.post("/api/bills", {"label": "Piano", "due_day": 99}, "refused-try-0123456789")[0], 400)
        self.assertEqual(self.post("/api/bills", {"label": "Piano", "due_day": 9}, "refused-try-0123456789")[0], 201)
        self.assertEqual(self.sql("SELECT due_day FROM bills WHERE label='Piano'"), [(9,)])

    def test_two_devices_and_callers_without_a_key(self):
        body = {"label": "Water", "amount_cents": 4000}
        for key in ("phone-0123456789abcdef", "laptop-0123456789abcdef", None, None):
            self.assertEqual(self.post("/api/bills", body, key)[0], 201)
        self.assertEqual(len(self.sql("SELECT 1 FROM bills WHERE label='Water'")), 4)
        out = []
        both = [threading.Thread(target=lambda: out.append(self.post("/api/bills", {"label": "Gas"}, "at-once-0123456789abcdef"))) for _ in range(4)]
        for t in both: t.start()
        for t in both: t.join()
        self.assertEqual([x == out[0] for x in out], [True] * 4)
        self.assertEqual(len(self.sql("SELECT 1 FROM bills WHERE label='Gas'")), 1)

    def test_the_save_and_its_key_are_kept_together_or_not_at_all(self):
        self.post("/api/bills", {"label": "Before"}, "together-0-0123456789")
        self.sql("CREATE TRIGGER no_keys BEFORE INSERT ON settings WHEN new.key LIKE 'once:%' BEGIN SELECT RAISE(ABORT, 'cut'); END")
        try:
            self.assertEqual(self.post("/api/bills", {"label": "Half"}, "together-1-0123456789")[0], 500)
            self.assertNotIn("Half", json.dumps(self.api("GET", "/api/recurring")))
            self.assertEqual(self.sql("SELECT 1 FROM bills WHERE label='Half'"), [])
        finally:
            self.sql("DROP TRIGGER no_keys")
        self.assertEqual(self.post("/api/bills", {"label": "Half"}, "together-1-0123456789")[0], 201)
        self.assertEqual(self.sql("SELECT count(*) FROM bills WHERE label='Half'"), [(1,)])

    def test_a_field_that_is_left_out_stays(self):
        plan = lambda **k: self.post("/api/plan", {"category": "dining", "month_from": "2030-06", **k}, method="PUT")
        self.assertEqual(plan()[0], 400)  # no plan yet: the amount is needed
        for ask, want in [({"amount_cents": 20000}, (20000, True)), ({"rollover": False}, (20000, False)), ({"amount_cents": 30000}, (30000, False))]:
            status, out = plan(**ask)
            self.assertEqual((status, out["amount_cents"], out["rollover"]), (200, *want))
        self.api("DELETE", "/api/plan/dining", query={"month": "2030-06"})
        self.assertEqual(plan(rollover=True)[0], 400)
        if NATIVE:
            link = next(a["account_id"] for a in self.api("GET", "/api/accounts")["accounts"] if a["type"] == "credit")
            debt = {"name": "Card", "category": "Debt", "balance_cents": 100, "balance_as_of": AS_OF, "linked_account_id": link}
            did = self.post("/api/manual-debts", debt)[1]["id"]
            self.assertEqual(self.post(f"/api/manual-debts/{did}", {"name": "Blue card"}, method="PATCH")[0], 200)
            self.assertEqual(self.sql("SELECT name, balance_cents, linked_account_id FROM debts WHERE id=?", did), [("Blue card", 100, link)])
            self.assertEqual(self.post(f"/api/manual-debts/{did}", {"name": ""}, method="PATCH")[0], 400)
            self.assertEqual(self.post("/api/manual-debts/999", {"name": "x"}, method="PATCH")[0], 404)

    def test_kept_answers_do_not_pile_up(self):
        for i in range(210):
            self.post("/api/planner/carry", {"on": bool(i % 2)}, f"many-{i}-0123456789")
        self.assertEqual(self.sql("SELECT count(*) FROM settings WHERE key LIKE 'once:%'"), [(200,)])
        n = self.total()
        self.assertEqual(self.post("/api/goals", {"name": "Newest", "target_cents": 5}, "newest-0123456789")[0], 201)
        self.assertEqual(self.post("/api/goals", {"name": "Newest", "target_cents": 5}, "newest-0123456789")[0], 201)
        self.assertEqual(self.total(), n + 1)

    def test_a_kept_answer_goes_after_a_day(self):
        # It repeats what was typed, also a note that was deleted since.
        kept = lambda: [v for v, in self.sql("SELECT value FROM settings WHERE key LIKE 'once:%'") if "private words" in v]
        for how in ("next save", "restart"):
            with self.subTest(how=how):
                bill = self.post("/api/bills", {"label": "Aged", "note": "private words"}, f"aged-{how[:4]}-0123456789")[1]["id"]
                self.api("DELETE", f"/api/bills/{bill}")
                for hours, left in ((-23, 1), (-25, 0)):
                    self.sql("UPDATE settings SET value=strftime('%Y-%m-%dT%H:%M:%S+00:00','now',?) || substr(value,26) WHERE key LIKE 'once:%' AND value LIKE '%private words%'", f"{hours} hours")
                    if how == "next save":
                        self.assertEqual(self.post("/api/planner/carry", {"on": True}, f"later{hours}-0123456789")[0], 200)
                    elif NATIVE:
                        stop_native(type(self)); self.api("GET", "/api/goals")
                    else:
                        Hub(self.srv.app.cfg).close()
                    self.assertEqual(len(kept()), left, hours)


class _FormScreens:
    engine = "chromium"

    def lose(self, page, path):
        """The first save reaches the server, but its answer never comes back."""
        keys = []

        def handle(route):
            if route.request.method != "POST":
                return route.continue_()
            keys.append(route.request.headers.get("idempotency-key"))
            if len(keys) == 1:
                route.fetch()
                return route.abort()
            route.continue_()
        page.route("**" + path, handle)
        return keys

    def open(self, page, at, sheet, form):
        page.goto("about:blank")
        page.goto(self.base + at, wait_until="networkidle")
        page.locator(sheet).first.evaluate("(e) => e.click()")
        page.wait_for_selector(form)
        return page.locator(form + " [type=submit]")

    def test_save_again_after_a_lost_answer_saves_once(self):
        forms = [("/#/recurring?view=list", "[data-sheet=bill-edit][data-id='']", "#bill-form", "/api/bills", {"label": "Daycare", "amount": "400", "next_date": d(3)}, "bills"),
                 ("/#/plan", "[data-sheet=goal]:not([data-id]), [data-sheet=goal][data-id='']", "#goal-form", "/api/goals", {"name": "Trip", "target": "1000"}, "goals"),
                 ("/#/categories", "[data-sheet=node-edit]:not([data-id]), [data-sheet=node-edit][data-id='']", "#node-form", "/api/taxonomy", {"label": "Kites"}, "taxonomy")]
        if NATIVE:
            forms.append(("/#/networth", "[data-sheet=valuation-add]", "[data-kind=asset]", "/api/manual-assets", {"name": "House", "value": "300000"}, "assets"))
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            for at, sheet, form, path, fill, table in forms:
                with self.subTest(form=form):
                    keys = self.lose(page, path)
                    if table == "assets":
                        self.open(page, at, sheet, form + "[data-sheet=manual-edit]"); page.locator("[data-kind=asset][data-sheet=manual-edit]").last.click()
                        form = "#manual-form"
                    else:
                        self.open(page, at, sheet, form)
                    n = self.sql(f"SELECT count(*) FROM {table}")[0][0]
                    if table == "taxonomy":
                        page.locator(form + " [name=role]").select_option("discretionary")
                    for name, value in fill.items():
                        page.locator(f"{form} [name={name}]").fill(value)
                    save = page.locator(form + " [type=submit]")
                    save.click()
                    page.wait_for_function("() => document.querySelector('.sheet [role=alert]:not([hidden]), .sheet-notice.show')")
                    expect(save).to_be_enabled()
                    save.click()
                    expect(page.locator(form)).to_have_count(0)
                    self.assertEqual(self.sql(f"SELECT count(*) FROM {table}"), [(n + 1,)])
                    self.assertTrue(keys[0] and keys[0] == keys[1], keys)
                    page.unroute("**" + path)
            self.assertEqual(errors, [])
            b.close()

    def test_a_recurring_charge_changed_again_after_a_lost_answer_is_changed_once(self):
        rules = lambda: self.sql("SELECT field, value FROM series_rules WHERE undone_at IS NULL ORDER BY field")
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            keys = self.lose(page, "/api/series-rules")
            form = "[data-edit-form]"
            for lost, change in ((1, {"amt": "77.77"}), (2, {"amt": "78.88", "cad": "weekly"})):
                with self.subTest(lost=lost):
                    self.sql("DELETE FROM series_rules")
                    save = self.open(page, "/#/recurring?view=paychecks", ".prow [data-sheet=edit]", form)
                    keys.clear()
                    if lost == 2:  # the first part is saved, the answer to the second is lost
                        page.unroute("**/api/series-rules")
                        page.route("**/api/series-rules", lambda r: (keys.append(r.request.headers.get("idempotency-key")),
                                                                     (r.fetch(), r.abort()) if len(keys) == 2 else r.continue_()))
                    page.locator(form + " [name=amt]").fill(change["amt"])
                    if "cad" in change:
                        page.locator(form + " [name=cad]").select_option(change["cad"])
                    save.click()
                    expect(page.locator(".sheet-notice")).to_contain_text("offline")
                    expect(save).to_be_enabled()
                    save.click()
                    expect(page.locator(form + " [data-k=undo]")).to_be_visible()
                    self.assertEqual(rules(), [(f, v) for f, v in (("amount", str(round(float(change["amt"]) * 100))), ("cadence", change.get("cad"))) if v])
                    self.assertTrue(keys[lost - 1] and keys[lost - 1] == keys[-1], keys)
            self.assertEqual(errors, [])
            b.close()

    def test_a_double_click_saves_once(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            for path, table, at, sheet, form, fill in [
                    ("/api/bills", "bills", "/#/recurring?view=list", "[data-sheet=bill-edit][data-id='']", "#bill-form", {"label": "Piano", "amount": "50"}),
                    ("/api/pay-series", "pay_series", "/#/recurring?view=paychecks", None, "[data-addpay]", {"date": d(5), "amt": "900"})]:
                with self.subTest(form=form):
                    page.route("**" + path, lambda route: (time.sleep(.3), route.continue_()))
                    if sheet:
                        self.open(page, at, sheet, form)
                    else:
                        page.goto(self.base + at, wait_until="networkidle")
                        page.evaluate("() => { const b = document.createElement('button'); b.dataset.sheet = 'add-pay'; document.body.append(b); b.click(); }")
                    for name, value in fill.items():
                        page.locator(f"{form} [name={name}]").fill(value)
                    n = self.sql(f"SELECT count(*) FROM {table}")[0][0]
                    page.locator(form + " [type=submit]").evaluate("(e) => { e.click(); e.click(); }")
                    expect(page.locator(form)).to_have_count(0)
                    page.wait_for_timeout(700)
                    self.assertEqual(self.sql(f"SELECT count(*) FROM {table}"), [(n + 1,)])
                    page.unroute("**" + path)
            self.assertEqual(errors, [])
            b.close()

    def test_changing_the_form_after_a_lost_answer_says_it_was_saved(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            self.lose(page, "/api/bills")
            save = self.open(page, "/#/recurring?view=list", "[data-sheet=bill-edit][data-id='']", "#bill-form")
            page.locator("#bill-form [name=label]").fill("Lessons")
            page.locator("#bill-form [name=amount]").fill("40")
            save.click()
            expect(page.locator("#bill-form [data-form-error]")).to_be_visible()
            page.locator("#bill-form [name=amount]").fill("45")
            save.click()
            expect(page.locator("#bill-form [data-form-error]")).to_contain_text("already saved")
            self.assertEqual(self.sql("SELECT amount_cents FROM bills WHERE label='Lessons'"), [(4000,)])
            self.assertEqual(errors, [])
            b.close()

    def test_sorting_one_paper_check_leaves_the_others(self):
        category = lambda i: self.api("GET", f"/api/transactions/paper-{i}")["category"]
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            for i in (0, 2):
                other = category(i + 1)
                page.goto("about:blank")
                page.goto(self.base + "/#/transactions", wait_until="networkidle")
                page.locator(f"[data-sheet=txn][data-id=paper-{i}]").first.click()
                page.locator("[data-act=t-pick]").click()
                expect(page.locator("#scope-this")).to_be_checked()
                page.locator("#sheet-root .cs-row.tree[data-cat=groceries]").click()
                expect(page.locator(".txn-hero .chip")).to_contain_text("Groceries")
                self.assertEqual((category(i), category(i + 1)), ("groceries", other))
            self.assertEqual(errors, [])
            b.close()

    def test_a_paper_check_is_told_from_a_shop(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            for name in CHECKS + SHOPS:
                with self.subTest(name=name):
                    page.goto("about:blank")
                    page.goto(self.base + "/#/transactions", wait_until="networkidle")
                    page.locator(f"[data-sheet=txn][data-id={name.replace(' ', '-')}-0]").first.evaluate("(e) => e.click()")
                    page.locator("[data-act=t-pick]").click()
                    expect(page.locator("#scope-this")).to_be_checked(checked=name in CHECKS)
            self.assertEqual(errors, [])
            b.close()

    def test_every_file_can_be_picked_on_an_iphone(self):
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            page.goto(self.base + "/#/connections", wait_until="networkidle")
            page.click(".card.add-file")
            self.assertIsNone(page.locator("#bf-file").get_attribute("accept"))  # iOS greys out .ofx and .qfx otherwise
            b.close()

    def test_an_edit_made_meanwhile_on_another_device_stays(self):
        bill = self.api("POST", "/api/bills", {"label": "Rent", "amount_cents": 120000, "cadence": "monthly", "kind": "bill", "next_date": d(6), "tags": ["home"]})
        goal = self.api("POST", "/api/goals", {"name": "Trip", "target_cents": 100000, "saved_cents": 20000})
        month = AS_OF[:7]
        self.api("PUT", "/api/plan", {"category": "groceries", "amount_cents": 50000, "rollover": True, "month_from": month})
        cases = [("/#/recurring?view=list", f"[data-sheet=bill-edit][data-id='{bill['id']}']", "#bill-form", ("note", "Paid by card"),
                  ("PATCH", f"/api/bills/{bill['id']}", {"amount_cents": 125000}),
                  "SELECT amount_cents, note, cadence, next_date, tags FROM bills WHERE label='Rent'", (125000, "Paid by card", "monthly", d(6), "home")),
                 ("/#/plan", f"[data-sheet=goal][data-id='{goal['id']}']", "#goal-form", ("name", "Trip to Rome"),
                  ("PATCH", f"/api/goals/{goal['id']}", {"saved_cents": 70000}),
                  "SELECT name, saved_cents, target_cents FROM goals WHERE name LIKE 'Trip%'", ("Trip to Rome", 70000, 100000)),
                 (f"/#/plan?month={month}", "[data-sheet=category][data-cat=groceries]", "#cat-form", ("rollover", None),
                  ("PUT", "/api/plan", {"category": "groceries", "amount_cents": 60000, "rollover": True, "month_from": month}),
                  f"SELECT amount_cents, rollover FROM budgets WHERE category='groceries' AND month_from='{month}'", (60000, 0))]
        if NATIVE:
            item = {"name": "House", "category": "Property", "balance_cents": 30000000, "balance_as_of": AS_OF}
            hid = self.api("POST", "/api/manual-assets", item)["id"]
            cases.append(("/#/networth", f"[data-sheet=manual-edit][data-kind=asset][data-id='{hid}']", "#manual-form", ("name", "Cabin"),
                          ("PUT", f"/api/manual-assets/{hid}", {**item, "balance_cents": 31000000}),
                          f"SELECT name, balance_cents FROM assets WHERE id={hid}", ("Cabin", 31000000)))
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            for at, sheet, form, (field, value), other, sql, want in cases:
                with self.subTest(form=form):
                    save = self.open(page, at, sheet, form)
                    self.api(*other)
                    box = page.locator(f"{form} [name={field}]")
                    if value is None:
                        box.uncheck()
                    else:
                        if not box.is_visible():
                            page.locator(form).get_by_role("button", name="More options").click()
                        box.fill(value)
                    save.click()
                    expect(page.locator(form)).to_have_count(0)
                    self.assertEqual(self.sql(sql), [want])
            self.assertEqual(errors, [])
            b.close()

    def test_what_the_form_shows_is_saved_when_it_can_not_show_what_is_stored(self):
        """An account that is no longer offered, a trial that was only suggested, a shop whose category nobody confirmed."""
        self.sql("DELETE FROM merchants")
        keys = sorted({t["merchant_key"] for t in self.api("GET", "/api/transactions", query={"limit": 500})["items"] if t["spend"] and len(t["merchant_key"]) > 5})[-3:]
        for key in keys:
            self.sql("INSERT INTO merchants(merchant_key, category, updated_at, confirmed, source, confidence) VALUES(?,'dining','x',0,'model',0.5)", key)
        self.post("/api/rules", {"pattern": self.api("GET", "/api/merchant/" + quote(keys[1]))["merchant"], "category": "groceries"})
        bill = self.api("POST", "/api/bills", {"label": "Quartz", "amount_cents": 4321, "cadence": "monthly", "next_date": d(20), "trial": True, "trial_ends_on": d(20)})["id"]
        self.sql("UPDATE bills SET trial_state='suggested' WHERE id=?", bill)
        with sqlite3.connect(self.srv.app.cfg.bank_db) as db:
            db.execute("INSERT INTO accounts(account_id, item_id, name, type, subtype, updated_at) SELECT 'acc_gone', item_id, 'Rainy day', 'depository', 'savings', updated_at FROM accounts WHERE account_id='acc_chk_synthetic'")
        goal = self.api("POST", "/api/goals", {"name": "Roof", "target_cents": 100000, "account_id": "acc_gone"})["id"]
        with sqlite3.connect(self.srv.app.cfg.bank_db) as db:
            db.execute("UPDATE accounts SET type='investment', subtype='brokerage' WHERE account_id='acc_gone'")
        shop = lambda key: f"SELECT label, category, confirmed, source FROM merchants WHERE merchant_key='{key}'"
        open_shop = lambda key: (f"/#/merchant?key={quote(key)}", "[data-sheet=merchant-edit]", "#m-form")
        theirs = lambda: self.api("PATCH", "/api/merchants/" + quote(keys[2]), {"category": "travel"})
        cases = [("/#/plan", f"[data-sheet=goal][data-id='{goal}']", "#goal-form", {}, None, f"SELECT name, account_id FROM goals WHERE id={goal}", ("Roof", None)),
                 ("/#/recurring?view=list", f"[data-sheet=bill-edit][data-id='{bill}']", "#bill-form", {}, None, f"SELECT trial_state, next_date FROM bills WHERE id={bill}", ("confirmed", d(20))),
                 (*open_shop(keys[0]), {"label": "Corner place"}, None, shop(keys[0]), ("Corner place", "dining", 1, "user")),
                 (*open_shop(keys[1]), {"label": "By rule"}, None, shop(keys[1]), ("By rule", "dining", 0, "model")),  # the rule still decides
                 (*open_shop(keys[2]), {"label": "Named here"}, theirs, shop(keys[2]), ("Named here", "travel", 1, "user"))]
        # The newest charge was sorted on its own: a new name for the shop leaves the others where they are.
        for name, own, alone in (("Checkers", "groceries", {"action": "category", "category": "travel", "scope": "this"}), ("Check Into Cash", None, {"action": "category", "category": "travel", "scope": "this"}),
                                 ("CHECKCARD 104", "groceries", {"action": "split", "parts": [{"category": "travel", "amount_cents": 300}, {"category": "dining", "amount_cents": 200}]})):
            newest = f"{name}-0".replace(" ", "-")
            key = next(t["merchant_key"] for t in self.api("GET", "/api/transactions", query={"limit": 500})["items"] if t["id"] == newest)
            if own:
                self.api("PATCH", "/api/merchants/" + quote(key), {"category": own})
            self.assertEqual(self.post("/api/feedback", {"target": "txn", "id": newest, **alone})[0], 201)
            cases.append((*open_shop(key), {"label": "Named again"}, None, shop(key), ("Named again", own, int(bool(own)), "user")))
        if NATIVE:
            card = next(a["account_id"] for a in self.api("GET", "/api/accounts")["accounts"] if a["type"] == "credit")
            debt = self.post("/api/manual-debts", {"name": "Card", "category": "Debt", "balance_cents": 900000, "balance_as_of": AS_OF, "linked_account_id": card})[1]["id"]
            self.assertEqual(self.post("/api/account-classifications/" + quote(card), {"type": "unknown", "subtype": ""}, method="PUT")[0], 200)
            cases.append(("/#/networth", f"[data-sheet=manual-edit][data-kind=debt][data-id='{debt}']", "#manual-form", {"value": "8500"}, None,
                          f"SELECT balance_cents, linked_account_id FROM debts WHERE id={debt}", (850000, None)))
        with sync_playwright() as p:
            b, ctx, page, errors = self.page(p, self.engine, service_workers="block")
            for at, sheet, form, fill, other, sql, want in cases:
                with self.subTest(form=form, want=want):
                    save = self.open(page, at, sheet, form)
                    if other:
                        other()
                    for name, value in fill.items():
                        page.locator(f"{form} [name={name}]").evaluate("(e, v) => { e.value = v; }", value) if name == "role" else page.locator(f"{form} [name={name}]").fill(value)
                    save.click()
                    expect(page.locator(form)).to_have_count(0)
                    self.assertEqual(self.sql(sql), [want])
            self.assertEqual(errors, [])
            b.close()


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class FormsChromium(_FormScreens, _Forms):
    pass


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available")
class FormsWebKit(_FormScreens, _Forms):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
