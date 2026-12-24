from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from pathlib import Path


# The largest amount or balance shown: $100 billion. Bigger ones are bank or file mistakes.
MAX_CENTS = 10_000_000_000_000
# Transactions with a real date and a believable amount. One bad row must not stop every page, so
# readers leave the others out and `unusable_count` counts them.
USABLE = f"(amount_cents BETWEEN -{MAX_CENTS} AND {MAX_CENTS} AND date>='1900-01-01' AND date(date) IS date)"


def _blank_huge(row: dict) -> dict:
    for key in ("current_cents", "available_cents", "limit_cents"):
        if abs(row[key] or 0) > MAX_CENTS:
            row[key] = None
    return row


SYNC_ONLY = {("items", "token_item"), ("source_settings", "secret"), ("key_copies", "blob")}


def _ro_authorizer(action, table, column, *_):
    if action == sqlite3.SQLITE_READ and (table, column) in SYNC_ONLY:
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def mend(path: Path) -> None:
    """A program stopped in the middle of a bank write leaves a journal beside the file, and SQLite then refuses every
    read-only reader until something that may write undoes the half write. This undoes it, and nothing else: only when
    that journal is what stops a reader, never waiting for a running import, which holds the locks SQLite checks."""
    if not Path(f"{Path(path).resolve()}-journal").exists():
        return

    def look(mode: str) -> None:
        with closing(sqlite3.connect(f"file:{path}?mode={mode}", uri=True, timeout=0)) as conn:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    try:
        look("ro")
    except sqlite3.Error as stopped:
        if getattr(stopped, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
            return
        try:
            look("rw")
        except sqlite3.Error as e:
            sys.stderr.write(f"bank data: a bank write was cut off and could not be undone yet ({e})\n")


def connect_ro(path: Path) -> sqlite3.Connection:
    mend(path)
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

    def balance_order(self) -> str:
        # Read-only clients may open an old bank before its first import.
        if self._has_col("balances", "observed_at"):
            return "observed_at DESC, fetched_at DESC"
        return "fetched_at DESC"

    def currency_exclusions(self) -> set[str]:
        # An older import may have labeled a foreign balance USD.
        return {r[0] for r in self.conn.execute(
            "SELECT account_id FROM balances WHERE currency IS NOT 'USD' "
            "UNION SELECT account_id FROM transactions WHERE currency IS NOT 'USD'")}

    def accounts(self) -> list[dict]:
        mask = "a.mask" if self._has_col("accounts", "mask") else "NULL AS mask"
        sql = f"""SELECT a.account_id, a.item_id, i.env, i.institution_id, a.name, a.official_name, a.type, a.subtype, a.updated_at, {mask},
                        b.current_cents, b.available_cents, b.limit_cents, b.currency, b.fetched_at
                 FROM accounts a
                 LEFT JOIN items i ON i.item_id = a.item_id
                 LEFT JOIN balances b ON b.account_id = a.account_id
                   AND b.fetched_at = (SELECT fetched_at FROM balances WHERE account_id = a.account_id ORDER BY {self.balance_order()} LIMIT 1)
                 ORDER BY a.type, a.subtype, a.name"""
        accounts = [_blank_huge(dict(r)) for r in self.conn.execute(sql)]
        excluded = self.currency_exclusions()
        for account in accounts:
            if account["account_id"] in excluded:
                account.update(currency_excluded=True, current_cents=None, available_cents=None, limit_cents=None)
            # SimpleFIN and bank files send money owed as a negative number, and some banks as a positive one. Plaid's sign is defined.
            if account.pop("env") in ("simplefin", "file") and account["type"] in ("credit", "loan"):
                account["owed_unsigned"] = True
                if account["current_cents"] is not None:
                    account["current_cents"] = abs(account["current_cents"])
        return accounts

    def balance_history(self, account_id: str) -> list[dict]:
        snapshot = "COALESCE(observed_at, fetched_at)" if self._has_col("balances", "observed_at") else "fetched_at"
        return [_blank_huge(dict(r)) for r in self.conn.execute(
            f"SELECT {snapshot} AS fetched_at, current_cents, available_cents, limit_cents FROM balances "
            "WHERE account_id=? ORDER BY fetched_at, balances.fetched_at",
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
                 FROM transactions WHERE {USABLE}"""
        args: tuple = ()
        if since:
            sql += " AND date >= ?"
            args = (since,)
        sql += " ORDER BY date DESC, transaction_id"
        return [dict(r) for r in self.conn.execute(sql, args)]

    def failing_banks(self) -> list[str]:
        """Banks whose own last sync failed. `last_sync_ok` tells only about the bank that synced last."""
        return [r[0] for r in self.conn.execute(
            "SELECT coalesce(institution_name, 'Your bank') AS name FROM items "
            "WHERE last_sync_ok=0 OR item_error_code IS NOT NULL ORDER BY name")]

    def unusable_count(self) -> int:
        return self.conn.execute(f"SELECT count(*) FROM transactions WHERE NOT {USABLE}").fetchone()[0]

    def transaction_ids(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT transaction_id FROM transactions")}

    def sync_status(self) -> dict:
        item = self.conn.execute(
            "SELECT institution_name, last_sync_at, last_sync_ok, last_error_code, item_error_code, bank_last_success "
            "FROM items ORDER BY last_sync_at DESC LIMIT 1").fetchone()
        last_ok = self.conn.execute("SELECT MAX(finished_at) FROM sync_runs WHERE ok=1").fetchone()[0]
        counts = self.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        # The bank synced last can be fine while another one needs a sign-in.
        problem = self.conn.execute(
            "SELECT coalesce(item_error_code, last_error_code) FROM items "
            "WHERE item_error_code IS NOT NULL OR last_sync_ok=0 ORDER BY last_sync_at DESC LIMIT 1").fetchone()
        return {
            "institution": item["institution_name"] if item else None,
            "last_sync_at": item["last_sync_at"] if item else None,
            "last_sync_ok": bool(item["last_sync_ok"]) if item and item["last_sync_ok"] is not None else None,
            "last_ok_at": last_ok,
            "error_code": (item["last_error_code"] or item["item_error_code"] or (problem and problem[0])) if item else None,
            "transactions": counts,
        }
