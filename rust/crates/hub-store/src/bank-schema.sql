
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
