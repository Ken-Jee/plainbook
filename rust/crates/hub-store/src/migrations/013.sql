
CREATE TABLE views(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, layout_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL, updated_by TEXT NOT NULL);
CREATE TABLE view_revisions(
  view_id TEXT NOT NULL, revision INTEGER NOT NULL, layout_json TEXT NOT NULL, at TEXT NOT NULL, "by" TEXT NOT NULL,
  token_id INTEGER, PRIMARY KEY(view_id, revision));
