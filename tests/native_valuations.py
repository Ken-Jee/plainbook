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


def run(binary):
    with tempfile.TemporaryDirectory(prefix="valuation-") as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env.update(MONEYHUB_DATA_DIR=str(root / "hub"), MONEYHUB_BANK_DB=str(root / "bank.sqlite"),
                   MONEYHUB_NO_AUTH="1", MONEYHUB_TODAY="2030-06-15", MONEYHUB_NOTIFIER="none",
                   MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1] / "moneyhub_oss/static"))
        subprocess.run([binary, "fixture", str(root / "bank.sqlite"), "--as-of", "2030-06-15"], env=env, check=True, stdout=subprocess.DEVNULL)
        with sqlite3.connect(root / "bank.sqlite") as db:
            db.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at) SELECT 'synthetic-untyped',item_id,'Synthetic untyped',NULL,NULL,'2030-06-15T12:00:00Z' FROM accounts LIMIT 1")
            db.execute("INSERT INTO balances(account_id,fetched_at,current_cents,available_cents,currency) VALUES('synthetic-untyped','2030-06-15T12:00:00Z',12345,12000,'USD')")
            db.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at) SELECT 'synthetic-null',item_id,'Synthetic missing balance','depository','savings','2030-06-15T12:00:00Z' FROM accounts LIMIT 1")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        def request(method, path, body=None, status=200):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                         method=method, headers={"Content-Type": "application/json", "Origin": base})
            try:
                with urllib.request.urlopen(req) as response:
                    assert response.status == status, response.status
                    return json.load(response)
            except urllib.error.HTTPError as error:
                assert error.code == status, (error.code, error.read())

        def start():
            nonlocal port, base
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            with (root / "server.log").open("w") as log:
                proc = subprocess.Popen([binary, "serve", "--bind", "127.0.0.1", "--port", str(port)], env=env, stdout=log, stderr=log)
            for _ in range(100):
                try:
                    request("GET", "/api/accounts")
                    return proc
                except (OSError, AssertionError):
                    if proc.poll() is not None:
                        raise RuntimeError(f"server exited {proc.returncode}: {(root / 'server.log').read_text()}")
                    time.sleep(.1)
            proc.terminate()
            proc.wait()
            raise RuntimeError("synthetic server did not start")

        proc = start()
        try:
            initial = request("GET", "/api/accounts")
            baseline = initial["net_worth"]["total_cents"]
            credit = next(a for a in initial["accounts"] if a["type"] == "credit")
            cash = next(a for a in initial["accounts"] if a["type"] == "depository")
            asset = dict(name="Synthetic car", category="Vehicle", balance_cents=1200000, balance_as_of="2030-06-01")
            aid = request("POST", "/api/manual-assets", asset, 201)["id"]
            debt = dict(name=credit["name"], category="Debt", balance_cents=100000, balance_as_of="2030-06-02")
            did = request("POST", "/api/manual-debts", debt, 201)["id"]
            assert request("GET", "/api/home")["net_worth"]["total_cents"] == baseline + 1100000
            for bad in [-1, 1.5, "123", True, 10000000000001]:
                request("POST", "/api/manual-assets", dict(asset, balance_cents=bad), 400)
            for bad in ["2030-02-30", "2030-06-16", "June 1"]:
                request("POST", "/api/manual-assets", dict(asset, balance_as_of=bad), 400)
            for bad in [cash["account_id"], "nonexistent"]:
                request("PUT", f"/api/manual-debts/{did}", dict(debt, linked_account_id=bad), 400)
            linked = dict(debt, linked_account_id=credit["account_id"])
            request("PUT", f"/api/manual-debts/{did}", linked)
            request("POST", "/api/manual-debts", linked, 409)
            d = request("GET", "/api/accounts")
            assert d["net_worth"]["total_cents"] == baseline + 1200000
            assert d["manual_debts"][0]["source"] == "linked_account"
            assert d["manual_debts"][0]["counted"] is False
            assert d["manual_debts"][0]["counted_cents"] == credit["current_cents"]
            request("PUT", f"/api/manual-assets/{aid}", dict(asset, balance_cents=1300000, balance_as_of="2030-06-10"))
            request("PUT", f"/api/manual-assets/{aid}", dict(asset, balance_cents=900000, balance_as_of="2030-05-01"))
            d = request("GET", "/api/accounts")
            assert d["manual_assets"][0]["balance_cents"] == 1300000
            assert len(d["manual_history"]) == 4
            saved = request("POST", "/api/valuations/snapshots", {}, 201)
            assert saved["net_worth"]["total_cents"] == baseline + 1300000
            h = request("GET", "/api/home")
            assert h["net_worth"]["total_cents"] == baseline + 1300000
            assert all(p["partial"] and p["provenance"] == "transaction_reconstruction" for p in h["net_worth_history"][:-1])
            assert request("GET", "/api/accounts")["net_worth_history"] == h["net_worth_history"]
            request("DELETE", f"/api/manual-assets/{aid}")
            request("DELETE", f"/api/manual-assets/{aid}", status=404)
            request("PUT", "/api/manual-assets/99999", asset, 404)
            request("PUT", f"/api/manual-debts/{did}", debt)
            assert request("GET", "/api/accounts")["net_worth"]["total_cents"] == baseline - 100000
            proc.terminate()
            proc.wait(timeout=10)
            proc = start()
            d = request("GET", "/api/accounts")
            assert d["net_worth"]["total_cents"] == baseline - 100000
            assert d["valuation_snapshots"][0]["valuation"] == saved
            assert d["valuation_snapshots"][0]["provenance"] == "saved_valuation"
            assert d["valuation_snapshots"][0]["date"] == "2030-06-15"
            request("DELETE", f"/api/manual-debts/{did}")
            assert request("GET", "/api/accounts")["net_worth"]["total_cents"] == baseline
            endpoint = "/api/account-classifications/synthetic-untyped"
            for body in [{}, {"type":"asset"}, {"type":"credit","subtype":"checking"}, {"type":True}, {"type":"loan","subtype":123}]:
                request("PUT", endpoint, body, 400)
            request("PUT", "/api/account-classifications/missing", {"type":"unknown"}, 404)
            for ty, subtype, delta in [("depository","checking",12345),("investment","brokerage",12345),("credit","credit card",-12345),("loan","personal",-12345),("unknown","",0)]:
                request("PUT", endpoint, {"type":ty,"subtype":subtype})
                d = request("GET", "/api/accounts")
                a = next(a for a in d["accounts"] if a["account_id"] == "synthetic-untyped")
                assert a["source_type"] is None and a["classification_source"] == "user_override"
                assert a["type"] == ty and a["subtype"] == subtype
                assert d["net_worth"]["total_cents"] == baseline + delta
                h = request("GET", "/api/home")
                assert h["net_worth"] == d["net_worth"]
                assert not h["net_worth"]["complete"]
                assert any(e["account_id"] == "synthetic-null" and e["reasons"] == ["balance_unavailable"] for e in h["net_worth"]["exclusions"])
                if ty == "depository":
                    assert any(a["account_id"] == "synthetic-untyped" for a in h["balance"]["accounts"])
                    assert h["safe"]["available_cents"] == h["balance"]["available_cents"]
                if ty in ("credit", "loan"):
                    item = request("POST", "/api/manual-debts", dict(debt, linked_account_id="synthetic-untyped"), 201)
                    linked_row = next(d for d in request("GET", "/api/accounts")["manual_debts"] if d["id"] == item["id"])
                    assert linked_row["counted"] is False
                    assert request("GET", "/api/home")["net_worth"]["total_cents"] == baseline + delta
                    request("DELETE", f'/api/manual-debts/{item["id"]}')
            proc.terminate(); proc.wait(timeout=10); proc = start()
            assert next(a for a in request("GET", "/api/accounts")["accounts"] if a["account_id"] == "synthetic-untyped")["classification_source"] == "user_override"
            request("PUT", endpoint, {"type":None})
            assert next(a for a in request("GET", "/api/accounts")["accounts"] if a["account_id"] == "synthetic-untyped")["type"] is None
            print("PASS: native HTTP manual CRUD, validation, identity/deduplication, dated history, snapshots and restart persistence")
            if len(sys.argv) > 2:
                from native_valuations_ui import check
                earlier = json.loads(json.dumps(saved))
                earlier["net_worth"]["total_cents"] = request("GET", "/api/accounts")["net_worth"]["total_cents"] - 50000
                with sqlite3.connect(root / "hub" / "hub.sqlite") as db:
                    db.execute("INSERT INTO valuation_snapshots(recorded_at,date,valuation) VALUES('2030-06-01T12:00:00Z','2030-06-01',?)", [json.dumps(earlier)])
                check(base, Path(sys.argv[2]))
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    run(str(Path(sys.argv[1]).resolve()))
