import json
import os
from pathlib import Path
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request


def run(binary, browser=False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.test_shorthand import check_due_like_the_app
    check_due_like_the_app([str(binary)])
    rng = random.Random(73191)
    with tempfile.TemporaryDirectory(prefix="money-paths-") as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env.update(MONEYHUB_DATA_DIR=str(root / "hub"), MONEYHUB_BANK_DB=str(root / "bank.sqlite"), MONEYHUB_NO_AUTH="1", MONEYHUB_TODAY="2030-06-15", MONEYHUB_NOTIFIER="none", MONEYHUB_AGENT_RATE="10000", MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1] / "moneyhub_oss/static"))
        subprocess.run([binary, "fixture", env["MONEYHUB_BANK_DB"], "--as-of", "2030-06-15"], env=env, check=True, stdout=subprocess.DEVNULL)
        with sqlite3.connect(env["MONEYHUB_BANK_DB"]) as db:
            saved, item = db.execute("SELECT account_id,item_id FROM accounts WHERE subtype='savings'").fetchone()
            for name, cents in [("Riverbend Rent", 90000), ("Riverbend Loan", 80000)]:
                for month in range(1, 6):
                    db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,updated_at) VALUES(?,?,?,?,?,'USD',?,?,0,'RENT_AND_UTILITIES','RENT_AND_UTILITIES_RENT','2030-06-15')",
                               (f"{name}-{month}", saved, item, f"2030-{month:02d}-17", cents, name, name))
            db.execute("UPDATE balances SET current_cents=100000,available_cents=100000 WHERE account_id=?", (saved,))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        def api(method, path, body=None, token=None):
            headers = {"Content-Type": "application/json", "Origin": base}
            if token:
                headers["Authorization"] = "Bearer " + token
            req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=headers)
            with urllib.request.urlopen(req) as response:
                return json.load(response)

        def start():
            log = (root / "server.log").open("w")
            proc = subprocess.Popen([binary, "serve", "--bind", "127.0.0.1", "--port", str(port)], env=env, stdout=log, stderr=log)
            log.close()
            for _ in range(100):
                try:
                    api("GET", "/api/accounts")
                    return proc
                except OSError:
                    time.sleep(.1)
            raise AssertionError("synthetic server did not start")

        proc = start()
        try:
            due = [b for b in api("GET", "/api/home")["safe"]["bills"] if b["merchant"].startswith("Riverbend ")]
            assert sum(b["bill_cents"] for b in due) == 170000, due
            assert sum(b["covered_cents"] for b in due) == 100000, "savings pays its 1,000 once, not for each bill"

            def plan(month):
                return api("GET", "/api/plan?month=2030-" + month)

            for month, amount in [("01", 10000), ("03", 20000), ("07", 30000)]:
                api("PUT", "/api/plan", {"category": "dining", "month_from": "2030-" + month, "amount_cents": amount})
            before = plan("02")
            assert api("DELETE", "/api/plan/dining?month=2030-03")["deleted"] == 1
            assert plan("02") == before
            assert not plan("03")["rows"] and not plan("06")["has_plan"]
            assert not api("GET", "/api/home")["month"]["has_plan"]
            assert (plan("07")["planned_cents"], plan("07")["carried_cents"]) == (30000, 0)
            assert api("DELETE", "/api/plan/dining?month=2030-03")["deleted"] == 0
            api("PUT", "/api/plan", {"category": "dining", "month_from": "2030-03", "amount_cents": 0})
            assert plan("03")["rows"][0]["planned_cents"] == 0
            assert plan("03")["left_cents"] < 0 and plan("04")["carried_cents"] == 0, "overspending is not carried on as a debt"
            assert api("DELETE", "/api/plan/dining?month=2030-05")["deleted"] == 1
            assert plan("04")["has_plan"] and not plan("05")["has_plan"]
            assert plan("07")["planned_cents"] == 30000

            token = api("POST", "/api/agents/tokens", {"label": "Synthetic money paths", "scopes": [{"data_type": k, "mode": "read", "redaction": "full"} for k in ["accounts", "balances"]] + [{"data_type": "views", "mode": "write"}]})["token"]
            layout = {"version": 1, "pages": [{"id": "money", "title": "Money", "cards": [{"id": "net", "title": "Net worth", "widget": "stat", "query": {"source": "balances"}}]}]}
            result = api("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "set_view", "arguments": {"id": "money", "layout": layout}}}, token)["result"]
            assert not result["isError"], result
            api("POST", "/api/manual-assets", {"name": "Synthetic property", "category": "Property", "balance_cents": 123400, "balance_as_of": "2030-06-15"})
            api("POST", "/api/manual-debts", {"name": "Synthetic debt", "category": "Debt", "balance_cents": 4500, "balance_as_of": "2030-06-15"})
            accounts = api("GET", "/api/accounts")["accounts"]
            ids = [a["account_id"] for a in accounts]
            api("POST", "/api/manual-debts", {"name": "Synthetic linked debt", "category": "Debt", "balance_cents": 777, "balance_as_of": "2030-06-15", "linked_account_id": ids[0]})
            masked = api("POST", "/api/agents/tokens", {"label": "Synthetic masked paths", "scopes": [{"data_type": "balances", "mode": "read"}]})["token"]
            goal = api("POST", "/api/goals", {"name": "Synthetic linked goal", "kind": "custom", "target_cents": 100000, "saved_cents": 40000, "account_id": ids[0]})["id"]
            manual = api("POST", "/api/goals", {"name": "Synthetic manual goal", "kind": "custom", "target_cents": 100000, "saved_cents": 40000})["id"]
            kinds = [("depository", "checking"), ("depository", "savings"), ("investment", "brokerage"), ("credit", "credit card"), ("loan", "personal"), ("unknown", "")]
            for case in range(32):
                proc.terminate(); proc.wait(timeout=10)
                expected_assets, expected_debts = 123400, 4500
                expected = {}
                overrides = {}
                with sqlite3.connect(env["MONEYHUB_BANK_DB"]) as db:
                    for index, account in enumerate(ids):
                        kind, subtype = kinds[(case + index) % len(kinds)]
                        balance = None if (case + index) % 4 == 0 else rng.randrange(-200000, 500000)
                        source = rng.choice([None, "depository", "credit", "investment", "loan", "other", "unknown"])
                        overrides[account] = (case + index) % 5 != 0
                        if not overrides[account]:
                            kind, subtype = source, None
                        db.execute("UPDATE accounts SET type=?,subtype=NULL WHERE account_id=?", (source, account))
                        db.execute("DELETE FROM balances WHERE account_id=?", (account,))
                        if (case + index) % 8 != 0:
                            db.execute("INSERT INTO balances(account_id,fetched_at,current_cents,available_cents,limit_cents,currency) VALUES(?,'2030-06-15T12:00:00Z',?,?,500000,'USD')", (account, balance, balance))
                        expected[account] = (kind, subtype, balance, source)
                proc = start()
                for account, (kind, subtype, balance, source) in expected.items():
                    api("PUT", "/api/account-classifications/" + account, {"type": kind, "subtype": subtype} if overrides[account] else {"type": None})
                    if balance is not None:
                        if kind in ["depository", "investment"]:
                            expected_assets += balance
                        elif kind in ["credit", "loan"]:
                            expected_debts += balance
                owner = api("GET", "/api/accounts")
                nw = owner["net_worth"]
                k, _, b, _ = expected[ids[0]]
                if k not in ["credit", "loan"] or b is None:
                    expected_debts += 777
                assert (nw["assets_cents"], nw["liabilities_cents"], nw["total_cents"]) == (expected_assets, expected_debts, expected_assets - expected_debts), (case, nw)
                excluded = {a for a, (k, _, b, _) in expected.items() if k not in ["depository", "investment", "credit", "loan"] or b is None}
                assert set(nw["excluded_account_ids"]) == excluded
                assert nw["complete"] == (not excluded)
                dashboard = api("GET", "/api/home")
                home = dashboard["net_worth"]
                safe, balance = dashboard["safe"], dashboard["balance"]
                contributing = {aid for aid, (k, st, b, _) in expected.items() if k == "depository" and st == "checking" and b is not None}
                assert set(safe["account_ids"]) == {row["account_id"] for row in balance["accounts"]} == contributing
                assert safe["available_cents"] == balance["available_cents"]
                if not contributing:
                    assert not balance["complete"] and not safe["complete"] and safe["safe_cents"] is None
                    assert api("GET", "/api/planner")["current"]["safe_cents"] is None
                for key in ["total_cents", "assets_cents", "liabilities_cents", "complete", "exclusions"]:
                    assert home[key] == nw[key]
                cli = json.loads(subprocess.check_output([binary, "short", "bal", "--json"], env=env))
                assert cli["net_worth_cents"] == nw["total_cents"]
                text = subprocess.check_output([binary, "short", "bal"], env=env, text=True)
                assert ("incomplete; known subtotal" in text) == bool(excluded)
                for key in ["assets_cents", "liabilities_cents", "total_cents", "complete", "exclusions"]:
                    assert cli["net_worth"][key] == nw[key], (case, key)
                for name in ["get_balances", "list_accounts"]:
                    result = api("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}, token)["result"]
                    assert not result["isError"], result
                    payload = json.loads(result["content"][0]["text"])["result"]
                    rows = payload["balances" if name == "get_balances" else "accounts"]
                    for row in rows:
                        k, st, b, source = expected[row["account_id"]]
                        assert (row["type"], row["subtype"], row["current_cents"], row["source_type"]) == (k, st, b, source)
                    if name == "get_balances":
                        assert payload["net_worth"] == cli["net_worth"]
                masked_result = api("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_balances", "arguments": {}}}, masked)["result"]
                assert not masked_result["isError"]
                masked_nw = json.loads(masked_result["content"][0]["text"])["result"]["net_worth"]
                assert masked_nw["total_cents"] == nw["total_cents"]
                assert not set(masked_nw["excluded_account_ids"]) & set(ids)
                rendered = api("GET", "/api/views/money/data")["pages"][0]["cards"][0]["data"]
                assert rendered["value"] == nw["total_cents"]
                assert rendered["net_worth"] == cli["net_worth"]
                goals = api("GET", "/api/goals")
                assert api("GET", "/api/plan")["goals"] == goals
                linked = next(g for g in goals if g["id"] == goal)
                k, st, b, _ = expected[ids[0]]
                saved = b if k == "depository" else None
                assert linked["current_cents"] == saved
                assert (linked["pct"] is None) == (saved is None)
                assert linked["saved_cents"] == 40000
                assert next(g for g in goals if g["id"] == manual)["current_cents"] == 40000
                emergency = next(g for g in goals if g["kind"] == "emergency")
                savings = [a for a in owner["accounts"] if a["type"] == "depository" and a["subtype"] == "savings"]
                assert emergency["current_cents"] == (savings[0]["current_cents"] if savings else None)
                if browser:
                    check_ui(base, expected)
            if browser:
                check_trial_input(base)
            print("PASS: 32 generated persisted-classification/null cases across HTTP, CLI, agent tools, saved views, goals" + (" and rendered Home/trial input" if browser else ""))
        finally:
            proc.terminate(); proc.wait(timeout=10)


def check_ui(base, expected):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(base + "/#/home")
        page.locator('.db-acct').first.wait_for()
        for group in page.locator('.db-acct').all():
            group.locator('summary').click()
        rows = page.locator('.db-acct-list a').all()
        assert len(rows) == len(expected)
        for row in rows:
            from urllib.parse import parse_qs
            account = parse_qs(row.get_attribute("href").partition("?")[2])["id"][0]
            if expected[account][2] is None:
                assert row.locator('.amt').inner_text() == "—", (account, row.inner_text())
                assert "Balance unavailable" in row.inner_text()
        groups = {"checking": lambda k, st: k == "depository" and st == "checking", "cards": lambda k, st: k == "credit", "savings": lambda k, st: k == "depository" and st != "checking", "investments": lambda k, st: k == "investment", "loans": lambda k, st: k == "loan", "other": lambda k, st: k not in ["depository", "investment", "credit", "loan"]}
        for group, matches in groups.items():
            members = [b for k, st, b, _ in expected.values() if matches(k, st)]
            if not members:
                continue
            summary = page.locator(f'.db-acct[data-k="{group}"] summary')
            shown = summary.locator('.amt').inner_text().replace("−", "-").replace("$", "").replace(",", "")
            assert abs(float(shown) * 100 - sum(b or 0 for b in members)) <= 50
            assert ("Incomplete · known subtotal" in summary.inner_text()) == (None in members)
        net = page.locator('[data-k="net-cash"]')
        incomplete = any(k not in ["depository", "investment", "credit", "loan"] or (b is None and (k == "credit" or (k == "depository" and st == "checking"))) for k, st, b, _ in expected.values())
        cash_members = any(k == "credit" or (k == "depository" and st == "checking") for k, st, _, _ in expected.values())
        assert bool(net.count()) == cash_members
        if cash_members:
            assert ("Incomplete · known subtotal" in net.inner_text()) == incomplete
        cents = sum(b or 0 for k, st, b, _ in expected.values() if k == "depository" and st == "checking") - sum(b or 0 for k, st, b, _ in expected.values() if k == "credit")
        if cash_members:
            shown = net.locator('.amt').inner_text().replace("−", "-").replace("$", "").replace(",", "")
            assert abs(float(shown) * 100 - cents) <= 50
        page.goto(base + "/#/spending?view=plan")
        page.get_by_text("Synthetic linked goal", exact=True).wait_for()
        goal = page.locator('.card', has=page.get_by_text("Synthetic linked goal", exact=True))
        k, _, b, _ = expected[next(iter(expected))]
        if k != "depository" or b is None:
            assert "Balance unavailable" in goal.inner_text()
            assert "0%" not in goal.inner_text()
            goal.click()
            assert "Balance unavailable" in page.locator('.sheet').inner_text()
        assert "NaN" not in page.locator('#view').inner_text()
        browser.close()


def check_trial_input(base):
    from playwright.sync_api import sync_playwright, expect
    with sync_playwright() as p:
        for engine in [p.chromium, p.webkit]:
            options = {"executable_path": os.environ["WEBKIT_TEST_EXECUTABLE"]} if engine.name == "webkit" and "WEBKIT_TEST_EXECUTABLE" in os.environ else {}
            browser = engine.launch(**options)
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            def bills():
                return context.request.get(base+"/api/recurring").json()["bills"]
            try:
                accounts = context.request.get(base+"/api/accounts").json()
                for case, (price, cents) in enumerate([("0.00", 0), ("0.29", 29), ("5.25", 525), ("", None)]):
                    page.goto(base+"/#/recurring?view=all", wait_until="networkidle")
                    page.get_by_role("button", name="Track a free trial", exact=True).click()
                    label = f"Synthetic trial input {engine.name} {case}"
                    page.locator('[name="label"]').fill(label)
                    date_input = page.locator('[name="trial_ends_on"]')
                    date_input.fill("2030-07-02")
                    before = bills()
                    if case == 0:
                        date_input.fill("")
                        page.locator('#bill-form [type="submit"]').click()
                        expect(page.locator("#trial-date-error")).to_be_visible()
                        assert bills() == before, "a cleared trial date cannot write a bill"
                        date_input.fill("2030-07-02")
                        for invalid in ["5.255", "0.001", "123.456", "-0.01", "90071992547409.92"]:
                            page.locator('[name="amount"]').fill(invalid)
                            page.locator('#bill-form [type="submit"]').click()
                            expect(page.locator("#trial-price-error")).to_be_visible()
                            expect(page.locator("#bill-form")).to_be_visible()
                            assert bills() == before, (engine.name, invalid, "invalid prices never round or write")
                    page.locator('[name="amount"]').fill(price)
                    page.locator('#bill-form [type="submit"]').click()
                    expect(page.locator("#bill-form")).to_have_count(0)
                    page.wait_for_load_state("networkidle")
                    row = next(t for t in context.request.get(base+"/api/trials").json()["trials"] if t["label"] == label)
                    assert row["amount_cents"] == cents, (engine.name, price, row)
                    assert row["trial_ends_on"] == "2030-07-02"
                    if cents == 525:
                        assert context.request.patch(base+f'/api/bills/{row["id"]}', data={"next_date": "2030-07-10"}, headers={"Origin": base}).ok
                    page.goto(base+"/#/recurring?view=list", wait_until="networkidle")
                    page.locator(f'[data-sheet="bill-edit"][data-id="{row["id"]}"]').click()
                    expect(page.locator('[name="amount"]')).to_have_value("" if cents is None else f"{cents / 100:.2f}")
                    if case == 0:
                        page.get_by_role("button", name="More options", exact=True).click()
                        expect(page.get_by_role("button", name="Fewer options", exact=True)).to_have_attribute("aria-expanded", "true")
                        expect(page.locator('[name="paid_from"]')).to_be_visible()
                        expect(page.locator('[name="trial"]')).not_to_be_visible()
                        expect(page.locator('[name="next_date"]')).not_to_be_visible()
                        expect(page.locator('[name="due_day"]')).not_to_be_visible()
                        save = page.locator('#bill-form [type="submit"]')
                        assert save.evaluate('el=>{const r=el.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight&&el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}'), "expanded options never obscure Save"
                        assert page.locator('.trial-footer').evaluate('el=>Math.abs(el.getBoundingClientRect().bottom-el.closest(".sheet").getBoundingClientRect().bottom)<2'), "footer stays at the sheet bottom"
                        page.get_by_role("button", name="Fewer options", exact=True).click()
                        expect(page.get_by_role("button", name="More options", exact=True)).to_have_attribute("aria-expanded", "false")
                    page.locator('[name="note"]').fill("Keep the saved price while editing this note")
                    page.locator('[name="trial_ends_on"]').fill("2030-07-03")
                    page.locator('#bill-form [type="submit"]').click()
                    expect(page.locator("#bill-form")).to_have_count(0)
                    page.wait_for_load_state("networkidle")
                    row = next(t for t in context.request.get(base+"/api/trials").json()["trials"] if t["label"] == label)
                    assert row["amount_cents"] == cents, (engine.name, "editing a note preserves known cents and unknown prices", row)
                    assert row["trial_ends_on"] == "2030-07-03"
                    saved = next(b for b in bills() if b["id"] == row["id"])
                    assert saved["note"] == "Keep the saved price while editing this note"
                    assert saved["next_date"] == ("2030-07-10" if cents == 525 else "2030-07-03"), "preserve explicit billing dates; derive the rest from the changed trial end"
                    assert saved["due_day"] == int(saved["next_date"][-2:]), "due day follows the first charge"
                    if cents is None or cents == 0:
                        for view in ["all", "list"]:
                            page.goto(base+f"/#/recurring?view={view}", wait_until="networkidle")
                            if view == "all":
                                expect(page.locator('[data-k="subscriptions"]')).to_be_visible()
                            else:
                                expect(page.locator('.billlist')).to_be_visible()
                            item = page.locator(f'[data-sheet="bill-edit"][data-id="{row["id"]}"]')
                            expect(item).to_contain_text(("Unavailable" if view == "all" else "Amount unavailable") if cents is None else "$0.00")
                            if cents is None:
                                expect(item).not_to_contain_text("$0")
                    if cents is None:
                        response = context.request.patch(base+f'/api/bills/{row["id"]}', data={"cancel_intent": True}, headers={"Origin": base})
                        assert response.ok
                        page.goto(base+"/#/recurring?view=cancel", wait_until="networkidle")
                        page.locator(f'[data-sheet="cancel-detail"][data-id="{row["id"]}"]').click()
                        expect(page.locator(".cancel-body")).to_contain_text("Amount unavailable")
                        expect(page.locator(".cancel-body")).not_to_contain_text("$0")
                        page.locator('#sheet-root .close').click()
                    assert context.request.delete(base+f'/api/bills/{row["id"]}', headers={"Origin": base}).ok
                assert context.request.get(base+"/api/accounts").json() == accounts, "trial tracking never moves bank money"
                assert not errors, errors
            finally:
                browser.close()


if __name__ == "__main__":
    run(str(Path(sys.argv[1]).resolve()), "--browser" in sys.argv)
