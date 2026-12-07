
CREATE TABLE series_rules(
  id INTEGER PRIMARY KEY, series_key TEXT NOT NULL, field TEXT NOT NULL, value TEXT, scope TEXT NOT NULL,
  from_date TEXT NOT NULL, until_date TEXT, created_at TEXT NOT NULL, undone_at TEXT);
CREATE INDEX series_rules_key ON series_rules(series_key);
CREATE TABLE pay_series(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, cadence TEXT NOT NULL, anchor_date TEXT, amount_cents INTEGER,
  source TEXT NOT NULL DEFAULT 'hand', active INTEGER NOT NULL DEFAULT 1, days TEXT, series_key TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX pay_series_detected ON pay_series(series_key) WHERE series_key IS NOT NULL;
