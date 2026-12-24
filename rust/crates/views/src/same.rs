//! Accounts that may have come in twice: over two connections, or by a connection and a file.
use crate::db::Row;
use crate::py::Get;
use serde_json::{json, Value};

/// The four digits a text ends in: "Checking (1234)" or a whole account number.
fn last4(text: &str) -> Option<&str> {
    let text = text.trim_end_matches(|c: char| !c.is_alphanumeric());
    let digits = text.len() - text.trim_end_matches(|c: char| c.is_ascii_digit()).len();
    (digits >= 4).then(|| &text[text.len() - 4..])
}

/// "TD Bank, N.A. + Chase" is the banks "td" and "chase". One SimpleFIN connection can hold several.
fn banks(name: &str) -> Vec<String> {
    name.split(" + ").map(|bank| {
        bank.to_lowercase().split(|c: char| !c.is_alphanumeric()).filter(|w| !["", "bank", "the", "n", "a", "na"].contains(w)).collect::<String>()
    }).filter(|bank| !bank.is_empty() && bank != "importedstatement").collect()
}

pub fn same_accounts(accounts: &[Value], items: &[Row]) -> Value {
    let digits = |a: &Value, env: &str| {
        // A file import names an account by its number when the file has no name for it.
        let number = if env == "file" && !a.s("account_id").starts_with("file_") { a.s("account_id") } else { "" };
        [a.text("mask"), a.text("name"), a.text("official_name"), number].into_iter().find_map(last4).map(str::to_owned)
    };
    let seen: Vec<_> = accounts.iter().filter(|a| !a.is("currency_excluded")).filter_map(|a| {
        let item = items.iter().find(|i| i.s("item_id") == a.s("item_id"))?;
        Some((a, item.text("env"), banks(item.text("institution_name")), digits(a, item.text("env"))?))
    }).collect();
    let differ = |a: &Value, b: &Value, key: &str| ![a.text(key), b.text(key)].iter().any(|v| ["", "unknown"].contains(v)) && a.text(key) != b.text(key);
    let mut out = Vec::new();
    for (n, (b, env, theirs, four)) in seen.iter().enumerate() {
        let twin = seen[..n].iter().find(|(a, _, ours, other)| {
            // A bank linked again inside SimpleFIN stays in the same connection, with a new ID for each account.
            let linked = if a.s("item_id") == b.s("item_id") { *env == "simplefin" && a.text("name") == b.text("name") } else { ours.iter().any(|bank| theirs.contains(bank)) };
            linked && other == four && !differ(a, b, "type") && !differ(a, b, "subtype")
        });
        if let Some((a, ..)) = twin {
            out.push(json!({"last4": four, "account_ids": [a.at("account_id"), b.at("account_id")], "names": [a.at("name"), b.at("name")]}));
        }
    }
    Value::Array(out)
}

#[test]
fn finds_an_account_that_came_in_twice() {
    // `moneyhub_oss/connections.py` runs the same cases.
    let cases: Vec<Value> = serde_json::from_str(include_str!("../../../../tests/data/same-accounts.json")).unwrap();
    for case in cases {
        let items: Vec<Row> = case["items"].as_array().unwrap().iter().map(|i| i.as_object().unwrap().clone()).collect();
        let got = same_accounts(case["accounts"].as_array().unwrap(), &items);
        let ids: Vec<&Value> = got.as_array().unwrap().iter().map(|s| &s["account_ids"]).collect();
        assert_eq!(json!(ids), case["same"], "{}", case["what"]);
    }
}
