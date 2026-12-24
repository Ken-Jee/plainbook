-- An id is used once. A new bill, goal, rule or manual item must never get a deleted one's id: what was saved about
-- the old one (planner changes, answers, folder links, an open form in another tab) would then hit the new one.
CREATE TABLE bills_new(
  id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL, due_day INTEGER, amount_cents INTEGER, variable INTEGER NOT NULL DEFAULT 0,
  series_key TEXT, category TEXT, paid_from TEXT, source TEXT NOT NULL DEFAULT 'manual', note TEXT,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, statement_key TEXT, kind TEXT, cadence TEXT,
  next_date TEXT, ends_on TEXT, tags TEXT, state TEXT NOT NULL DEFAULT 'confirmed', match_key TEXT, basis TEXT, price_source TEXT,
  confirmed_at TEXT, trial_state TEXT, trial_ends_on TEXT, trial_undo TEXT, cancel_intent INTEGER NOT NULL DEFAULT 0);
INSERT INTO bills_new SELECT * FROM bills;
DROP TABLE bills;
ALTER TABLE bills_new RENAME TO bills;
CREATE TABLE goals_new(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'custom',
  target_cents INTEGER NOT NULL, account_id TEXT, saved_cents INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, done_at TEXT,
  contribution_cents INTEGER NOT NULL DEFAULT 0, contribution_cadence TEXT NOT NULL DEFAULT 'monthly', contribution_date TEXT);
INSERT INTO goals_new SELECT * FROM goals;
DROP TABLE goals;
ALTER TABLE goals_new RENAME TO goals;
CREATE TABLE rules_new(
  id INTEGER PRIMARY KEY AUTOINCREMENT, pattern TEXT NOT NULL, field TEXT NOT NULL DEFAULT 'any',
  category TEXT, label TEXT, created_at TEXT NOT NULL);
INSERT INTO rules_new SELECT * FROM rules;
DROP TABLE rules;
ALTER TABLE rules_new RENAME TO rules;
CREATE TABLE assets_new(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, category TEXT NOT NULL,
  balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0), balance_as_of TEXT NOT NULL);
INSERT INTO assets_new SELECT * FROM assets;
DROP TABLE assets;
ALTER TABLE assets_new RENAME TO assets;
CREATE TABLE debts_new(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0),
  linked_account_id TEXT CHECK(linked_account_id IS NULL OR length(linked_account_id) > 0),
  balance_as_of TEXT NOT NULL CHECK(date(balance_as_of) IS NOT NULL AND date(balance_as_of)=balance_as_of),
  category TEXT NOT NULL DEFAULT 'Debt');
INSERT INTO debts_new SELECT * FROM debts;
DROP TABLE debts;
ALTER TABLE debts_new RENAME TO debts;
CREATE UNIQUE INDEX debts_linked_account ON debts(linked_account_id) WHERE linked_account_id IS NOT NULL;

-- What deleted bills and rules left behind. It is older than the one that has the id now, or no one has the id.
-- A row dated in the future was made while the clock was wrong and says nothing about that.
CREATE TEMP TABLE ids_now AS
  SELECT 'bill' AS kind, id, created_at FROM bills UNION ALL SELECT 'rule', id, created_at FROM rules;
UPDATE temp.ids_now SET created_at='' WHERE created_at>strftime('%Y-%m-%dT%H:%M:%S+00:00','now');
CREATE TEMP TABLE ids_left AS
  SELECT series_key AS ref FROM series_rules UNION ALL SELECT key FROM check_marks
  UNION ALL SELECT kind||':'||ref FROM folder_members WHERE kind IN ('bill','rule')
  UNION ALL SELECT target||':'||target_id FROM feedback WHERE target IN ('bill','rule')
  UNION ALL SELECT json_extract(payload,'$.kind')||':'||json_extract(payload,'$.ref') FROM feedback WHERE target='folder' AND json_valid(payload)
  UNION ALL SELECT 'bill:'||json_extract(e.value,'$.key') FROM feedback, json_each(CASE WHEN json_valid(before) THEN before END, '$.entries') e
    WHERE json_extract(e.value,'$.table')='bills';
UPDATE series_rules SET undone_at=strftime('%Y-%m-%dT%H:%M:%S+00:00','now') WHERE undone_at IS NULL AND series_key GLOB 'bill:[0-9]*'
  AND NOT EXISTS(SELECT 1 FROM temp.ids_now n WHERE n.kind||':'||n.id=series_key AND n.created_at<=series_rules.created_at);
DELETE FROM check_marks WHERE key GLOB 'bill:[0-9]*'
  AND NOT EXISTS(SELECT 1 FROM temp.ids_now n WHERE n.kind||':'||n.id=key AND n.created_at<=check_marks.updated_at);
-- A link to a deleted one stays: it brings nothing, and the Undo of a folder change needs the folder as it was.
DELETE FROM folder_members WHERE kind IN ('bill','rule')
  AND EXISTS(SELECT 1 FROM temp.ids_now n WHERE n.kind||':'||n.id=folder_members.kind||':'||ref AND n.created_at>folder_members.created_at);
-- The next ids start after every id that was ever named, also when the last ones were deleted before this upgrade.
DELETE FROM sqlite_sequence WHERE name IN ('bills','rules');
INSERT INTO sqlite_sequence(name, seq) SELECT kind||'s', max(id) FROM (
  SELECT 'bill' AS kind, 0 AS id UNION ALL SELECT 'rule', 0 UNION ALL SELECT kind, id FROM temp.ids_now UNION ALL
  SELECT substr(ref,1,4), CAST(substr(ref,6) AS INTEGER) FROM temp.ids_left
    WHERE (ref GLOB 'bill:[0-9]*' OR ref GLOB 'rule:[0-9]*') AND length(ref)<15) GROUP BY kind;
DROP TABLE temp.ids_now;
DROP TABLE temp.ids_left;
