
CREATE TABLE push_subscriptions(
  id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL, vapid_pub TEXT NOT NULL,
  device TEXT, created_at TEXT NOT NULL, last_ok_at TEXT, last_status INTEGER, failures INTEGER NOT NULL DEFAULT 0);
CREATE TABLE push_events(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, body_private TEXT NOT NULL, url TEXT NOT NULL,
  created_at TEXT NOT NULL, not_before TEXT NOT NULL, expires_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
  sent_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, detail TEXT);
CREATE INDEX push_events_state ON push_events(state, not_before);
