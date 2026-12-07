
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
