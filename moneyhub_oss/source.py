from __future__ import annotations

import sqlite3
from pathlib import Path


SYNC_ONLY = {("items", "token_item"), ("source_settings", "secret"), ("key_copies", "blob")}


def _ro_authorizer(action, table, column, *_):
    if action == sqlite3.SQLITE_READ and (table, column) in SYNC_ONLY:
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect_ro(path: Path) -> sqlite3.Connection:
    if Path(path).exists():
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    else:
        from .sources.store import ensure_schema
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        ensure_schema(conn)
    conn.row_factory = sqlite3.Row
    conn.set_authorizer(_ro_authorizer)
    return conn


class MoneySource:

    def __init__(self, path: Path):
        self.path = Path(path)
        self.ino = self.path.stat().st_ino if self.path.exists() else 0
        self.conn = connect_ro(self.path)

    def close(self) -> None:
        self.conn.close()

    def _has_col(self, table: str, col: str) -> bool:
        return col in [d[0] for d in self.conn.execute(f"SELECT * FROM {table} LIMIT 0").description]

    def accounts(self) -> list[dict]:
        mask = "a.mask" if self._has_col("accounts", "mask") else "NULL AS mask"
        sql = f"""SELECT a.account_id, a.item_id, i.institution_id, a.name, a.official_name, a.type, a.subtype, a.updated_at, {mask},
                        b.current_cents, b.available_cents, b.limit_cents, b.currency, b.fetched_at
                 FROM accounts a
                 LEFT JOIN items i ON i.item_id = a.item_id
                 LEFT JOIN balances b ON b.account_id = a.account_id
                   AND b.fetched_at = (SELECT MAX(fetched_at) FROM balances WHERE account_id = a.account_id)
                 ORDER BY a.type, a.subtype, a.name"""
        return [dict(r) for r in self.conn.execute(sql)]

    def balance_history(self, account_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT fetched_at, current_cents, available_cents, limit_cents FROM balances WHERE account_id=? ORDER BY fetched_at",
            (account_id,))]

    def items(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT item_id, env, institution_id, institution_name, last_sync_at, last_sync_ok, last_error_code, "
            "item_error_code, bank_last_success FROM items ORDER BY institution_name, item_id")]

    def transactions(self, since: str | None = None) -> list[dict]:
        logo = ", ".join(c if self._has_col("transactions", c) else f"NULL AS {c}" for c in ("logo_url", "website"))
        sql = f"""SELECT transaction_id, account_id, date, authorized_date, -amount_cents AS amount_cents, currency,
                        name, merchant_name, pending, pending_transaction_id, category_primary, category_detailed,
                        payment_channel, updated_at, {logo}
                 FROM transactions"""
        args: tuple = ()
        if since:
            sql += " WHERE date >= ?"
            args = (since,)
        sql += " ORDER BY date DESC, transaction_id"
        return [dict(r) for r in self.conn.execute(sql, args)]

    def transaction_ids(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT transaction_id FROM transactions")}

    def sync_status(self) -> dict:
        item = self.conn.execute(
            "SELECT institution_name, last_sync_at, last_sync_ok, last_error_code, item_error_code, bank_last_success "
            "FROM items ORDER BY last_sync_at DESC LIMIT 1").fetchone()
        last_ok = self.conn.execute("SELECT MAX(finished_at) FROM sync_runs WHERE ok=1").fetchone()[0]
        counts = self.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        return {
            "institution": item["institution_name"] if item else None,
            "last_sync_at": item["last_sync_at"] if item else None,
            "last_sync_ok": bool(item["last_sync_ok"]) if item and item["last_sync_ok"] is not None else None,
            "last_ok_at": last_ok,
            "error_code": (item["last_error_code"] or item["item_error_code"]) if item else None,
            "transactions": counts,
        }
