ALTER TABLE debts ADD COLUMN category TEXT NOT NULL DEFAULT 'Debt';
CREATE TABLE assets(
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
 balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0), balance_as_of TEXT NOT NULL
);
CREATE TABLE manual_valuations(
 kind TEXT NOT NULL CHECK(kind IN ('asset','debt')), item_id INTEGER NOT NULL,
 date TEXT NOT NULL, balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0),
 PRIMARY KEY(kind,item_id,date)
);
INSERT INTO manual_valuations SELECT 'debt',id,balance_as_of,balance_cents FROM debts;
CREATE TABLE valuation_snapshots(
 id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, date TEXT NOT NULL, valuation TEXT NOT NULL
);
