CREATE TABLE account_classifications(
 account_id TEXT PRIMARY KEY,
 type TEXT NOT NULL CHECK(type IN ('depository','investment','credit','loan','unknown')),
 subtype TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
