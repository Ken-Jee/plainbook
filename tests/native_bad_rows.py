"""Rows a bank or file can get wrong must be left out and counted, not stop every page. Usage: native_bad_rows.py BINARY"""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

TOP = 2**63 - 1
BAD = [("0001-01-01", 500), ("0026-06-01", 500), ("1899-12-31", 500), ("2030-02-31", 500), ("", 500), ("soon", 500),
       ("2030-06-01", TOP), ("2030-06-02", TOP), ("2030-06-03", -TOP), ("2030-05-01", 10**13 + 1)]
PAGES = ("/api/home", "/api/accounts", "/api/transactions?limit=20", "/api/spend", "/api/recurring", "/api/subscriptions", "/api/plan",
         "/api/planner", "/api/insights", "/api/checks", "/api/reconcile", "/api/goals", "/api/folders", "/api/category/dining",
         "/api/category-bars", "/api/periods")


def run(binary):
    with tempfile.TemporaryDirectory(prefix="bad-rows-") as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env.update(MONEYHUB_DATA_DIR=str(root / "hub"), MONEYHUB_BANK_DB=str(root / "bank.sqlite"), MONEYHUB_NO_AUTH="1",
                   MONEYHUB_TODAY="2030-06-15", MONEYHUB_NOTIFIER="none", MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1] / "moneyhub_oss/static"))
        subprocess.run([binary, "fixture", env["MONEYHUB_BANK_DB"], "--as-of", "2030-06-15"], env=env, check=True, stdout=subprocess.DEVNULL)

        def pages():
            """Start a fresh server, read every page, stop it."""
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]

            def get(path):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=20) as response:
                        return response.status, json.load(response)
                except urllib.error.HTTPError as error:
                    return error.code, error.read().decode()[:200]

            with (root / "server.log").open("a") as log:
                proc = subprocess.Popen([binary, "serve", "--bind", "127.0.0.1", "--port", str(port)], env=env, stdout=log, stderr=log)
            try:
                for _ in range(200):
                    try:
                        get("/api/health")
                        break
                    except OSError:
                        time.sleep(.1)
                got = {p: get(p) for p in (*PAGES, "/api/meta")}
                if isinstance(got["/api/home"][1], dict):
                    got["/api/home"][1].pop("meta", None)
                # The planner's sync block counts every stored row, left out or not. It holds no money.
                if isinstance(got["/api/planner"][1], dict):
                    got["/api/planner"][1].pop("sync", None)
                return got
            finally:
                proc.terminate()
                proc.wait(20)

        before = pages()
        assert before["/api/meta"][1].get("unusable_count", 0) == 0
        with sqlite3.connect(env["MONEYHUB_BANK_DB"]) as db:
            aid, iid = db.execute("SELECT account_id,item_id FROM accounts WHERE account_id='acc_chk_synthetic'").fetchone()
            for i, (day, cents) in enumerate(BAD):
                db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,pending,updated_at) "
                           "VALUES(?,?,?,?,?,'USD','Bad row',0,'2030-06-15T06:31:00+00:00')", (f"bad-{i}", aid, iid, day, cents))
        after = pages()
        failed = {p: r for p, r in after.items() if r[0] != 200}
        assert not failed, f"bad rows broke {failed}"
        changed = [p for p in PAGES if after[p] != before[p]]
        assert not changed, f"bad rows changed the money on {changed}"
        assert after["/api/meta"][1]["unusable_count"] == len(BAD)

        # A balance too large to add up is shown as unavailable; every other account still counts.
        with sqlite3.connect(env["MONEYHUB_BANK_DB"]) as db:
            for i, (kind, cents) in enumerate([("depository", TOP), ("investment", TOP), ("credit", -TOP), ("loan", TOP)]):
                db.execute("INSERT INTO accounts(account_id,item_id,name,type,updated_at) VALUES(?,?,'Huge',?,'2030-06-15')", (f"huge-{i}", iid, kind))
                db.execute("INSERT INTO balances VALUES(?,'2030-06-15T06:31:00+00:00',?,?,?,'USD')", (f"huge-{i}", cents, cents, cents))
        huge = pages()
        failed = {p: r for p, r in huge.items() if r[0] != 200}
        assert not failed, f"huge balances broke {failed}"
        was, now = before["/api/accounts"][1]["net_worth"], huge["/api/accounts"][1]["net_worth"]
        assert now["total_cents"] == was["total_cents"], (was, now)
        assert {e["account_id"]: e["reasons"] for e in now["exclusions"]} == {f"huge-{i}": ["balance_unavailable"] for i in range(4)}, now
    print("bad rows: PASS")


if __name__ == "__main__":
    run(sys.argv[1])
