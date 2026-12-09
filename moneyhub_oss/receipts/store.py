from __future__ import annotations

import sqlite3
from pathlib import Path

from .. import hubdb

EXPECTED_VERSION = max(v for v, _, _ in hubdb.MIGRATIONS)

STATUSES = ("received", "decoded", "needs_look", "duplicate", "linked", "pending_hint", "asked", "unmatched", "deleted")
SOURCES = ("camera", "token", "mail", "csv", "order")
LINK_STATES = ("linked", "pending_hint", "asked", "rejected")
ITEM_RULE_SCOPES = ("upc", "store_name", "name")

INBOX = "receipts-inbox"
PHOTOS = "receipts"
MARKER = "receipts-request"


class StoreMismatch(SystemExit):
    pass


def inbox_dir(data_dir: Path) -> Path:
    return Path(data_dir) / INBOX


def photos_dir(data_dir: Path) -> Path:
    return Path(data_dir) / PHOTOS


def schema_version(conn: sqlite3.Connection) -> int | None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone():
        return None
    return conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]


def add_receipt(conn: sqlite3.Connection, *, source: str, status: str, store: str | None = None,
                store_number: str | None = None, txn_number: str | None = None, purchased_at: str | None = None,
                subtotal_cents: int | None = None, tax_cents: int | None = None, total_cents: int | None = None,
                item_count: int | None = None, identity_key: str | None = None, checks: str | None = None,
                engine: str | None = None, session_id: str | None = None, decoded_at: str | None = None,
                items=(), stamp: str | None = None) -> int:
    stamp = stamp or hubdb.now()
    rid = conn.execute(
        "INSERT INTO receipts(created_at, updated_at, status, source, session_id, store, store_number, txn_number, "
        "purchased_at, subtotal_cents, tax_cents, total_cents, item_count, identity_key, decoded_at, engine, checks) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (stamp, stamp, status, source, session_id, store, store_number, txn_number, purchased_at, subtotal_cents,
         tax_cents, total_cents, item_count, identity_key, decoded_at, engine, checks)).lastrowid
    for line, item in enumerate(items, 1):
        conn.execute(
            "INSERT INTO receipt_items(receipt_id, line, raw_text, description, qty, unit_cents, line_cents, "
            "discount_cents, tax_cents, category, cat_source, confidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, line, item.get("raw_text"), item.get("description"), item.get("qty"), item.get("unit_cents"),
             item.get("line_cents"), item.get("discount_cents") or 0, item.get("tax_cents") or 0,
             item.get("category"), item.get("cat_source"), item.get("confidence")))
    return rid


def open_store(path: Path, expected: int = EXPECTED_VERSION) -> sqlite3.Connection:
    path = Path(path)
    if not path.is_file():
        raise StoreMismatch(f"moneyhub app store not found at {path}: start the server or run `python3 -m moneyhub_oss migrate` first")
    conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        have = schema_version(conn)
    except BaseException:
        conn.close()
        raise
    if have != expected:
        conn.close()
        hint = ("run `python3 -m moneyhub_oss migrate` (the deploy backs the store up first)" if (have or 0) < expected
                else "this worker is older than the store; deploy the matching checkout")
        raise StoreMismatch(f"Plainbook app store is at schema v{have}, this worker needs v{expected}: {hint}")
    return conn
