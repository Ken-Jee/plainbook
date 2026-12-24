-- Made by the 0.1.1 program with made-up data: tests/native_upgrade_bank.py --make
BEGIN TRANSACTION;
CREATE TABLE accounts(
  account_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, name TEXT, official_name TEXT,
  type TEXT, subtype TEXT, updated_at TEXT NOT NULL, mask TEXT);
INSERT INTO "accounts" VALUES('checking','sfn_ede6eacf2babef95','checking',NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL);
INSERT INTO "accounts" VALUES('card','sfn_ede6eacf2babef95','card',NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL);
INSERT INTO "accounts" VALUES('closed','sfn_ede6eacf2babef95','closed',NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL);
INSERT INTO "accounts" VALUES('file_46cff886955aafcc22baafacb0a47635a85c97a2ecfb4e05b691786483a451e8','imp_46cff886955aafcc','Paper account',NULL,NULL,NULL,'@0@T19:27:11.369027+00:00',NULL);
INSERT INTO "accounts" VALUES('acc_chk_AAAAAAAAAAAAAAAAAAAAAAAAAAAAA','item9fecfd6bf9534b3b8f766138bc8cbeb1','Plaid Checking','Plaid Gold Standard 0% Interest Checking','depository','checking','@0@T19:27:11+00:00','0000');
INSERT INTO "accounts" VALUES('acc_cc_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBB','item9fecfd6bf9534b3b8f766138bc8cbeb1','Plaid Credit Card','Plaid Diamond 12.5% APR Interest Credit Card','credit','credit card','@0@T19:27:11+00:00','3333');
CREATE TABLE balances(
  account_id TEXT NOT NULL, fetched_at TEXT NOT NULL, current_cents INTEGER,
  available_cents INTEGER, limit_cents INTEGER, currency TEXT, observed_at TEXT,
  PRIMARY KEY(account_id, fetched_at));
INSERT INTO "balances" VALUES('checking','@0@T19:27:11+00:00',10000,NULL,NULL,'USD',NULL);
INSERT INTO "balances" VALUES('card','@0@T19:27:11+00:00',10000,NULL,NULL,'USD',NULL);
INSERT INTO "balances" VALUES('closed','@0@T19:27:11+00:00',10000,NULL,NULL,'USD',NULL);
INSERT INTO "balances" VALUES('acc_chk_AAAAAAAAAAAAAAAAAAAAAAAAAAAAA','@0@T19:27:11+00:00',11000,10000,NULL,'USD',NULL);
INSERT INTO "balances" VALUES('acc_cc_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBB','@0@T19:27:11+00:00',41000,NULL,200000,'USD',NULL);
CREATE TABLE items(
  item_id TEXT PRIMARY KEY, env TEXT NOT NULL, token_item TEXT NOT NULL,
  institution_id TEXT, institution_name TEXT, cursor TEXT,
  last_sync_at TEXT, last_sync_ok INTEGER, last_error_code TEXT,
  item_error_code TEXT, bank_last_success TEXT, bank_last_failure TEXT);
INSERT INTO "items" VALUES('sfn_ede6eacf2babef95','simplefin','x',NULL,'Bank 1 + Bank 2 + Bank 3','@0@','@0@T19:27:11+00:00',1,NULL,NULL,'@0@T19:27:11+00:00',NULL);
INSERT INTO "items" VALUES('imp_46cff886955aafcc','file','x',NULL,'Imported statement',NULL,'@0@T19:27:11+00:00',1,NULL,NULL,'@0@T19:27:11.369027+00:00',NULL);
INSERT INTO "items" VALUES('item9fecfd6bf9534b3b8f766138bc8cbeb1','sandbox','x','ins_109508','First Platypus Bank','C5','@0@T19:27:11+00:00',1,NULL,NULL,'@0@T19:27:11.416380+00:00',NULL);
CREATE TABLE key_copies(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, blob TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE source_settings(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, secret TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE sync_runs(
  id INTEGER PRIMARY KEY, item_id TEXT, started_at TEXT, finished_at TEXT, ok INTEGER,
  added INTEGER, modified INTEGER, removed INTEGER, error_code TEXT);
INSERT INTO "sync_runs" VALUES(1,'sfn_ede6eacf2babef95','@0@T19:27:11+00:00','@0@T19:27:11+00:00',1,11,0,0,NULL);
INSERT INTO "sync_runs" VALUES(2,'sfn_ede6eacf2babef95','@0@T19:27:11+00:00','@0@T19:27:11+00:00',1,1,0,0,NULL);
INSERT INTO "sync_runs" VALUES(3,'imp_46cff886955aafcc','@0@T19:27:11+00:00','@0@T19:27:11+00:00',1,2,0,0,NULL);
INSERT INTO "sync_runs" VALUES(4,'item9fecfd6bf9534b3b8f766138bc8cbeb1','@0@T19:27:11+00:00','@0@T19:27:11+00:00',1,5,0,0,NULL);
CREATE TABLE transactions(
  transaction_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, item_id TEXT NOT NULL,
  date TEXT NOT NULL, authorized_date TEXT, amount_cents INTEGER NOT NULL, currency TEXT,
  name TEXT, merchant_name TEXT, pending INTEGER NOT NULL, pending_transaction_id TEXT,
  category_primary TEXT, category_detailed TEXT, payment_channel TEXT,
  updated_at TEXT NOT NULL, logo_url TEXT, website TEXT);
INSERT INTO "transactions" VALUES('checking:today','checking','sfn_ede6eacf2babef95','@0@',NULL,1000,'USD','today',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:spring','checking','sfn_ede6eacf2babef95','@200@',NULL,1000,'USD','spring',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:two years','checking','sfn_ede6eacf2babef95','@720@',NULL,1000,'USD','two years',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:before','checking','sfn_ede6eacf2babef95','@800@',NULL,1000,'USD','before',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:old hold','checking','sfn_ede6eacf2babef95','@40@',NULL,8000,'USD','old hold',NULL,1,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:cancelled','checking','sfn_ede6eacf2babef95','@30@',NULL,900,'USD','cancelled',NULL,1,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:same id','checking','sfn_ede6eacf2babef95','@2@',NULL,400,'USD','same id',NULL,1,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('card:b','card','sfn_ede6eacf2babef95','@1@',NULL,1000,'USD','b',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('card:card hold','card','sfn_ede6eacf2babef95','@3@',NULL,1200,'USD','card hold',NULL,1,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('closed:closed','closed','sfn_ede6eacf2babef95','@60@',NULL,1000,'USD','closed',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('closed:closed hold','closed','sfn_ede6eacf2babef95','@50@',NULL,300,'USD','closed hold',NULL,1,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('checking:old hold posted','checking','sfn_ede6eacf2babef95','@1@',NULL,8000,'USD','old hold posted',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('file_986a05fc9df3974404b541b68add7f15d54f8e6c769d1e1a8df3ce559047d28f','file_46cff886955aafcc22baafacb0a47635a85c97a2ecfb4e05b691786483a451e8','imp_46cff886955aafcc','@297@',NULL,500,'USD','Paper statement',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('file_653c3f887a9e53db2397012928a8abffc5d3f6c739654f46f051411b8a6a05b6','file_46cff886955aafcc22baafacb0a47635a85c97a2ecfb4e05b691786483a451e8','imp_46cff886955aafcc','@296@',NULL,600,'USD','Second line',NULL,0,NULL,NULL,NULL,NULL,'@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('txn_00000_128b2f330c5c7fd0a6a3','acc_chk_AAAAAAAAAAAAAAAAAAAAAAAAAAAAA','item9fecfd6bf9534b3b8f766138bc8cbeb1','@406@','@406@',41082,'USD','BEAN CAFE 0723','Bean Cafe',0,NULL,'GENERAL_MERCHANDISE','GENERAL_MERCHANDISE_OTHER','in store','@0@T19:27:11+00:00','https://plaid-counterparty-logos.plaid.com/beancafe_956.png','beancafe.com');
INSERT INTO "transactions" VALUES('txn_00001_81e74ef5e8e25d940ed9','acc_cc_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBB','item9fecfd6bf9534b3b8f766138bc8cbeb1','@171@','@171@',10813,'USD','KFC 0723','KFC',0,NULL,'GENERAL_MERCHANDISE','GENERAL_MERCHANDISE_OTHER','in store','@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('txn_00002_1738f7d93d9c172411e2','acc_chk_AAAAAAAAAAAAAAAAAAAAAAAAAAAAA','item9fecfd6bf9534b3b8f766138bc8cbeb1','@163@','@163@',27597,'USD','UNITED AIRLINES 0723','United Airlines',0,NULL,'GENERAL_MERCHANDISE','GENERAL_MERCHANDISE_OTHER','in store','@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('txn_00003_a170b33839263059f28c','acc_cc_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBB','item9fecfd6bf9534b3b8f766138bc8cbeb1','@135@','@135@',31409,'USD','TOUCHSTONE CLIMBING 0723','Touchstone Climbing',0,NULL,'GENERAL_MERCHANDISE','GENERAL_MERCHANDISE_OTHER','in store','@0@T19:27:11+00:00',NULL,NULL);
INSERT INTO "transactions" VALUES('txn_00004_0cb1e29c658cda1495e6','acc_chk_AAAAAAAAAAAAAAAAAAAAAAAAAAAAA','item9fecfd6bf9534b3b8f766138bc8cbeb1','@75@','@75@',48815,'USD','UBER 0723','Uber',1,NULL,'GENERAL_MERCHANDISE','GENERAL_MERCHANDISE_OTHER','in store','@0@T19:27:11+00:00','https://plaid-merchant-logos.plaid.com/uber_1060.png','uber.com');
CREATE INDEX transactions_account_date ON transactions(account_id, date);
COMMIT;
