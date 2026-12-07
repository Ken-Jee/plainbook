
CREATE TABLE intake_files(
  sha TEXT PRIMARY KEY, original_name TEXT NOT NULL, size INTEGER NOT NULL, mime TEXT NOT NULL,
  added_at TEXT NOT NULL, parser TEXT, parser_version TEXT, status TEXT NOT NULL DEFAULT 'new', error TEXT,
  parent_sha TEXT, rows INTEGER NOT NULL DEFAULT 0);
CREATE INDEX intake_files_status ON intake_files(status);
CREATE INDEX intake_files_parent ON intake_files(parent_sha);
