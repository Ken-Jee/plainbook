BEGIN TRANSACTION;
CREATE TABLE access_actors(
    id TEXT PRIMARY KEY,
    auth_version INTEGER NOT NULL DEFAULT 1 CHECK(auth_version>0),
    disabled_at INTEGER
);
CREATE TABLE access_grants(
    kind TEXT NOT NULL CHECK(kind IN ('agent','receipt')),
    token_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    household_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES access_actors(id),
    membership_id TEXT NOT NULL REFERENCES access_memberships(id),
    auth_version INTEGER NOT NULL,
    membership_version INTEGER NOT NULL,
    PRIMARY KEY(kind,token_id)
);
CREATE TABLE access_installation(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    instance_id TEXT NOT NULL UNIQUE,
    household_id TEXT NOT NULL UNIQUE,
    actor_id TEXT NOT NULL UNIQUE REFERENCES access_actors(id) DEFERRABLE INITIALLY DEFERRED,
    membership_id TEXT NOT NULL UNIQUE REFERENCES access_memberships(id) DEFERRABLE INITIALLY DEFERRED,
    ready INTEGER NOT NULL DEFAULT 0 CHECK(ready IN (0,1))
);
CREATE TABLE access_memberships(
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL UNIQUE REFERENCES access_actors(id),
    household_id TEXT NOT NULL REFERENCES access_installation(household_id) DEFERRABLE INITIALLY DEFERRED,
    role TEXT NOT NULL CHECK(role='owner'),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version>0),
    revoked_at INTEGER
);
CREATE TABLE access_sessions(
    token_hash TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    household_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES access_actors(id),
    membership_id TEXT NOT NULL REFERENCES access_memberships(id),
    auth_version INTEGER NOT NULL,
    membership_version INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE account_classifications(
 account_id TEXT PRIMARY KEY,
 type TEXT NOT NULL CHECK(type IN ('depository','investment','credit','loan','unknown')),
 subtype TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE agent_audit(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, token_id INTEGER, tool TEXT NOT NULL, data_type TEXT, mode TEXT,
  allowed INTEGER NOT NULL, rows INTEGER NOT NULL DEFAULT 0, write_ref TEXT, prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL, actor_id TEXT, household_id TEXT, authority TEXT);
CREATE TABLE agent_tokens(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, scopes_json TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT, last_used_at TEXT, revoked_at TEXT);
CREATE TABLE assets(
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
 balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0), balance_as_of TEXT NOT NULL
);
INSERT INTO "assets" VALUES(1,'Car','Car',500000,'2030-06-15');
CREATE TABLE bill_statements(
  id INTEGER PRIMARY KEY, biller_key TEXT NOT NULL, label TEXT NOT NULL, statement_date TEXT, period_end TEXT,
  amount_cents INTEGER, due_date TEXT, prior_paid_cents INTEGER, ref_hash TEXT NOT NULL UNIQUE, imported_at TEXT NOT NULL);
CREATE TABLE bills(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, due_day INTEGER, amount_cents INTEGER, variable INTEGER NOT NULL DEFAULT 0,
  series_key TEXT, category TEXT, paid_from TEXT, source TEXT NOT NULL DEFAULT 'manual', note TEXT,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, statement_key TEXT, kind TEXT, cadence TEXT, next_date TEXT, ends_on TEXT, tags TEXT, state TEXT NOT NULL DEFAULT 'confirmed', match_key TEXT, basis TEXT, price_source TEXT, confirmed_at TEXT, trial_state TEXT, trial_ends_on TEXT, trial_undo TEXT, cancel_intent INTEGER NOT NULL DEFAULT 0);
INSERT INTO "bills" VALUES(1,'Rent',1,120000,0,NULL,NULL,NULL,'manual',NULL,1,'2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00',NULL,NULL,NULL,NULL,NULL,NULL,'confirmed',NULL,NULL,NULL,NULL,NULL,NULL,NULL,0);
INSERT INTO "bills" VALUES(2,'Daycare',5,40000,0,NULL,NULL,NULL,'manual',NULL,1,'2026-12-24T14:17:56+00:00','2026-12-24T14:17:56+00:00',NULL,NULL,NULL,NULL,NULL,NULL,'confirmed',NULL,NULL,NULL,NULL,NULL,NULL,NULL,0);
CREATE TABLE budget_stops(
  category TEXT NOT NULL, month_from TEXT NOT NULL, PRIMARY KEY(category, month_from));
CREATE TABLE budgets(
  category TEXT NOT NULL, month_from TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  rollover INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(category, month_from));
CREATE TABLE check_marks(
  key TEXT PRIMARY KEY, action TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE debts(
 id INTEGER PRIMARY KEY,
 name TEXT NOT NULL,
 balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0),
 linked_account_id TEXT CHECK(linked_account_id IS NULL OR length(linked_account_id) > 0),
 balance_as_of TEXT NOT NULL CHECK(date(balance_as_of) IS NOT NULL AND date(balance_as_of)=balance_as_of)
, category TEXT NOT NULL DEFAULT 'Debt');
INSERT INTO "debts" VALUES(1,'Loan',100000,NULL,'2030-06-15','Debt');
CREATE TABLE device_tokens(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_used_at TEXT,
  revoked_at TEXT, uses_today INTEGER NOT NULL DEFAULT 0, day TEXT);
CREATE TABLE entries(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, date TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  note TEXT, category TEXT, cat_state TEXT NOT NULL DEFAULT 'suggested', source TEXT NOT NULL, source_ref TEXT UNIQUE,
  matched_txn TEXT, state TEXT NOT NULL DEFAULT 'open');
CREATE TABLE feedback(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, target TEXT NOT NULL, target_id TEXT NOT NULL, action TEXT NOT NULL,
  payload TEXT, check_key TEXT, before TEXT NOT NULL, applied_txns INTEGER, applied_cents INTEGER, summary TEXT, undone_at TEXT, actor_id TEXT, household_id TEXT, authority TEXT, undone_by TEXT);
INSERT INTO "feedback" VALUES(1,'2026-12-24T14:17:54+00:00','folder','kids','create','{"label": "Kids", "entered": 0, "left": 0, "after": [{"table": "folders", "key": 3, "rows": [{"id": 3, "owner_id": 1, "visibility": "private", "slug": "kids", "name": "Kids", "color": null, "sort": 3, "archived_at": null, "created_at": "2026-12-24T14:17:54+00:00", "updated_at": "2026-12-24T14:17:54+00:00"}]}, {"table": "folder_members", "key": 3, "rows": []}]}',NULL,'{"entries": [{"table": "folders", "key": 3, "rows": []}, {"table": "folder_members", "key": 3, "rows": []}]}',0,0,'Made the folder Kids',NULL,'48a18855d226a4083676258558df0d9e','29591eb9324f7690ae90c7f94f35bdbd','browser',NULL);
INSERT INTO "feedback" VALUES(2,'2026-12-24T14:17:54+00:00','folder','kids','add','{"label": "Kids", "kind": "bill", "ref": "2", "mode": "in", "member": "Old gym", "entered": 0, "left": 0, "after": [{"table": "folder_members", "key": 3, "rows": [{"folder_id": 3, "kind": "bill", "ref": "2", "mode": "in", "created_at": "2026-12-24T14:17:54+00:00", "created_by": "user"}]}]}',NULL,'{"entries": [{"table": "folder_members", "key": 3, "rows": []}]}',0,0,'Added Old gym to Kids: no charges yet',NULL,'48a18855d226a4083676258558df0d9e','29591eb9324f7690ae90c7f94f35bdbd','browser',NULL);
CREATE TABLE folder_members(
  folder_id INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'in',
  created_at TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT 'user', PRIMARY KEY(folder_id, kind, ref));
INSERT INTO "folder_members" VALUES(1,'category','subscriptions.tech.ai','in','2026-12-24T14:17:54+00:00','starter');
INSERT INTO "folder_members" VALUES(2,'category','rent','in','2026-12-24T14:17:54+00:00','starter');
INSERT INTO "folder_members" VALUES(2,'category','utilities','in','2026-12-24T14:17:54+00:00','starter');
INSERT INTO "folder_members" VALUES(2,'category','household','in','2026-12-24T14:17:54+00:00','starter');
INSERT INTO "folder_members" VALUES(2,'category','shopping.home','in','2026-12-24T14:17:54+00:00','starter');
INSERT INTO "folder_members" VALUES(3,'bill','2','in','2026-12-24T14:17:54+00:00','user');
CREATE TABLE folders(
  id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL DEFAULT 1, visibility TEXT NOT NULL DEFAULT 'private',
  slug TEXT NOT NULL, name TEXT NOT NULL, color TEXT, sort INTEGER NOT NULL DEFAULT 0, archived_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_id, slug));
INSERT INTO "folders" VALUES(1,1,'private','ai','AI',NULL,1,NULL,'2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "folders" VALUES(2,1,'private','house','House',NULL,2,NULL,'2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "folders" VALUES(3,1,'private','kids','Kids',NULL,3,NULL,'2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
CREATE TABLE goals(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'custom',
  target_cents INTEGER NOT NULL, account_id TEXT, saved_cents INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, done_at TEXT, contribution_cents INTEGER NOT NULL DEFAULT 0, contribution_cadence TEXT NOT NULL DEFAULT 'monthly', contribution_date TEXT);
INSERT INTO "goals" VALUES(1,'Trip','custom',5000,NULL,0,'2026-12-24T14:17:56+00:00',NULL,0,'monthly',NULL);
CREATE TABLE intake_files(
  sha TEXT PRIMARY KEY, original_name TEXT NOT NULL, size INTEGER NOT NULL, mime TEXT NOT NULL,
  added_at TEXT NOT NULL, parser TEXT, parser_version TEXT, status TEXT NOT NULL DEFAULT 'new', error TEXT,
  parent_sha TEXT, rows INTEGER NOT NULL DEFAULT 0);
CREATE TABLE item_rules(
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL, store TEXT NOT NULL DEFAULT '', key TEXT NOT NULL, category TEXT NOT NULL,
  created_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'user', UNIQUE(scope, store, key));
CREATE TABLE link_requests(
  id TEXT PRIMARY KEY, mode TEXT NOT NULL, institution TEXT, requested_at TEXT NOT NULL, cost_confirmed_at TEXT, cost_text TEXT,
  state TEXT NOT NULL, error TEXT, result TEXT, updated_at TEXT NOT NULL);
CREATE TABLE login_attempts(
  ip TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, first_at TEXT NOT NULL, last_at TEXT NOT NULL, locked_until TEXT);
CREATE TABLE manual_valuations(
 kind TEXT NOT NULL CHECK(kind IN ('asset','debt')), item_id INTEGER NOT NULL,
 date TEXT NOT NULL, balance_cents INTEGER NOT NULL CHECK(balance_cents >= 0),
 PRIMARY KEY(kind,item_id,date)
);
INSERT INTO "manual_valuations" VALUES('asset',1,'2030-06-15',500000);
INSERT INTO "manual_valuations" VALUES('debt',1,'2030-06-15',100000);
CREATE TABLE merchants(
  merchant_key TEXT PRIMARY KEY, label TEXT, category TEXT, updated_at TEXT NOT NULL, confidence REAL, source TEXT, what TEXT, reason TEXT, confirmed INTEGER NOT NULL DEFAULT 0, kind TEXT);
CREATE TABLE pay_series(
  id INTEGER PRIMARY KEY, label TEXT NOT NULL, cadence TEXT NOT NULL, anchor_date TEXT, amount_cents INTEGER,
  source TEXT NOT NULL DEFAULT 'hand', active INTEGER NOT NULL DEFAULT 1, days TEXT, series_key TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE people(id INTEGER PRIMARY KEY, label TEXT NOT NULL, created_at TEXT NOT NULL);
INSERT INTO "people" VALUES(1,'Me','2026-12-24T14:17:54+00:00');
CREATE TABLE push_events(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, body_private TEXT NOT NULL, url TEXT NOT NULL,
  created_at TEXT NOT NULL, not_before TEXT NOT NULL, expires_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
  sent_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, detail TEXT);
CREATE TABLE push_subscriptions(
  id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL, vapid_pub TEXT NOT NULL,
  device TEXT, created_at TEXT NOT NULL, last_ok_at TEXT, last_status INTEGER, failures INTEGER NOT NULL DEFAULT 0);
CREATE TABLE receipt_aliases(
  receipt_id INTEGER NOT NULL, alias TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE receipt_files(
  receipt_id INTEGER NOT NULL, seq INTEGER NOT NULL, inbox_name TEXT, raw_sha256 TEXT NOT NULL, sha256 TEXT, mime TEXT NOT NULL,
  bytes INTEGER NOT NULL, created_at TEXT NOT NULL, stripped_at TEXT, PRIMARY KEY(receipt_id, seq));
CREATE TABLE receipt_items(
  receipt_id INTEGER NOT NULL, line INTEGER NOT NULL, raw_text TEXT, description TEXT, upc TEXT, qty REAL, unit_cents INTEGER,
  line_cents INTEGER, discount_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0, flag TEXT, taxed INTEGER,
  category TEXT, cat_source TEXT, confidence TEXT, PRIMARY KEY(receipt_id, line));
CREATE TABLE receipt_links(
  receipt_id INTEGER NOT NULL, transaction_id TEXT NOT NULL, state TEXT NOT NULL, category TEXT, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, snap_account_id TEXT, snap_amount_cents INTEGER, snap_date TEXT, snap_merchant_key TEXT,
  UNIQUE(receipt_id, transaction_id));
CREATE TABLE receipts(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'received',
  source TEXT NOT NULL, session_id TEXT, store TEXT, store_number TEXT, txn_number TEXT, purchased_at TEXT,
  subtotal_cents INTEGER, tax_cents INTEGER, total_cents INTEGER, cash_back_cents INTEGER, item_count INTEGER,
  identity_key TEXT, duplicate_of INTEGER, decoded_at TEXT, engine TEXT, checks TEXT, deleted_at TEXT);
CREATE TABLE recurring_marks(
  series_key TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT, updated_at TEXT NOT NULL, cancelled_on TEXT, kind TEXT);
CREATE TABLE rules(
  id INTEGER PRIMARY KEY, pattern TEXT NOT NULL, field TEXT NOT NULL DEFAULT 'any',
  category TEXT, label TEXT, created_at TEXT NOT NULL);
INSERT INTO "rules" VALUES(1,'gym','any','dining',NULL,'2026-12-24T14:17:56+00:00');
CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT);
INSERT INTO "schema_migrations" VALUES(1,'init','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(2,'p1_taxonomy_bills_sync','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(3,'p2_web_push','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(4,'connections','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(5,'ux_feedback','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(6,'receipts','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(7,'bill_statements','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(8,'folders','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(9,'keyed_subs_entries','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(10,'trials','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(11,'login_lockout','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(12,'agent_access','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(13,'views','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(14,'intake','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(15,'planner','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(16,'manual_debts','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(17,'manual_valuations','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(18,'account_classifications','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(19,'transaction_tags','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(20,'goal_schedule','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(21,'owner_identity','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(22,'operation_attribution','2026-12-24T14:17:54+00:00');
INSERT INTO "schema_migrations" VALUES(23,'budget_stops','2026-12-24T14:17:54+00:00');
CREATE TABLE series_rules(
  id INTEGER PRIMARY KEY, series_key TEXT NOT NULL, field TEXT NOT NULL, value TEXT, scope TEXT NOT NULL,
  from_date TEXT NOT NULL, until_date TEXT, created_at TEXT NOT NULL, undone_at TEXT);
INSERT INTO "series_rules" VALUES(1,'bill:1','skip','1','one','2030-07-01',NULL,'2026-12-24T14:17:54+00:00',NULL);
INSERT INTO "series_rules" VALUES(2,'bill:2','skip','1','one','2030-07-05',NULL,'2026-12-24T14:17:54+00:00',NULL);
INSERT INTO "series_rules" VALUES(3,'bill:2','amount','45000','one','2030-08-05',NULL,'2026-12-24T14:17:56+00:00',NULL);
INSERT INTO "series_rules" VALUES(4,'bill:3','skip','1','one','2030-07-09',NULL,'2026-12-24T14:17:56+00:00',NULL);
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO "settings" VALUES('folders.starters_seeded','2026-12-24T14:17:54+00:00');
INSERT INTO "settings" VALUES('auth.credential','off');
INSERT INTO "settings" VALUES('reconcile.last','{"store": "0:0", "ok": false, "at": "2026-12-24T14:17:56+00:00", "failed": ["rules"]}');
CREATE TABLE store_flags(
  store_key TEXT NOT NULL, flag TEXT NOT NULL, taxed INTEGER, evidence_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY(store_key, flag));
CREATE TABLE sync_requests(
  id INTEGER PRIMARY KEY, requested_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, state TEXT NOT NULL,
  error TEXT, added INTEGER, modified INTEGER, removed INTEGER);
CREATE TABLE taxonomy(
  id TEXT PRIMARY KEY, parent_id TEXT, label TEXT NOT NULL, role TEXT, sort INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0, merged_into TEXT, source TEXT NOT NULL DEFAULT 'default',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
INSERT INTO "taxonomy" VALUES('income',NULL,'Income','income',0,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('income.pay','income','Paycheck',NULL,1,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('income.other','income','Other income',NULL,2,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('bills',NULL,'Fixed bills','fixed',3,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('rent','bills','Rent',NULL,4,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('utilities','bills','Utilities',NULL,5,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('utilities.electric','utilities','Electric',NULL,6,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('utilities.water','utilities','Water',NULL,7,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('utilities.internet','utilities','Internet',NULL,8,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('utilities.phone','utilities','Phone',NULL,9,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('insurance','bills','Insurance',NULL,10,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('insurance.car','insurance','Car insurance',NULL,11,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('essentials',NULL,'Essentials','essential',12,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('groceries','essentials','Groceries',NULL,13,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transport','essentials','Transport',NULL,14,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transport.gas','transport','Gas',NULL,15,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transport.rideshare','transport','Rideshare',NULL,16,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transport.car','transport','Car care, parking, tolls',NULL,17,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('health','essentials','Health',NULL,18,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('health.pharmacy','health','Pharmacy',NULL,19,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('health.care','health','Doctor & dental',NULL,20,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('household','essentials','Household',NULL,21,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('debt',NULL,'Debt payments','debt',22,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('debt.loan','debt','Loans',NULL,23,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('debt.collections','debt','Collections & settlements',NULL,24,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions',NULL,'Subscriptions','subscription',25,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.tech','subscriptions','Tech & AI',NULL,26,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.tech.ai','subscriptions.tech','AI',NULL,27,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.tech.software','subscriptions.tech','Software & SaaS',NULL,28,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.tech.cloud','subscriptions.tech','Hosting & cloud',NULL,29,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.media','subscriptions','Media',NULL,30,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.media.streaming','subscriptions.media','Streaming',NULL,31,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.media.music','subscriptions.media','Music & audio',NULL,32,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('subscriptions.other','subscriptions','Other subscriptions',NULL,33,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('discretionary',NULL,'Discretionary','discretionary',34,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('dining','discretionary','Food out',NULL,35,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('dining.restaurants','dining','Restaurants',NULL,36,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('dining.fast_food','dining','Fast food',NULL,37,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('dining.delivery','dining','Delivery',NULL,38,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('dining.coffee','dining','Coffee',NULL,39,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('shopping','discretionary','Shopping',NULL,40,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('shopping.online','shopping','Online',NULL,41,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('shopping.clothing','shopping','Clothing',NULL,42,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('shopping.home','shopping','Home & furniture',NULL,43,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('tech','discretionary','Tech',NULL,44,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('tech.hardware','tech','Hardware & parts',NULL,45,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('tech.gadgets','tech','Gadgets & accessories',NULL,46,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fun','discretionary','Fun',NULL,47,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fun.games','fun','Games',NULL,48,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fun.events','fun','Events & outings',NULL,49,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('personal','discretionary','Personal',NULL,50,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('personal.hair','personal','Hair & grooming',NULL,51,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('personal.gifts','personal','Gifts & giving',NULL,52,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('travel','discretionary','Travel',NULL,53,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fees',NULL,'Fees & interest','fees',54,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fees.interest','fees','Interest charges',NULL,55,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fees.bank','fees','Bank & ATM fees',NULL,56,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('fees.foreign','fees','Foreign transaction fees',NULL,57,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('other',NULL,'Unsorted','unsorted',58,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transfer',NULL,'Transfers','transfer',59,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transfer.own','transfer','Between my accounts',NULL,60,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transfer.card_payment','transfer','Card payments',NULL,61,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transfer.advance','transfer','Pay advance in and out',NULL,62,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transfer.p2p','transfer','Zelle, Venmo and the like',NULL,63,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
INSERT INTO "taxonomy" VALUES('transfer.ignored','transfer','Ignored (not spending)',NULL,64,0,NULL,'default','2026-12-24T14:17:54+00:00','2026-12-24T14:17:54+00:00');
CREATE TABLE txn_overrides(
  transaction_id TEXT PRIMARY KEY, category TEXT, merchant_label TEXT, note TEXT, updated_at TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '[]', reviewed INTEGER);
CREATE TABLE txn_splits(
  transaction_id TEXT NOT NULL, part INTEGER NOT NULL, category TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  created_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'user', receipt_id INTEGER, PRIMARY KEY(transaction_id, part));
CREATE TABLE valuation_snapshots(
 id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, date TEXT NOT NULL, valuation TEXT NOT NULL
);
CREATE TABLE view_revisions(
  view_id TEXT NOT NULL, revision INTEGER NOT NULL, layout_json TEXT NOT NULL, at TEXT NOT NULL, "by" TEXT NOT NULL,
  token_id INTEGER, actor_id TEXT, household_id TEXT, PRIMARY KEY(view_id, revision));
CREATE TABLE views(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, layout_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL, updated_by TEXT NOT NULL, updated_actor_id TEXT, household_id TEXT);
CREATE INDEX push_events_state ON push_events(state, not_before);
CREATE INDEX receipts_identity ON receipts(identity_key);
CREATE INDEX receipts_session ON receipts(session_id);
CREATE INDEX receipt_links_txn ON receipt_links(transaction_id);
CREATE INDEX bill_statements_biller ON bill_statements(biller_key);
CREATE INDEX folder_members_ref ON folder_members(kind, ref);
CREATE INDEX login_attempts_locked ON login_attempts(locked_until);
CREATE INDEX agent_audit_at ON agent_audit(at);
CREATE INDEX agent_audit_token ON agent_audit(token_id);
CREATE INDEX intake_files_status ON intake_files(status);
CREATE INDEX intake_files_parent ON intake_files(parent_sha);
CREATE INDEX series_rules_key ON series_rules(series_key);
CREATE UNIQUE INDEX pay_series_detected ON pay_series(series_key) WHERE series_key IS NOT NULL;
CREATE UNIQUE INDEX debts_linked_account ON debts(linked_account_id) WHERE linked_account_id IS NOT NULL;
CREATE TRIGGER access_agent_issue AFTER INSERT ON agent_tokens BEGIN
    INSERT INTO access_grants SELECT 'agent',NEW.id,NEW.token_hash,i.instance_id,i.household_id,i.actor_id,i.membership_id,a.auth_version,m.version
    FROM access_installation i JOIN access_actors a ON a.id=i.actor_id JOIN access_memberships m ON m.id=i.membership_id;
END;
CREATE TRIGGER access_receipt_issue AFTER INSERT ON device_tokens BEGIN
    INSERT INTO access_grants SELECT 'receipt',NEW.id,NEW.token_hash,i.instance_id,i.household_id,i.actor_id,i.membership_id,a.auth_version,m.version
    FROM access_installation i JOIN access_actors a ON a.id=i.actor_id JOIN access_memberships m ON m.id=i.membership_id;
END;
CREATE VIEW budget_versions AS
  SELECT b.*, s.category IS NOT NULL AS removed
  FROM budgets b LEFT JOIN budget_stops s USING(category, month_from);
CREATE TRIGGER budget_stop AFTER INSERT ON budget_stops BEGIN
  INSERT INTO budgets(category, month_from, amount_cents, rollover)
    VALUES(NEW.category, NEW.month_from, 0, 0) ON CONFLICT DO NOTHING;
END;
CREATE TRIGGER budget_resume AFTER UPDATE OF amount_cents, rollover ON budgets BEGIN
  DELETE FROM budget_stops WHERE category=NEW.category AND month_from=NEW.month_from;
END;
CREATE TRIGGER budget_move AFTER UPDATE OF category ON budgets BEGIN
  UPDATE budget_stops SET category=NEW.category WHERE category=OLD.category AND month_from=OLD.month_from;
END;
CREATE TRIGGER budget_drop AFTER DELETE ON budgets BEGIN
  DELETE FROM budget_stops WHERE category=OLD.category AND month_from=OLD.month_from;
END;
COMMIT;
