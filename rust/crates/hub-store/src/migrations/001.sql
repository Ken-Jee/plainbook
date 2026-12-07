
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
