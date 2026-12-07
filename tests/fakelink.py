from __future__ import annotations

import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from moneyhub_oss.connections import link_dir, read_json, write_json


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class FakeHelper:
    def __init__(self, data_dir: Path, money_db: Path, step: float = 0.4, refuse_synthetic: bool = True):
        self.dir = link_dir(data_dir)
        self.money_db = Path(money_db)
        self.step = step
        self.stop = threading.Event()
        if refuse_synthetic:
            conn = sqlite3.connect(self.money_db)
            env = conn.execute("SELECT token_item FROM items LIMIT 1").fetchone()
            conn.close()
            if not env or "synthetic" not in env[0]:
                raise SystemExit("fakelink: refusing a money store that is not the synthetic fixture")

    def _state(self, rid: str, state: str, **kw) -> None:
        write_json(self.dir / "state.json", {"id": rid, "state": state, "updated_at": _now(), **kw})

    def once(self, timeout: float = 600) -> str | None:
        req = read_json(self.dir / "request.json")
        if not req:
            return None
        (self.dir / "request.json").unlink(missing_ok=True)
        rid = req["id"]
        if req["mode"] == "add_bank" and not req.get("cost_confirmed_at"):
            self._state(rid, "failed", error="a new bank needs your cost confirmation")
            return "failed"
        self._state(rid, "preparing", message="Preparing Plaid")
        time.sleep(self.step)
        expires = (datetime.now(timezone.utc) + timedelta(minutes=30)).replace(microsecond=0).isoformat()
        self._state(rid, "ready", link_token=f"link-fake-{secrets.token_hex(8)}", expires_at=expires,
                    message="Open Plaid to choose accounts" if req["mode"] != "add_bank" else "Open Plaid to pick your bank")
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.stop.is_set():
            ex = read_json(self.dir / "exit.json")
            if ex and ex.get("id") == rid:
                (self.dir / "exit.json").unlink(missing_ok=True)
                code = ex.get("error_code")
                self._state(rid, "failed" if code else "cancelled", error=code)
                return "failed" if code else "cancelled"
            res = read_json(self.dir / "result.json")
            if res and res.get("id") == rid:
                (self.dir / "result.json").unlink(missing_ok=True)
                return self._finish(rid, req["mode"])
            time.sleep(0.1)
        self._state(rid, "expired", error="the Plaid window closed; start again")
        return "expired"

    def _finish(self, rid: str, mode: str) -> str:
        self._state(rid, "exchanging" if mode == "add_bank" else "syncing", message="Saving the connection")
        time.sleep(self.step)
        self._state(rid, "syncing", message="Pulling your accounts")
        conn = sqlite3.connect(self.money_db)
        before = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        stamp = _now()
        n = before + 1
        if mode == "add_bank":
            item = f"item-fake-{secrets.token_hex(4)}"
            conn.execute("INSERT INTO items(item_id, env, token_item, institution_id, institution_name, last_sync_at, last_sync_ok, bank_last_success) "
                         "VALUES(?,?,?,?,?,?,?,?)", (item, "production", "plaid-access-token-synthetic-2", "ins_synthetic2", "Second Example Bank", stamp, 1, stamp))
        else:
            item = conn.execute("SELECT item_id FROM items LIMIT 1").fetchone()[0]
        acc = f"acct-fake-{secrets.token_hex(4)}"
        conn.execute("INSERT INTO accounts(account_id, item_id, name, official_name, type, subtype, updated_at) VALUES(?,?,?,?,?,?,?)",
                     (acc, item, f"Invented account {n}", None, "loan" if mode == "add_accounts" else "depository",
                      "auto" if mode == "add_accounts" else "checking", stamp))
        conn.execute("INSERT INTO balances(account_id, fetched_at, current_cents, available_cents, limit_cents, currency) VALUES(?,?,?,?,?,?)",
                     (acc, stamp, 123456, None, None, "USD"))
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        conn.close()
        time.sleep(self.step)
        self._state(rid, "done", message="Connected", result={"accounts_before": before, "accounts_after": after,
                                                             "new_accounts": after - before, "transactions_added": 0})
        return "done"

    def run(self) -> None:
        while not self.stop.is_set():
            if self.once() is None:
                time.sleep(0.3)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, daemon=True)
        t.start()
        return t


if __name__ == "__main__":
    import sys
    FakeHelper(Path(sys.argv[1]), Path(sys.argv[2])).run()
