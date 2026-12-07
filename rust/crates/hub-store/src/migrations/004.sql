
CREATE TABLE link_requests(
  id TEXT PRIMARY KEY, mode TEXT NOT NULL, institution TEXT, requested_at TEXT NOT NULL, cost_confirmed_at TEXT, cost_text TEXT,
  state TEXT NOT NULL, error TEXT, result TEXT, updated_at TEXT NOT NULL);
ALTER TABLE recurring_marks ADD COLUMN cancelled_on TEXT;
