
CREATE TABLE people(id INTEGER PRIMARY KEY, label TEXT NOT NULL, created_at TEXT NOT NULL);
INSERT INTO people(id, label, created_at) VALUES(1, 'Me', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));
CREATE TABLE folders(
  id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL DEFAULT 1, visibility TEXT NOT NULL DEFAULT 'private',
  slug TEXT NOT NULL, name TEXT NOT NULL, color TEXT, sort INTEGER NOT NULL DEFAULT 0, archived_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_id, slug));
CREATE TABLE folder_members(
  folder_id INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'in',
  created_at TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT 'user', PRIMARY KEY(folder_id, kind, ref));
CREATE INDEX folder_members_ref ON folder_members(kind, ref);
