from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASELINE = 1

MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "init", """
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE merchants(
  merchant_key TEXT PRIMARY KEY, label TEXT, category TEXT, updated_at TEXT NOT NULL);
CREATE TABLE txn_overrides(
  transaction_id TEXT PRIMARY KEY, category TEXT, merchant_label TEXT, note TEXT, updated_at TEXT NOT NULL);
CREATE TABLE rules(
  id INTEGER PRIMARY KEY, pattern TEXT NOT NULL, field TEXT NOT NULL DEFAULT 'any',
  category TEXT, label TEXT, created_at TEXT NOT NULL);
CREATE TABLE budgets(
  category TEXT NOT NULL, month_from TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  rollover INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(category, month_from));
CREATE TABLE recurring_marks(
  series_key TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT, updated_at TEXT NOT NULL);
CREATE TABLE goals(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'custom',
  target_cents INTEGER NOT NULL, account_id TEXT, saved_cents INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, done_at TEXT);
"""),
    (2, "p1_taxonomy_bills_sync", """
CREATE TABLE taxonomy(
  id TEXT PRIMARY KEY, parent_id TEXT, label TEXT NOT NULL, role TEXT, sort INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0, merged_into TEXT, source TEXT NOT NULL DEFAULT 'default',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
ALTER TABLE merchants ADD COLUMN confidence REAL;
ALTER TABLE merchants ADD COLUMN source TEXT;
ALTER TABLE merchants ADD COLUMN what TEXT;
ALTER TABLE merchants ADD COLUMN reason TEXT;
ALTER TABLE merchants ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE merchants ADD COLUMN kind TEXT;
CREATE TABLE bills(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, due_day INTEGER, amount_cents INTEGER, variable INTEGER NOT NULL DEFAULT 0,
  series_key TEXT, category TEXT, paid_from TEXT, source TEXT NOT NULL DEFAULT 'manual', note TEXT,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE check_marks(
  key TEXT PRIMARY KEY, action TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE sync_requests(
  id INTEGER PRIMARY KEY, requested_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, state TEXT NOT NULL,
  error TEXT, added INTEGER, modified INTEGER, removed INTEGER);
"""),
    (3, "p2_web_push", """
CREATE TABLE push_subscriptions(
  id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL, vapid_pub TEXT NOT NULL,
  device TEXT, created_at TEXT NOT NULL, last_ok_at TEXT, last_status INTEGER, failures INTEGER NOT NULL DEFAULT 0);
CREATE TABLE push_events(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, body_private TEXT NOT NULL, url TEXT NOT NULL,
  created_at TEXT NOT NULL, not_before TEXT NOT NULL, expires_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
  sent_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, detail TEXT);
CREATE INDEX push_events_state ON push_events(state, not_before);
"""),
    (4, "connections", """
CREATE TABLE link_requests(
  id TEXT PRIMARY KEY, mode TEXT NOT NULL, institution TEXT, requested_at TEXT NOT NULL, cost_confirmed_at TEXT, cost_text TEXT,
  state TEXT NOT NULL, error TEXT, result TEXT, updated_at TEXT NOT NULL);
ALTER TABLE recurring_marks ADD COLUMN cancelled_on TEXT;
"""),
    (5, "ux_feedback", """
CREATE TABLE feedback(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, target TEXT NOT NULL, target_id TEXT NOT NULL, action TEXT NOT NULL,
  payload TEXT, check_key TEXT, before TEXT NOT NULL, applied_txns INTEGER, applied_cents INTEGER, summary TEXT, undone_at TEXT);
CREATE TABLE txn_splits(
  transaction_id TEXT NOT NULL, part INTEGER NOT NULL, category TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY(transaction_id, part));
ALTER TABLE recurring_marks ADD COLUMN kind TEXT;
"""),
    (6, "receipts", """
CREATE TABLE receipts(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'received',
  source TEXT NOT NULL, session_id TEXT, store TEXT, store_number TEXT, txn_number TEXT, purchased_at TEXT,
  subtotal_cents INTEGER, tax_cents INTEGER, total_cents INTEGER, cash_back_cents INTEGER, item_count INTEGER,
  identity_key TEXT, duplicate_of INTEGER, decoded_at TEXT, engine TEXT, checks TEXT, deleted_at TEXT);
CREATE INDEX receipts_identity ON receipts(identity_key);
CREATE INDEX receipts_session ON receipts(session_id);
CREATE TABLE receipt_aliases(
  receipt_id INTEGER NOT NULL, alias TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE receipt_files(
  receipt_id INTEGER NOT NULL, seq INTEGER NOT NULL, inbox_name TEXT, raw_sha256 TEXT NOT NULL, sha256 TEXT, mime TEXT NOT NULL,
  bytes INTEGER NOT NULL, created_at TEXT NOT NULL, stripped_at TEXT, PRIMARY KEY(receipt_id, seq));
CREATE TABLE receipt_items(
  receipt_id INTEGER NOT NULL, line INTEGER NOT NULL, raw_text TEXT, description TEXT, upc TEXT, qty REAL, unit_cents INTEGER,
  line_cents INTEGER, discount_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0, flag TEXT, taxed INTEGER,
  category TEXT, cat_source TEXT, confidence TEXT, PRIMARY KEY(receipt_id, line));
CREATE TABLE receipt_links(
  receipt_id INTEGER NOT NULL, transaction_id TEXT NOT NULL, state TEXT NOT NULL, category TEXT, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, snap_account_id TEXT, snap_amount_cents INTEGER, snap_date TEXT, snap_merchant_key TEXT,
  UNIQUE(receipt_id, transaction_id));
CREATE INDEX receipt_links_txn ON receipt_links(transaction_id);
CREATE TABLE item_rules(
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL, store TEXT NOT NULL DEFAULT '', key TEXT NOT NULL, category TEXT NOT NULL,
  created_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'user', UNIQUE(scope, store, key));
CREATE TABLE store_flags(
  store_key TEXT NOT NULL, flag TEXT NOT NULL, taxed INTEGER, evidence_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY(store_key, flag));
CREATE TABLE device_tokens(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_used_at TEXT,
  revoked_at TEXT, uses_today INTEGER NOT NULL DEFAULT 0, day TEXT);
ALTER TABLE txn_splits ADD COLUMN source TEXT NOT NULL DEFAULT 'user';
ALTER TABLE txn_splits ADD COLUMN receipt_id INTEGER;
"""),
    (7, "bill_statements", """
CREATE TABLE bill_statements(
  id INTEGER PRIMARY KEY, biller_key TEXT NOT NULL, label TEXT NOT NULL, statement_date TEXT, period_end TEXT,
  amount_cents INTEGER, due_date TEXT, prior_paid_cents INTEGER, ref_hash TEXT NOT NULL UNIQUE, imported_at TEXT NOT NULL);
CREATE INDEX bill_statements_biller ON bill_statements(biller_key);
ALTER TABLE bills ADD COLUMN statement_key TEXT;
"""),
    (8, "folders", """
CREATE TABLE people(id INTEGER PRIMARY KEY, label TEXT NOT NULL, created_at TEXT NOT NULL);
INSERT INTO people(id, label, created_at) VALUES(1, 'Me', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));
CREATE TABLE folders(
  id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL DEFAULT 1, visibility TEXT NOT NULL DEFAULT 'private',
  slug TEXT NOT NULL, name TEXT NOT NULL, color TEXT, sort INTEGER NOT NULL DEFAULT 0, archived_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_id, slug));
CREATE TABLE folder_members(
  folder_id INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'in',
  created_at TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT 'user', PRIMARY KEY(folder_id, kind, ref));
CREATE INDEX folder_members_ref ON folder_members(kind, ref);
"""),
    (9, "keyed_subs_entries", """
ALTER TABLE bills ADD COLUMN kind TEXT;
ALTER TABLE bills ADD COLUMN cadence TEXT;
ALTER TABLE bills ADD COLUMN next_date TEXT;
ALTER TABLE bills ADD COLUMN ends_on TEXT;
ALTER TABLE bills ADD COLUMN tags TEXT;
ALTER TABLE bills ADD COLUMN state TEXT NOT NULL DEFAULT 'confirmed';
ALTER TABLE bills ADD COLUMN match_key TEXT;
ALTER TABLE bills ADD COLUMN basis TEXT;
ALTER TABLE bills ADD COLUMN price_source TEXT;
ALTER TABLE bills ADD COLUMN confirmed_at TEXT;
CREATE TABLE entries(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, date TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  note TEXT, category TEXT, cat_state TEXT NOT NULL DEFAULT 'suggested', source TEXT NOT NULL, source_ref TEXT UNIQUE,
  matched_txn TEXT, state TEXT NOT NULL DEFAULT 'open');
"""),
    (10, "trials", """
ALTER TABLE bills ADD COLUMN trial_state TEXT;
ALTER TABLE bills ADD COLUMN trial_ends_on TEXT;
ALTER TABLE bills ADD COLUMN trial_undo TEXT;
"""),
    (11, "login_lockout", """
CREATE TABLE login_attempts(
  ip TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, first_at TEXT NOT NULL, last_at TEXT NOT NULL, locked_until TEXT);
CREATE INDEX login_attempts_locked ON login_attempts(locked_until);
"""),
    (12, "agent_access", """
CREATE TABLE agent_tokens(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, scopes_json TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT, last_used_at TEXT, revoked_at TEXT);
CREATE TABLE agent_audit(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, token_id INTEGER, tool TEXT NOT NULL, data_type TEXT, mode TEXT,
  allowed INTEGER NOT NULL, rows INTEGER NOT NULL DEFAULT 0, write_ref TEXT, prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL);
CREATE INDEX agent_audit_at ON agent_audit(at);
CREATE INDEX agent_audit_token ON agent_audit(token_id);
"""),
    (13, "views", """
CREATE TABLE views(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, layout_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL, updated_by TEXT NOT NULL);
CREATE TABLE view_revisions(
  view_id TEXT NOT NULL, revision INTEGER NOT NULL, layout_json TEXT NOT NULL, at TEXT NOT NULL, "by" TEXT NOT NULL,
  token_id INTEGER, PRIMARY KEY(view_id, revision));
"""),
    (14, "intake", """
CREATE TABLE intake_files(
  sha TEXT PRIMARY KEY, original_name TEXT NOT NULL, size INTEGER NOT NULL, mime TEXT NOT NULL,
  added_at TEXT NOT NULL, parser TEXT, parser_version TEXT, status TEXT NOT NULL DEFAULT 'new', error TEXT,
  parent_sha TEXT, rows INTEGER NOT NULL DEFAULT 0);
CREATE INDEX intake_files_status ON intake_files(status);
CREATE INDEX intake_files_parent ON intake_files(parent_sha);
"""),
    (15, "planner", """
CREATE TABLE series_rules(
  id INTEGER PRIMARY KEY, series_key TEXT NOT NULL, field TEXT NOT NULL, value TEXT, scope TEXT NOT NULL,
  from_date TEXT NOT NULL, until_date TEXT, created_at TEXT NOT NULL, undone_at TEXT);
CREATE INDEX series_rules_key ON series_rules(series_key);
CREATE TABLE pay_series(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, cadence TEXT NOT NULL, anchor_date TEXT, amount_cents INTEGER,
  source TEXT NOT NULL DEFAULT 'hand', active INTEGER NOT NULL DEFAULT 1, days TEXT, series_key TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX pay_series_detected ON pay_series(series_key) WHERE series_key IS NOT NULL;
"""),
]

# The reference schema stops at 15. Keep this additive upgrade compatible with
# Rust migration 23 so the shipping server can still open a reference fixture.
BUDGET_HISTORY = """
CREATE TABLE IF NOT EXISTS budget_stops(
  category TEXT NOT NULL, month_from TEXT NOT NULL, PRIMARY KEY(category, month_from));
CREATE VIEW IF NOT EXISTS budget_versions AS
  SELECT b.*, s.category IS NOT NULL AS removed
  FROM budgets b LEFT JOIN budget_stops s USING(category, month_from);

-- Give an inherited limit its own boundary. Keep an existing version intact.
CREATE TRIGGER IF NOT EXISTS budget_stop AFTER INSERT ON budget_stops BEGIN
  INSERT INTO budgets(category, month_from, amount_cents, rollover)
    VALUES(NEW.category, NEW.month_from, 0, 0) ON CONFLICT DO NOTHING;
END;
CREATE TRIGGER IF NOT EXISTS budget_resume AFTER UPDATE OF amount_cents, rollover ON budgets BEGIN
  DELETE FROM budget_stops WHERE category=NEW.category AND month_from=NEW.month_from;
END;
CREATE TRIGGER IF NOT EXISTS budget_move AFTER UPDATE OF category ON budgets BEGIN
  UPDATE budget_stops SET category=NEW.category WHERE category=OLD.category AND month_from=OLD.month_from;
END;
CREATE TRIGGER IF NOT EXISTS budget_drop AFTER DELETE ON budgets BEGIN
  DELETE FROM budget_stops WHERE category=OLD.category AND month_from=OLD.month_from;
END;
"""

# The end of Rust migration 24; `ids_once` makes the tables it needs. tests/test_migrations.py compares the two.
IDS_LEFT = """
-- What deleted bills and rules left behind. It is older than the one that has the id now, or no one has the id.
-- A row dated in the future was made while the clock was wrong and says nothing about that.
CREATE TEMP TABLE ids_now AS
  SELECT 'bill' AS kind, id, created_at FROM bills UNION ALL SELECT 'rule', id, created_at FROM rules;
UPDATE temp.ids_now SET created_at='' WHERE created_at>strftime('%Y-%m-%dT%H:%M:%S+00:00','now');
CREATE TEMP TABLE ids_left AS
  SELECT series_key AS ref FROM series_rules UNION ALL SELECT key FROM check_marks
  UNION ALL SELECT kind||':'||ref FROM folder_members WHERE kind IN ('bill','rule')
  UNION ALL SELECT target||':'||target_id FROM feedback WHERE target IN ('bill','rule')
  UNION ALL SELECT json_extract(payload,'$.kind')||':'||json_extract(payload,'$.ref') FROM feedback WHERE target='folder' AND json_valid(payload)
  UNION ALL SELECT 'bill:'||json_extract(e.value,'$.key') FROM feedback, json_each(CASE WHEN json_valid(before) THEN before END, '$.entries') e
    WHERE json_extract(e.value,'$.table')='bills';
UPDATE series_rules SET undone_at=strftime('%Y-%m-%dT%H:%M:%S+00:00','now') WHERE undone_at IS NULL AND series_key GLOB 'bill:[0-9]*'
  AND NOT EXISTS(SELECT 1 FROM temp.ids_now n WHERE n.kind||':'||n.id=series_key AND n.created_at<=series_rules.created_at);
DELETE FROM check_marks WHERE key GLOB 'bill:[0-9]*'
  AND NOT EXISTS(SELECT 1 FROM temp.ids_now n WHERE n.kind||':'||n.id=key AND n.created_at<=check_marks.updated_at);
-- A link to a deleted one stays: it brings nothing, and the Undo of a folder change needs the folder as it was.
DELETE FROM folder_members WHERE kind IN ('bill','rule')
  AND EXISTS(SELECT 1 FROM temp.ids_now n WHERE n.kind||':'||n.id=folder_members.kind||':'||ref AND n.created_at>folder_members.created_at);
-- The next ids start after every id that was ever named, also when the last ones were deleted before this upgrade.
DELETE FROM sqlite_sequence WHERE name IN ('bills','rules');
INSERT INTO sqlite_sequence(name, seq) SELECT kind||'s', max(id) FROM (
  SELECT 'bill' AS kind, 0 AS id UNION ALL SELECT 'rule', 0 UNION ALL SELECT kind, id FROM temp.ids_now UNION ALL
  SELECT substr(ref,1,4), CAST(substr(ref,6) AS INTEGER) FROM temp.ids_left
    WHERE (ref GLOB 'bill:[0-9]*' OR ref GLOB 'rule:[0-9]*') AND length(ref)<15) GROUP BY kind;
DROP TABLE temp.ids_now;
DROP TABLE temp.ids_left;
"""

HEAD = max(v for v, _, _ in MIGRATIONS)
BY_VERSION = {v: (name, sql) for v, name, sql in MIGRATIONS}


class MigrationError(Exception):
    pass


class SchemaTooNew(MigrationError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def statements(sql: str) -> list[str]:
    out: list[str] = []
    buf = ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        raise MigrationError("a migration ends mid-statement")
    return out


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def applied(conn: sqlite3.Connection) -> list[int]:
    if not has_table(conn, "schema_migrations"):
        return []
    return [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]


def version(conn: sqlite3.Connection) -> int:
    return max(applied(conn), default=0)


def prepare(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")


def ensure_not_too_new(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")
    have = version(conn)
    if have > HEAD:
        raise SchemaTooNew(f"this store is at schema v{have}, this checkout knows up to v{HEAD}: "
                           "deploy the newer checkout, or restore a backup taken before the upgrade")


def baseline(conn: sqlite3.Connection) -> list[int]:
    ensure_not_too_new(conn)
    if applied(conn):
        raise MigrationError("this store already records its schema version")
    if not has_table(conn, "settings"):
        raise MigrationError("no Plainbook store here: nothing to stamp")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (BASELINE, BY_VERSION[BASELINE][0], now()))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return [BASELINE]


def pending(conn: sqlite3.Connection, migrations_list: list[tuple[int, str, str]] | None = None) -> list[tuple[int, str]]:
    done = set(applied(conn))
    return [(v, n) for v, n, _ in (MIGRATIONS if migrations_list is None else migrations_list) if v not in done]


def ids_once(conn: sqlite3.Connection) -> None:
    """An id is used once: a new bill, goal or rule must never get what was saved about a deleted one."""
    old = [(t, sql) for t in ("bills", "goals", "rules") for sql, in conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=? AND sql NOT LIKE '%AUTOINCREMENT%'", (t,))]
    if not old:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, sql in old:
            conn.execute(sql.replace(table, f"{table}_new", 1).replace("id INTEGER PRIMARY KEY", "id INTEGER PRIMARY KEY AUTOINCREMENT", 1))
            conn.execute(f"INSERT INTO {table}_new SELECT * FROM {table}")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        for stmt in statements(IDS_LEFT):
            conn.execute(stmt)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def apply(conn: sqlite3.Connection, target: int | None = None,
          migrations_list: list[tuple[int, str, str]] | None = None) -> list[int]:
    plan = MIGRATIONS if migrations_list is None else migrations_list
    ensure_not_too_new(conn)
    if not applied(conn) and has_table(conn, "settings"):
        raise MigrationError("this store has tables but no schema version: back it up, then run `migrate --baseline`")
    stop = HEAD if target is None else target
    done = set(applied(conn))
    ran: list[int] = []
    for v, name, sql in plan:
        if v > stop or v in done:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in statements(sql):
                conn.execute(stmt)
            conn.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (v, name, now()))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        ran.append(v)
    if target is None and version(conn) == 15 and not has_table(conn, "budget_stops"):
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in statements(BUDGET_HISTORY):
                conn.execute(stmt)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    if target is None and version(conn) == 15:
        ids_once(conn)
    return ran


class Store(sqlite3.Connection):
    """While joined, a step's own transaction is a part of the one that is open."""
    joined = False
    PART = {"BEGIN IMMEDIATE": "SAVEPOINT part", "COMMIT": "RELEASE part", "ROLLBACK": "ROLLBACK TO part"}

    def execute(self, sql, *args):
        return super().execute(self.PART.get(sql, sql) if self.joined else sql, *args)


def open_store(path: Path) -> sqlite3.Connection:
    os.umask(0o077)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False, factory=Store)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def status(path: Path) -> dict:
    conn = open_store(path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT version, name, applied_at FROM schema_migrations ORDER BY version")] if has_table(conn, "schema_migrations") else []
        return {"path": str(path), "version": max([r["version"] for r in rows], default=0), "head": HEAD,
                "applied": rows, "pending": [{"version": v, "name": n} for v, n in pending(conn)]}
    finally:
        conn.close()


def run(path: Path, *, target: int | None = None, stamp: bool = False) -> dict:
    conn = open_store(path)
    try:
        if stamp:
            baseline(conn)
        ran = apply(conn, target)
        return {"path": str(path), "ran": ran, "version": version(conn), "head": HEAD}
    finally:
        conn.close()
