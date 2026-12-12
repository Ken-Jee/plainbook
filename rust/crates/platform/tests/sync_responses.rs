use platform::sources;
use serde_json::json;

#[test]
fn simplefin_requires_account_lists_and_usable_rows() {
    let parse = |body| sources::simplefin(&body, "item", "2030-06-01");
    assert!(parse(json!({"connections":[]})).is_ok());
    let account = json!({"id":"a","currency":"USD","balance":"10","transactions":[]});
    let payload = |a| json!({"connections":[{"accounts":[a]}]});
    assert!(parse(payload(account.clone())).is_ok());
    for bad in [json!({}), json!({"connections":[{}]}), payload(json!({"id":"a","balance":"10"}))] {
        assert!(parse(bad).is_err());
    }
    for row in [
        json!({"id":"p","amount":"","pending":true,"posted":0}),
        json!({"amount":"-4","posted":1234}),
        json!({"id":"p","amount":true,"posted":1234}),
        json!({"id":"p","amount":"-4","posted":"bad"}),
    ] {
        let mut bad = account.clone();
        bad["transactions"] = json!([row]);
        assert!(parse(payload(bad)).is_err());
    }
}

#[test]
fn simplefin_accepts_balances_but_only_reconciles_explicit_lists() {
    let quiet = json!({"id":"a","name":"Savings","balance":"10","balance-date":123456,"currency":"USD"});
    let active = json!({"id":"b","balance":"20","currency":"USD","transactions":[]});
    for body in [
        json!({"accounts":[quiet, active], "errors":[]}),
        json!({"connections":[{"conn_id":"1"}],"accounts":[quiet,active]}),
        json!({"connections":[{"accounts":[quiet,active]}]}),
    ] {
        let got = sources::simplefin(&body, "item", "2030-06-01").unwrap();
        assert_eq!(got["accounts"][0]["balances"]["current"], "10");
        assert_eq!(got["listed_accounts"], json!(["b"]));
    }
    let mut bad = quiet;
    bad["transactions"] = serde_json::Value::Null;
    assert!(sources::simplefin(&json!({"accounts":[bad]}), "item", "2030-06-01").is_err());
}

#[test]
fn invalid_plaid_rows_cannot_be_saved_as_changes() {
    let valid = json!({"transaction_id":"t","account_id":"a","date":"2030-06-01","amount":4.00});
    assert!(sources::plaid_transaction(&valid, "i").is_ok());
    for (key, value) in [("transaction_id", json!(" ")), ("account_id", json!("")),
                         ("date", json!("2030-02-31")), ("amount", json!(true))] {
        let mut bad = valid.clone();
        bad[key] = value;
        assert!(sources::plaid_transaction(&bad, "i").is_err());
    }
}
