
CREATE TABLE feedback(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, target TEXT NOT NULL, target_id TEXT NOT NULL, action TEXT NOT NULL,
  payload TEXT, check_key TEXT, before TEXT NOT NULL, applied_txns INTEGER, applied_cents INTEGER, summary TEXT, undone_at TEXT);
CREATE TABLE txn_splits(
  transaction_id TEXT NOT NULL, part INTEGER NOT NULL, category TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY(transaction_id, part));
ALTER TABLE recurring_marks ADD COLUMN kind TEXT;
