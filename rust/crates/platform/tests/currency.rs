use money_core::Day;
use platform::{bank::Store, file_import::Settings, intake::parsers, plugins::Host, query::Query};
use serde_json::{Value, json};
use std::fs;

const OFX: &str = "<OFX><STMTRS><CURDEF>EUR<BANKACCTFROM><ACCTID>euro</BANKACCTFROM>
<STMTTRN><DTPOSTED>20300601<TRNAMT>-4<FITID>coffee</STMTTRN>
<LEDGERBAL><BALAMT>100<DTASOF>20300601</LEDGERBAL></STMTRS></OFX>";

#[test]
fn statement_currency_reaches_intake_direct_import_and_dollar_totals() {
    let dir = std::env::temp_dir().join(format!("plainbook-currency-{}", std::process::id()));
    fs::create_dir_all(&dir).unwrap();
    let path = dir.join("statement.ofx");
    let mut cfg = hub_store::config::Config::from_env().unwrap();
    cfg.data_dir = dir.clone();
    cfg.money_db = dir.join("bank.sqlite");
    cfg.plugins.clear();
    let mut host = Host::start(&cfg, &[]);
    let parse = |host: &mut Host, currency| {
        let options = parsers::Options {currency, ..Default::default()};
        parsers::parse("ofx", &path, OFX.as_bytes(), &options, host)
    };
    let parsed = parse(&mut host, None).unwrap();
    assert_eq!(parsed["currency"], "EUR");
    assert_eq!(parsed["rows"][0]["currency"], "EUR");
    assert!(parse(&mut host, Some("USD".into())).is_err());
    assert_eq!(parsed["observed_at"], "2030-06-01");
    let missing = OFX.replace("<CURDEF>EUR", "");
    assert!(platform::sources::parse_ofx(&missing, "", "", Value::Null).is_err());
    assert!(platform::sources::parse_ofx(&missing, "", "EUR", Value::Null).is_ok());

    let settings = Settings::from_options(&[("path".into(), path.display().to_string())].into()).unwrap();
    fs::write(&path, OFX).unwrap();
    settings.sync(&cfg.money_db).unwrap();
    let store = Store::open(&cfg.money_db).unwrap();
    let currency: String = store.db.query_row("SELECT currency FROM balances", [], |r| r.get(0)).unwrap();
    assert_eq!(currency, "EUR");
    fs::write(&path, OFX.replace("EUR", "USD")).unwrap();
    assert!(settings.sync(&cfg.money_db).is_err());
    fs::write(&path, OFX.replace("EUR", "USD").replace("euro", "dollar")).unwrap();
    settings.sync(&cfg.money_db).unwrap();
    store.db.execute("UPDATE accounts SET type='depository',subtype='checking'", []).unwrap();
    let hub = hub_store::hubdb::open(&dir.join("hub.sqlite"), true).unwrap();
    let stores = rebuild::Stores {money: &store.db, hub: &hub};
    let day = Day::parse_iso("2030-06-01").unwrap();
    // Totals leave the euro account out, as the app does. Asking for its total alone is refused.
    let query = Query::new(&hub, &store.db, &json!([{"data_type":"transactions","mode":"read","redaction":"full"}]), day).unwrap();
    assert_eq!(query.transaction_summary(&json!({})).unwrap()["value"], -400);
    let euro: String = store.db.query_row("SELECT account_id FROM transactions WHERE currency='EUR'", [], |r| r.get(0)).unwrap();
    assert!(query.transaction_summary(&json!({"account": euro})).is_err());
    // A legacy file may have EUR transactions and a balance incorrectly labeled USD.
    for code in [json!("EUR"), Value::Null, json!("ZZZ"), json!("USD")] {
        let changed = store.db.execute(
            "UPDATE balances SET currency=? WHERE account_id IN (SELECT account_id FROM transactions WHERE currency='EUR')",
            [code.as_str()],
        ).unwrap();
        assert_eq!(changed, 1);
        let data = rebuild::rebuild_value(&stores, day, false).unwrap();
        let accounts = data["accounts"].as_array().unwrap();
        let nw = views::engine::net_worth(accounts, 0);
        assert_eq!(nw["total_cents"], 10000);
        assert_eq!(nw["complete"], false);
        assert_eq!(data["safe"]["available_cents"], 10000);
        assert_eq!(data["safe"]["complete"], false);
        assert_eq!(data["safe"]["safe_cents"], Value::Null);
        assert_eq!(data["safe"]["account_ids"], json!([data["txns"][0]["account_id"]]));
        assert_eq!(data["safe"]["excluded_account_ids"].as_array().unwrap().len(), 1);
        assert_eq!(data["txns"].as_array().unwrap().len(), 1);
        assert_eq!(data["txns"][0]["currency"], "USD");
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn csv_currency_conflicts_do_not_become_dollars() {
    let parse = |text: &str| {
        platform::sources::parse_csv(
            text,
            &json!({"date":"Date","description":"Description","amount":"Amount"}),
            "cash", "", Value::Null,
        )
    };
    let rows = "Date,Description,Amount,Currency\n2030-06-01,Coffee,-4,EUR\n";
    assert_eq!(parse(rows).unwrap()["currency"], "EUR");
    assert!(parse(&format!("{rows}2030-06-02,Tea,-3,USD\n")).is_err());
    assert!(parse("Date,Description,Amount\n2030-06-01,Coffee,-€4\n").is_err());
}
