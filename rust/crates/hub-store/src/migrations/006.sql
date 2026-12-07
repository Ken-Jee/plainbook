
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
