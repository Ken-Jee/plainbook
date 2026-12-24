
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import plaidconfig as config, redact

DB_NAME = "bank.sqlite"
FAILED_KEEP_SECONDS = 7 * 86400
SYNC_GAP = 4 * 3600
# SimpleFIN allows this many requests in 24 hours.
DAY_REQUESTS = 24
# A clock set back by less than this can still count the last 24 hours well enough.
CLOCK_SLACK = 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  item_id TEXT PRIMARY KEY, env TEXT NOT NULL, token_item TEXT NOT NULL,
  institution_id TEXT, institution_name TEXT, cursor TEXT,
  last_sync_at TEXT, last_sync_ok INTEGER, last_error_code TEXT,
  item_error_code TEXT, bank_last_success TEXT, bank_last_failure TEXT);
CREATE TABLE IF NOT EXISTS accounts(
  account_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, name TEXT, official_name TEXT,
  type TEXT, subtype TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS balances(
  account_id TEXT NOT NULL, fetched_at TEXT NOT NULL, current_cents INTEGER,
  available_cents INTEGER, limit_cents INTEGER, currency TEXT,
  PRIMARY KEY(account_id, fetched_at));
CREATE TABLE IF NOT EXISTS transactions(
  transaction_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, item_id TEXT NOT NULL,
  date TEXT NOT NULL, authorized_date TEXT, amount_cents INTEGER NOT NULL, currency TEXT,
  name TEXT, merchant_name TEXT, pending INTEGER NOT NULL, pending_transaction_id TEXT,
  category_primary TEXT, category_detailed TEXT, payment_channel TEXT,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS transactions_account_date ON transactions(account_id, date);
CREATE TABLE IF NOT EXISTS sync_runs(
  id INTEGER PRIMARY KEY, item_id TEXT, started_at TEXT, finished_at TEXT, ok INTEGER,
  added INTEGER, modified INTEGER, removed INTEGER, error_code TEXT);
CREATE TABLE IF NOT EXISTS source_settings(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, secret TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS simplefin_requests(id INTEGER PRIMARY KEY, at INTEGER NOT NULL, sent INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS simplefin_holds(
  transaction_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, date TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  name TEXT, went TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS key_copies(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, blob TEXT NOT NULL, created_at TEXT NOT NULL);
"""

TXN_COLS = ("transaction_id", "account_id", "item_id", "date", "authorized_date", "amount_cents",
            "currency", "name", "merchant_name", "pending", "pending_transaction_id",
            "category_primary", "category_detailed", "payment_channel", "logo_url", "website")


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def cents(value) -> int | None:
    return None if value is None else int(round(float(value) * 100))


def _mask(value) -> str | None:
    return value if isinstance(value, str) and 1 <= len(value) <= 4 and value.isalnum() else None


def secure_dir(path: Path) -> Path:
    config.check_safe_dir(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    if "observed_at" not in {r[1] for r in db.execute("PRAGMA table_info(balances)")}:
        # Only imports from before statement dates were saved get a fallback.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE balances ADD COLUMN observed_at TEXT")
            db.execute("""UPDATE balances SET observed_at=date(fetched_at)
                          WHERE current_cents IS NOT NULL AND account_id IN
                            (SELECT account_id FROM accounts JOIN items USING(item_id) WHERE env='file')""")
    cols = [r[1] for r in db.execute("PRAGMA table_info(accounts)")]
    # listed_from and listed_to: the days an account has listed its transactions for, without a gap.
    for col in ("mask", "listed_from", "listed_to"):
        if col not in cols:
            db.execute(f"ALTER TABLE accounts ADD COLUMN {col} TEXT")
    cols = [r[1] for r in db.execute("PRAGMA table_info(transactions)")]
    for col in ("logo_url", "website"):
        if col not in cols:
            db.execute(f"ALTER TABLE transactions ADD COLUMN {col} TEXT")


class Store:
    def __init__(self, data_dir: Path, name: str = DB_NAME):
        os.umask(0o077)
        self.dir = secure_dir(Path(data_dir))
        self.path = self.dir / name
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        ensure_schema(self.db)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        # File imports group the item, account, balance and all rows in one transaction.
        if self.db.in_transaction:
            yield
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def upsert_item(self, item_id: str, env: str, token_item: str, institution_id: str | None,
                    institution_name: str | None, item_error: str | None,
                    bank_success: str | None, bank_failure: str | None) -> None:
        self.db.execute(
            """INSERT INTO items(item_id, env, token_item, institution_id, institution_name,
                   item_error_code, bank_last_success, bank_last_failure)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(item_id) DO UPDATE SET env=excluded.env, token_item=excluded.token_item,
                   institution_id=excluded.institution_id,
                   institution_name=COALESCE(excluded.institution_name, items.institution_name),
                   item_error_code=excluded.item_error_code,
                   bank_last_success=excluded.bank_last_success,
                   bank_last_failure=excluded.bank_last_failure""",
            (item_id, env, token_item, institution_id, institution_name, item_error,
             bank_success, bank_failure))

    def upsert_accounts(self, item_id: str, accounts: list[dict], fetched_at: str) -> None:
        with self.transaction():
            for a in accounts:
                self.db.execute(
                    """INSERT INTO accounts(account_id, item_id, name, official_name, type, subtype, updated_at, mask)
                       VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(account_id) DO UPDATE SET name=excluded.name,
                           official_name=excluded.official_name, type=excluded.type,
                           subtype=excluded.subtype, updated_at=excluded.updated_at, mask=excluded.mask""",
                    (a["account_id"], item_id, a.get("name"), a.get("official_name"),
                     a.get("type"), a.get("subtype"), fetched_at, _mask(a.get("mask"))))
                b = a.get("balances") or {}
                # A file with no ledger balance adds no observation.
                if "observed_at" in b and b.get("current") is None:
                    continue
                self.db.execute(
                    """INSERT OR REPLACE INTO balances(account_id,fetched_at,current_cents,available_cents,
                       limit_cents,currency,observed_at) VALUES(?,?,?,?,?,?,?)""",
                    (a["account_id"], fetched_at, cents(b.get("current")), cents(b.get("available")),
                     cents(b.get("limit")), b.get("iso_currency_code") or b.get("unofficial_currency_code"),
                     b.get("observed_at")))

    def cursor(self, item_id: str) -> str | None:
        row = self.db.execute("SELECT cursor FROM items WHERE item_id=?", (item_id,)).fetchone()
        return row[0] if row else None

    def requests_today(self, at: int) -> tuple[int, bool]:
        """How many requests SimpleFIN got in the last 24 hours, at `at` seconds, and whether the clock can say so.

        It can when it never stepped back since the 24th request before this one. Else no step counts for more than
        the four hours between two syncs, and a step back takes as much away. There is still room for one request
        when all the others are a day away, before or after: a clock that jumps must not stop every sync.
        """
        rows = self.db.execute("SELECT at, sent FROM simplefin_requests ORDER BY id DESC").fetchall()
        times, sent = [at], []
        for when, was_sent in rows:
            times.append(when)
            if was_sent:
                sent.append(when)
                if len(sent) == DAY_REQUESTS:
                    break
        if all(newer - older >= -CLOCK_SLACK for newer, older in zip(times, times[1:])):
            return sum(at - when < 86400 for when in sent), True
        count = total = age = 0
        now = at
        for when, was_sent in rows:
            age, now = max(-SYNC_GAP, age + max(-SYNC_GAP, min(SYNC_GAP, now - when))), when
            total += was_sent
            if age < 86400:
                # Nothing newer than this one can be older than a day, whatever its own clock said.
                count = total
        if all(abs(at - when) >= 86400 for when in sent):
            count = min(count, DAY_REQUESTS - 1)
        return count, False

    def count_request(self, at: int, sent: bool = True) -> None:
        """Written down before the request leaves, so a crash can't forget it. A sync that may not ask is
        written down too: only the steps between them show that time goes by."""
        with self.transaction():
            self.db.execute("INSERT INTO simplefin_requests(at, sent) VALUES(?,?)", (at, int(sent)))
            self.db.execute("DELETE FROM simplefin_requests WHERE id <= (SELECT max(id) FROM simplefin_requests) - 1000")

    def forget_request(self) -> None:
        """The last request never left this computer."""
        self.db.execute("UPDATE simplefin_requests SET sent=0 WHERE id=(SELECT max(id) FROM simplefin_requests)")

    def remember_holds(self, went: list[dict], back: list[str], oldest: str) -> None:
        """Holds the bank no longer lists, kept apart so that a charge that comes later can still be matched to one."""
        self.db.executemany("INSERT OR REPLACE INTO simplefin_holds VALUES(:transaction_id,:account_id,:date,:amount_cents,:name,:went)", went)
        self.db.executemany("DELETE FROM simplefin_holds WHERE transaction_id=?", [(ident,) for ident in back])
        self.db.execute("DELETE FROM simplefin_holds WHERE date<?", (oldest,))

    def reset_cursor(self, item_id: str) -> None:
        self.db.execute("UPDATE items SET cursor=NULL WHERE item_id=?", (item_id,))

    def apply_sync(self, item_id: str, added: list[dict], modified: list[dict],
                   removed: list[str], cursor: str | None, replace: bool) -> dict:
        stamp = now()
        counts = {"added": 0, "modified": 0, "removed": 0}
        placeholders = ",".join("?" * (len(TXN_COLS) + 1))
        differs = [f"transactions.{c} IS NOT excluded.{c}" for c in TXN_COLS[1:]]
        changed = " OR ".join(differs)
        # A day of purchase that was not known before does not make an old charge new.
        news = " OR ".join(d for d in differs if "authorized_date" not in d) + " OR transactions.authorized_date IS NOT NULL"
        updates = ", ".join(f"{c}=excluded.{c}" for c in TXN_COLS[1:]) + f", updated_at=CASE WHEN {news} THEN excluded.updated_at ELSE transactions.updated_at END"
        with self.transaction():
            for kind, rows in (("added", added), ("modified", modified)):
                for t in rows:
                    cur = self.db.execute(
                        f"""INSERT INTO transactions({','.join(TXN_COLS)}, updated_at) VALUES({placeholders})
                            ON CONFLICT(transaction_id) DO UPDATE SET {updates} WHERE {changed}""",
                        tuple(t[c] for c in TXN_COLS) + (stamp,))
                    counts[kind] += cur.rowcount
            for txn_id in removed:
                counts["removed"] += self.db.execute(
                    "DELETE FROM transactions WHERE transaction_id=? AND item_id=?",
                    (txn_id, item_id)).rowcount
            # Without a cursor the bank has not sent its history yet.
            if replace and cursor:
                keep = {t["transaction_id"] for t in added} | {t["transaction_id"] for t in modified}
                for (txn_id,) in self.db.execute(
                        "SELECT transaction_id FROM transactions WHERE item_id=?", (item_id,)).fetchall():
                    if txn_id not in keep:
                        self.db.execute("DELETE FROM transactions WHERE transaction_id=?", (txn_id,))
                        counts["removed"] += 1
            self.db.execute("UPDATE items SET cursor=? WHERE item_id=?", (cursor or None, item_id))
        return counts

    def record_run(self, item_id: str, started: str, ok: bool, counts: dict | None,
                   error_code: str | None) -> None:
        counts = counts or {}
        finished = now()
        self.db.execute(
            "INSERT INTO sync_runs(item_id, started_at, finished_at, ok, added, modified, removed, error_code)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (item_id, started, finished, int(ok), counts.get("added"), counts.get("modified"),
             counts.get("removed"), error_code))
        self.db.execute(
            "UPDATE items SET last_sync_at=?, last_sync_ok=?, last_error_code=? WHERE item_id=?",
            (finished, int(ok), error_code, item_id))

    def save_failure(self, endpoint: str, status: int, info: dict) -> Path:
        fdir = secure_dir(self.dir / "failed")
        self.prune_failures()
        name = f"{time.strftime('%Y%m%dT%H%M%S')}-{endpoint.strip('/').replace('/', '_')}.json"
        path = fdir / name
        body = redact.text(json.dumps({"endpoint": endpoint, "status": status, **info}, sort_keys=True))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(body + "\n")
        return path

    def prune_failures(self, now_ts: float | None = None) -> int:
        fdir = self.dir / "failed"
        if not fdir.is_dir():
            return 0
        cutoff = (now_ts or time.time()) - FAILED_KEEP_SECONDS
        gone = 0
        for p in fdir.iterdir():
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                gone += 1
        return gone

    def counts(self) -> dict[str, int]:
        return {"accounts": self.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
                "transactions": self.db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]}

    def institution_ids(self, env: str) -> set[str]:
        return {r[0] for r in self.db.execute(
            "SELECT institution_id FROM items WHERE env=? AND institution_id IS NOT NULL", (env,))}

    def env_counts(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT env, COUNT(*) FROM items GROUP BY env").fetchall())

    def purge_env(self, env: str) -> dict:
        counts = {}
        with self.db:
            self.db.execute("BEGIN")
            ids = "SELECT item_id FROM items WHERE env=?"
            accts = f"SELECT account_id FROM accounts WHERE item_id IN ({ids})"
            for table, where in (("balances", f"account_id IN ({accts})"),
                                 ("transactions", f"item_id IN ({ids})"),
                                 ("accounts", f"item_id IN ({ids})"),
                                 ("sync_runs", f"item_id IN ({ids})"),
                                 ("items", "env=?")):
                counts[table] = self.db.execute(f"DELETE FROM {table} WHERE {where}", (env,)).rowcount
        return counts

    def check_rows(self, env: str) -> list[dict]:
        rows = self.db.execute(
            """SELECT a.account_id, a.name, a.type, a.subtype, i.institution_name, i.institution_id,
                      i.bank_last_success, i.last_sync_at, i.last_sync_ok, i.last_error_code,
                      i.item_error_code, i.env,
                      (SELECT MIN(date) FROM transactions t WHERE t.account_id=a.account_id),
                      (SELECT MAX(date) FROM transactions t WHERE t.account_id=a.account_id),
                      (SELECT COUNT(*) FROM transactions t WHERE t.account_id=a.account_id)
               FROM accounts a JOIN items i ON i.item_id=a.item_id
               WHERE i.env=?
               ORDER BY i.institution_name, a.type, a.name""", (env,)).fetchall()
        keys = ("account_id", "name", "type", "subtype", "institution_name", "institution_id",
                "bank_last_success", "last_sync_at", "last_sync_ok", "last_error_code",
                "item_error_code", "env", "first_date", "last_date", "txn_count")
        return [dict(zip(keys, r)) for r in rows]
