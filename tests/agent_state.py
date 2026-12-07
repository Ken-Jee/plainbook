from __future__ import annotations

import sqlite3
from pathlib import Path

STAMP = "2030-06-15T06:31:00+00:00"
NOTE = "synthetic owner note"


def _first_transaction(money_path) -> str:
    if money_path is None:
        return "txn_syn_owner_state"
    conn = sqlite3.connect(str(money_path))
    try:
        row = conn.execute("SELECT transaction_id FROM transactions ORDER BY date, transaction_id LIMIT 1").fetchone()
    finally:
        conn.close()
    return row[0] if row else "txn_syn_owner_state"


def seed_owner_state(hub, money_path=None) -> dict:
    conn = hub if hasattr(hub, "execute") else hub.hub
    tid = _first_transaction(money_path)
    conn.execute("INSERT OR IGNORE INTO txn_overrides(transaction_id, category, note, updated_at) VALUES(?,?,?,?)",
                 (tid, "groceries", NOTE, STAMP))
    found = conn.execute("SELECT id FROM rules WHERE pattern=? LIMIT 1", ("synthetic owner rule",)).fetchone()
    if found is None:
        conn.execute("INSERT INTO rules(pattern, field, category, created_at) VALUES(?,?,?,?)",
                     ("synthetic owner rule", "name", "groceries", STAMP))
    fee = conn.execute("SELECT id FROM receipts ORDER BY id LIMIT 1").fetchone()
    if fee is None:
        rid = conn.execute("INSERT INTO receipts(created_at, updated_at, status, source, store, purchased_at, total_cents, identity_key) "
                           "VALUES(?,?,?,?,?,?,?,?)",
                           (STAMP, STAMP, "linked", "camera", "Synthetic Store", "2030-06-14T10:00", 1234, "owner|state")).lastrowid
    else:
        rid = fee[0]
    conn.execute("INSERT OR IGNORE INTO receipt_links(receipt_id, transaction_id, state, category, created_at, updated_at) "
                 "VALUES(?,?,?,?,?,?)", (rid, tid, "linked", "groceries", STAMP, STAMP))
    return {"transaction_id": tid, "receipt_id": rid}
