use platform::{
    bank::{Store, load_file},
    intake::uploads,
    sources,
};
use serde_json::{Value, json};

struct Bank(Store);
impl Bank {
    fn new() -> Self {
        let path = std::env::temp_dir().join(platform::random_token("import-").unwrap());
        Self(Store::open(&path.join("bank.sqlite")).unwrap())
    }
    fn load(&self, file: &Value) -> Value {
        load_file(&self.0, file, "USD", None).unwrap().0
    }
    fn current(&self) -> i64 {
        let hub = rusqlite::Connection::open_in_memory().unwrap();
        hub.execute_batch("CREATE TABLE account_classifications(account_id TEXT)")
            .unwrap();
        rebuild::classified_accounts(&self.0.db, &hub).unwrap()[0]["current_cents"]
            .as_i64()
            .unwrap()
    }
}
impl Drop for Bank {
    fn drop(&mut self) {
        std::fs::remove_file(self.0.dir.join("bank.sqlite")).unwrap();
        std::fs::remove_dir(&self.0.dir).unwrap();
    }
}

fn statement(bank: &str, amount: &str, date: &str, balance: &str) -> Value {
    sources::parse_ofx(&format!("<OFX><ORG>{bank}<STMTRS><BANKACCTFROM><ACCTID>A</BANKACCTFROM><STMTTRN><DTPOSTED>20240101<TRNAMT>-{amount}<FITID>X</STMTTRN><LEDGERBAL><BALAMT>{balance}<DTASOF>{date}</LEDGERBAL></STMTRS></OFX>"), "", "USD", Value::Null).unwrap()
}

#[test]
fn identical_references_at_two_banks_stay_separate() {
    let db = Bank::new();
    for added in [1, 0] {
        for (bank, amount) in [("One", "1"), ("Two", "9")] {
            assert_eq!(
                db.load(&statement(bank, amount, "20260101", "50"))["added"],
                added
            );
        }
    }
    assert_eq!(
        db.0.counts().unwrap(),
        json!({"accounts":2,"transactions":2})
    );
    let total: i64 = db
        .0
        .db
        .query_row(
            "SELECT SUM(amount_cents) FROM transactions JOIN accounts USING(account_id,item_id)",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(total, 1000);
}

#[test]
fn a_failed_row_rolls_back_the_whole_import() {
    let db = Bank::new();
    db.0.db.execute_batch("CREATE TRIGGER refuse BEFORE INSERT ON transactions BEGIN SELECT RAISE(ABORT,'stop'); END;").unwrap();
    assert!(load_file(&db.0, &statement("One", "1", "20260101", "50"), "USD", None).is_err());
    for table in ["items", "accounts", "balances", "transactions"] {
        let count: i64 =
            db.0.db
                .query_row(&format!("SELECT count(*) FROM {table}"), [], |r| r.get(0))
                .unwrap();
        assert_eq!(count, 0, "{table}");
    }
}

#[test]
fn dated_balances_win_in_either_order() {
    for dates in [
        [("20260101", "50"), ("20240101", "200")],
        [("20240101", "200"), ("20260101", "50")],
    ] {
        let db = Bank::new();
        for (date, amount) in dates {
            db.load(&statement("One", "1", date, amount));
        }
        assert_eq!(db.current(), 5000);
        db.load(&statement("One", "1", "", "99"));
        let csv = sources::parse_csv(
            "Date,Amount,Name\n2024-02-01,-2,Shop",
            &json!({"date":"Date","amount":"Amount","description":"Name"}),
            "A",
            "USD",
            json!("One"),
        )
        .unwrap();
        db.load(&csv);
        assert_eq!(db.current(), 5000);
        db.load(&statement("One", "1", "20260201", "0"));
        assert_eq!(db.current(), 0);
        let history: i64 =
            db.0.db
                .query_row(
                    "SELECT count(*) FROM balances WHERE observed_at IS NOT NULL",
                    [],
                    |r| r.get(0),
                )
                .unwrap();
        assert_eq!(history, 3);
    }
}

#[test]
fn only_one_statement_source_is_allowed_including_cards() {
    let card = "<CCSTMTRS><CCACCTFROM><ACCTID>C</CCACCTFROM><STMTTRN><DTPOSTED>20260101<TRNAMT>-1<FITID>Y<CCACCTTO><ACCTID>T</CCACCTTO></STMTTRN></CCSTMTRS>";
    let parse = |s: &str| sources::parse_ofx(s, "", "USD", Value::Null);
    assert_eq!(parse(card).unwrap()["accounts"], json!(["C"]));
    let investment = card.replace("CCSTMTRS", "INVSTMTRS").replace("CCACCT", "INVACCT");
    assert_eq!(parse(&investment).unwrap()["accounts"], json!(["C"]));
    for other in [investment.replace(">C<", ">D<"), "<INVSTMTRS>".into(), "<INVACCTFROM>".into()] {
        assert!(parse(&format!("{investment}{other}")).unwrap_err().contains("one account"));
    }
    for other in [
        card.to_string(),
        card.replace(">C<", ">D<"),
        card.replace("CCSTMTRS", "STMTRS")
            .replace("CCACCTFROM", "BANKACCTFROM"),
        "<CCSTMTRS></CCSTMTRS>".into(),
    ] {
        assert!(
            parse(&format!("{card}{other}"))
                .unwrap_err()
                .contains("one account")
        );
    }
}

#[test]
fn changed_and_unchanged_rows_are_reported_separately() {
    for (modified, skipped) in [(0, 1), (1, 0)] {
        let got =
            json!({"status":"loaded","added":0,"modified":modified,"transactions":1,"accounts":1});
        let result = uploads::result("a", "one.ofx", None, Some(&got), "", &[]);
        assert_eq!(result["accounts"], 1);
        assert_eq!(result["modified"], modified);
        assert_eq!(result["skipped"], skipped);
    }
}

#[test]
fn old_bank_keeps_linked_keys_and_uses_the_import_day() {
    let path = std::env::temp_dir().join(platform::random_token("old-import-").unwrap());
    std::fs::create_dir(&path).unwrap();
    let file = path.join("bank.sqlite");
    let old = rusqlite::Connection::open(&file).unwrap();
    old.execute_batch(include_str!("../../hub-store/src/bank-schema.sql"))
        .unwrap();
    let item = format!("imp_{}", &platform::hash("One\0A")[..16]);
    old.execute_batch(include_str!("../../../../tests/data/file-cf374a3.sql")).unwrap();
    drop(old);
    let db = Bank(Store::open(&file).unwrap());
    assert_eq!(
        db.load(&statement("One", "1", "20240101", "200"))["added"],
        0
    );
    assert_eq!(db.current(), 5000);
    let mut second = statement("Two", "9", "20260101", "10");
    second["currency"] = json!("EUR");
    second["transactions"][0]["currency"] = json!("EUR");
    load_file(&db.0, &second, "EUR", None).unwrap();
    let conflict = load_file(&db.0, &statement("Two", "9", "20260101", "10"), "USD", None);
    assert!(conflict.unwrap_err().contains("currency"));
    let count: i64 = db.0.db.query_row("SELECT count(*) FROM transactions WHERE account_id='A' AND transaction_id='A:X' AND item_id=?",[item], |r| r.get(0)).unwrap();
    assert_eq!(count, 1);
    let dates: (i64, i64) =
        db.0.db
            .query_row(
                "SELECT count(*),count(observed_at) FROM balances WHERE account_id='A'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
    assert_eq!(dates, (2, 2));
    db.load(&statement("One", "1", "20261102", "0"));
    assert_eq!(db.current(), 0);
    db.0.db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,pending,updated_at)
        SELECT 'A:X:2',account_id,item_id,date,amount_cents,currency,pending,updated_at FROM transactions WHERE transaction_id='A:X'", []).unwrap();
    let mut repeated = statement("One", "1", "20261103", "5");
    repeated["transactions"][0]["transaction_id"] = json!("A:X:2");
    let error = load_file(&db.0, &repeated, "USD", None).unwrap_err();
    assert!(error.contains("reference") && error.contains("export"));
    db.0.db.execute("UPDATE transactions SET currency='EUR' WHERE account_id='A'", []).unwrap();
    let error = load_file(&db.0, &statement("One", "1", "20261103", "5"), "USD", None).unwrap_err();
    assert!(error.contains("currencies") && error.contains("backup"));
}

#[test]
fn a_pending_csv_row_waits_for_the_statement_that_posts_it() {
    let db = Bank::new();
    let csv = "Date,Name,Amount,Status\n2026-01-01,Shop,-1,Posted\n2026-01-02,Hotel hold,-300,Pending\n";
    let file = sources::parse_csv(
        csv,
        &json!({"date":"Date","description":"Name","amount":"Amount","pending":"Status"}),
        "checking",
        "USD",
        Value::Null,
    )
    .unwrap();
    assert_eq!(db.load(&file)["added"], 1);
    let stored: i64 = db.0.db.query_row("SELECT sum(amount_cents) FROM transactions", [], |r| r.get(0)).unwrap();
    assert_eq!(stored, 100);
}

#[test]
fn a_csv_needs_an_account_and_uses_the_whole_reference() {
    let db = Bank::new();
    let long = "Y".repeat(250);
    let mut csv = "Date,Name,Amount,Ref\n".to_string();
    for id in ["X", "X", "X:2", &format!("{long}1"), &format!("{long}2")] {
        csv.push_str(&format!("2026-01-01,Shop,-1,{id}\n"));
    }
    let file = |account: &str| {
        sources::parse_csv(
            &csv,
            &json!({"date":"Date","description":"Name","amount":"Amount","id":"Ref"}),
            account,
            "USD",
            Value::Null,
        )
        .unwrap()
    };
    assert!(
        load_file(&db.0, &file(""), "USD", None)
            .unwrap_err()
            .contains("account")
    );
    assert_eq!(db.load(&file("Daily checking"))["added"], 5);
    assert_eq!(db.load(&file("Daily   CHECKING"))["added"], 0);
    for added in [5, 0] {
        for account in ["checking", "card"] {
            assert_eq!(db.load(&file(account))["added"], added);
        }
    }
    assert_eq!(
        db.0.counts().unwrap(),
        json!({"accounts":3,"transactions":15})
    );
}

#[test]
fn mixed_owners_require_review_before_any_write() {
    let db = Bank::new();
    db.load(&statement("One", "1", "20260101", "50"));
    db.0.db
        .execute("UPDATE transactions SET item_id='other'", [])
        .unwrap();
    let result = load_file(&db.0, &statement("One", "7", "20260202", "77"), "USD", None);
    let error = result.unwrap_err();
    assert!(error.contains("backup") && error.contains("original statements"));
    assert_eq!(db.current(), 5000);
}

#[test]
fn an_exact_nickname_wins_and_the_message_lists_the_others() {
    let db = Bank::new();
    let bank = "Imported statement";
    // 0.1.0 kept each spelling as its own account.
    for name in ["Daily", "DAILY"] {
        let item = format!("imp_{}", &platform::hash(format!("{bank}\0{name}"))[..16]);
        db.0.upsert_item(&json!({"item_id":item,"env":"file","token_item":"","institution_name":bank})).unwrap();
        db.0.db.execute("INSERT INTO accounts(account_id,item_id,name,updated_at) VALUES(?1,?2,?1,'old')", [name, item.as_str()]).unwrap();
    }
    let file = |name: &str| sources::parse_csv("Date,Name,Amount\n2026-01-01,Shop,-1\n",
        &json!({"date":"Date","description":"Name","amount":"Amount"}), name, "USD", Value::Null).unwrap();
    let error = load_file(&db.0, &file("daily"), "USD", None).unwrap_err();
    assert!(error.contains("more than one account") && error.ends_with("exactly: “DAILY”, “Daily”."), "{error}");
    assert_eq!(db.0.counts().unwrap()["transactions"], 0);
    for name in ["Daily", "DAILY"] {
        assert_eq!(db.load(&file(name))["added"], 1);
        let rows: i64 = db.0.db.query_row("SELECT count(*) FROM transactions WHERE account_id=?", [name], |r| r.get(0)).unwrap();
        assert_eq!(rows, 1);
    }
}

#[test]
fn a_two_digit_year_read_as_four_digits_is_refused() {
    let read = |format: &str| sources::parse_csv("Date,Name,Amount\n06/01/26,Shop,-1\n",
        &json!({"date":"Date","description":"Name","amount":"Amount","date_format":format}), "Daily", "USD", Value::Null);
    assert!(read("%m/%d/%Y").unwrap_err().contains("no usable date"));
    assert_eq!(read("%m/%d/%y").unwrap()["transactions"][0]["date"], "2026-06-01");
}
