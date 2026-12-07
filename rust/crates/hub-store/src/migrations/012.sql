
CREATE TABLE agent_tokens(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, scopes_json TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT, last_used_at TEXT, revoked_at TEXT);
CREATE TABLE agent_audit(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, token_id INTEGER, tool TEXT NOT NULL, data_type TEXT, mode TEXT,
  allowed INTEGER NOT NULL, rows INTEGER NOT NULL DEFAULT 0, write_ref TEXT, prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL);
CREATE INDEX agent_audit_at ON agent_audit(at);
CREATE INDEX agent_audit_token ON agent_audit(token_id);
