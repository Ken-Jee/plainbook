from __future__ import annotations

import sqlite3
from collections import Counter

NOT_COUNTING = ("deleted", "duplicate")


def identity_key(store: str | None, store_number: str | None, txn: str | None, purchased_at: str | None, total: int | None,
                 item_count: int | None) -> tuple[str | None, str | None]:
    if not store or not purchased_at or total is None:
        return None, None
    minute = purchased_at[:16]
    if txn:
        return f"{store}|{store_number or ''}|txn:{txn}|{minute}|{total}", "txn"
    if item_count:
        return f"{store}|{store_number or ''}|{minute}|{total}|n{item_count}", "fallback"
    return None, None


def txn_alias(store: str, store_number: str | None, txn: str) -> str:
    return f"txn:{store}:{store_number or ''}:{txn}"


def _lines(conn: sqlite3.Connection, rid: int) -> Counter:
    return Counter((r[0], r[1]) for r in conn.execute("SELECT line_cents, discount_cents FROM receipt_items WHERE receipt_id=?", (rid,)))


def find_duplicate(conn: sqlite3.Connection, rid: int, key: str, kind: str, alias: str | None, store: str,
                   txn: str | None, purchased_at: str, total: int, lines: Counter) -> tuple[str | None, int | None]:
    def root(n: int) -> int:
        row = conn.execute("SELECT status, duplicate_of FROM receipts WHERE id=?", (n,)).fetchone()
        return row[1] if row and row[0] == "duplicate" and row[1] else n

    hits = [r[0] for r in conn.execute(
        f"SELECT id FROM receipts WHERE identity_key=? AND id != ? AND status NOT IN ({','.join('?' * len(NOT_COUNTING))}) ORDER BY id",
        (key, rid, *NOT_COUNTING))]
    if alias:
        hits += [r[0] for r in conn.execute(
            "SELECT a.receipt_id FROM receipt_aliases a JOIN receipts r ON r.id=a.receipt_id "
            f"WHERE a.alias=? AND a.receipt_id != ? AND r.status NOT IN ({','.join('?' * len(NOT_COUNTING))})",
            (alias, rid, *NOT_COUNTING))]
    hits = sorted(set(hits))
    if hits:
        first = hits[0]
        if kind == "txn":
            return "duplicate", root(first)
        same = [h for h in hits if _lines(conn, h) == lines]
        return ("duplicate", root(same[0])) if same and len(same) == len(hits) else ("asked", root(first))
    near = conn.execute(
        f"SELECT id FROM receipts WHERE id != ? AND store=? AND identity_key IS NOT NULL "
        f"AND ((substr(purchased_at,1,10)=? AND total_cents=?) OR (? IS NOT NULL AND txn_number=?)) "
        f"AND status NOT IN ({','.join('?' * len(NOT_COUNTING))}) ORDER BY id LIMIT 1",
        (rid, store, purchased_at[:10], total, txn, txn, *NOT_COUNTING)).fetchone()
    if near:
        return "asked", root(near[0])
    return None, None
