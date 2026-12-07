CREATE TABLE debts(
 id INTEGER PRIMARY KEY,
 name TEXT NOT NULL,
 balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0),
 linked_account_id TEXT CHECK(linked_account_id IS NULL OR length(linked_account_id) > 0),
 balance_as_of TEXT NOT NULL CHECK(date(balance_as_of) IS NOT NULL AND date(balance_as_of)=balance_as_of)
);
CREATE UNIQUE INDEX debts_linked_account ON debts(linked_account_id) WHERE linked_account_id IS NOT NULL;
