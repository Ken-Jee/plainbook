
CREATE TABLE login_attempts(
  ip TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, first_at TEXT NOT NULL, last_at TEXT NOT NULL, locked_until TEXT);
CREATE INDEX login_attempts_locked ON login_attempts(locked_until);
