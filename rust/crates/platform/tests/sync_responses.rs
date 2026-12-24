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
fn a_simplefin_list_left_out_is_an_empty_one() {
    let quiet = json!({"id":"a","name":"Savings","balance":"10","balance-date":123456,"currency":"USD"});
    let active = json!({"id":"b","balance":"20","currency":"USD","transactions":[]});
    for body in [
        json!({"accounts":[quiet, active], "errors":[]}),
        json!({"connections":[{"conn_id":"1"}],"accounts":[quiet,active]}),
        json!({"connections":[{"accounts":[quiet,active]}]}),
    ] {
        let got = sources::simplefin(&body, "item", "2030-06-01").unwrap();
        assert_eq!(got["accounts"][0]["balances"]["current"], "10");
        assert_eq!((got["accounts"].as_array().unwrap().len(), &got["transactions"], &got["unread"]), (2, &json!([]), &json!([])));
    }
    let mut bad = quiet;
    bad["transactions"] = serde_json::Value::Null;
    assert!(sources::simplefin(&json!({"accounts":[bad]}), "item", "2030-06-01").is_err());
}

fn ids(got: &serde_json::Value) -> Vec<&str> {
    got["accounts"].as_array().unwrap().iter().map(|a| a["account_id"].as_str().unwrap()).collect()
}

#[test]
fn one_simplefin_account_that_cannot_be_read_leaves_the_others() {
    let account = |id| json!({"id":id,"name":id,"conn_id":"1","currency":"USD","balance":"10","transactions":[]});
    let with = |key: &str, value| { let mut bad = account("b"); bad[key] = value; bad };
    let mut no_id = account("b");
    no_id.as_object_mut().unwrap().remove("id");
    for bad in [vec![no_id], vec![json!(null)], vec![with("balance", json!("n/a"))], vec![with("transactions", json!(null))],
                vec![with("transactions", json!([{"id":"x","posted":1234,"amount":""}]))], vec![account("b"), account("b")]] {
        let list = [vec![account("a")], bad.clone(), vec![account("c")]].concat();
        for body in [json!({"accounts":list}), json!({"connections":[{"accounts":list}]})] {
            let got = sources::simplefin(&body, "item", "2030-06-01").unwrap();
            assert_eq!(ids(&got), ["a", "c"], "{bad:?}");
            let note = sources::simplefin_reported(&body, &[], got["unread"].as_array().unwrap()).0.unwrap();
            let who = if bad[0].is_null() { "One account" } else { "b" };
            assert_eq!(note, format!("SimpleFIN: {who}: incomplete data was left out. The next sync tries again."));
        }
        assert!(sources::simplefin(&json!({"accounts":bad}), "item", "2030-06-01").is_err(), "nothing is left to save");
    }
    let got = sources::simplefin(&json!({"connections":[{"name":"Lost"},{"accounts":[account("a")]}]}), "item", "2030-06-01").unwrap();
    assert_eq!((ids(&got), &got["unread"][0]["name"]), (vec!["a"], &json!("Lost")));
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

#[test]
fn simplefin_errors_name_the_accounts_they_touch() {
    let accounts = [json!({"account_id":"a","conn_id":"1","name":"Checking"}), json!({"account_id":"b","conn_id":"2","name":"Card"}),
                    json!({"account_id":"old","conn_id":null,"name":"Old"})];
    let read = |body| sources::simplefin_reported(&body, &accounts, &[]);
    let names = |set: std::collections::BTreeSet<String>| set.into_iter().collect::<Vec<_>>().join(",");
    assert_eq!(read(json!({"errlist":[],"errors":[]})), (None, false, Default::default()));
    let (note, general, named) = read(json!({"connections":[{"conn_id":"2","name":"My Bank"}],
        "errlist":[{"code":"con.auth","conn_id":"2","msg":"Sign in\nagain\u{202e} secret=abc123"}]}));
    assert_eq!(note.unwrap(), "SimpleFIN: My Bank: Sign in again secret=[REDACTED]. Sign in to the bank on SimpleFIN's site, then sync again.");
    assert_eq!((general, names(named)), (false, "b,old".into()));
    let (note, general, named) = read(json!({"errlist":[{"code":"act.failed","account_id":"a","msg":"Try later"}]}));
    assert_eq!((note.unwrap(), general, names(named)), ("SimpleFIN: Checking: Try later. The next sync tries again.".into(), false, "a".into()));
    // Version 1 sends plain sentences that may be about any bank; a repeat of a known error is not news.
    let (note, general, _) = read(json!({"errors":["My Bank may need attention"]}));
    assert_eq!((note.unwrap(), general), ("SimpleFIN: My Bank may need attention. The next sync tries again.".into(), true));
    assert!(!read(json!({"errlist":[{"account_id":"a","msg":"x"}],"errors":["x"]})).1);
    // The same problem in other words, and a second one.
    assert!(!read(json!({"errlist":[{"account_id":"a","msg":"x"}],"errors":["Checking may need attention"]})).1);
    assert!(read(json!({"errlist":[{"account_id":"a","msg":"x"}],"errors":["Checking may need attention","The bridge is slow"]})).1);
    assert!(!read(json!({"errlist":[{"code":"gen.api","msg":"start-date is wrong"}]})).0.unwrap().contains("start-date"));
}
