
CREATE TABLE bill_statements(
  id INTEGER PRIMARY KEY, biller_key TEXT NOT NULL, label TEXT NOT NULL, statement_date TEXT, period_end TEXT,
  amount_cents INTEGER, due_date TEXT, prior_paid_cents INTEGER, ref_hash TEXT NOT NULL UNIQUE, imported_at TEXT NOT NULL);
CREATE INDEX bill_statements_biller ON bill_statements(biller_key);
ALTER TABLE bills ADD COLUMN statement_key TEXT;
