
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
