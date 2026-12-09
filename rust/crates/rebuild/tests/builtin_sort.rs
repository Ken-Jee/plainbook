use rebuild::{engine, py::FastIndexMap};
use serde_json::{Value, json};

fn raw(name: &str, primary: Option<&str>) -> Value {
    json!({"transaction_id":"t1","account_id":"a","date":"2030-06-01","amount_cents":-1200,"name":name,"merchant_name":null,
        "pending":0,"category_primary":primary,"category_detailed":primary.map(|p| format!("{p}_OTHER"))})
}

fn sort(row: Value, merchants: Value, overrides: Value, rules: &[Value]) -> Value {
    let map = |v: Value| v.as_object().unwrap().iter().map(|(k, v)| (k.clone(), v.clone())).collect::<FastIndexMap<String, Value>>();
    engine::apply_overlays(vec![row], &map(merchants), &map(overrides), rules, engine::default_tax(), &Default::default()).remove(0)
}

fn cat(name: &str, inflow: bool) -> Option<String> {
    engine::builtin_category(Some(name), None, inflow, engine::default_tax())
}

#[test]
fn cleanup_names_known_merchants_and_drops_noise() {
    for (name, want) in [("Pos Debit- 1234 1234 Earnin Xy", "Earnin"), ("Pos Debit 1234 Amazon Mktplace Pm Amzn.com/bill", "Amazon"),
                         ("Pos Debit 1234 Dd *doordash Mcdon", "DoorDash"), ("Pos Debit 1234 Github, Inc. +18005550100", "GitHub"),
                         ("Pos Debit 1234 Uber * Eats Pending", "Uber Eats"), ("MCDONALD'S F1234", "McDonald's"),
                         ("Pos Debit 1234 Zqx Widgets +18005550100 Pending", "Zqx Widgets"), ("SQ *ZQX TEA HOUSE OAKLAND CA", "Zqx Tea House Oakland"),
                         ("Zqx Dine In", "Zqx Dine in")] {
        assert_eq!(engine::clean_merchant(Some(name), None), want, "{name}");
    }
    assert_eq!(engine::merchant_key(Some("AMAZON MKTPL*AB12"), Some("Amazon.com")), "amazon com");
}

#[test]
fn patterns_heuristics_and_longest_match() {
    for (name, want) in [("Zelle Debit", "transfer.p2p"), ("ZELLE TO ZQX PIZZA", "transfer.p2p"), ("Pos Debit- 1234 1234 Earnin Ie", "transfer.advance"),
                         ("Pos Debit 1234 Coinbase", "transfer"), ("Zqx's Chinese Cu", "dining.restaurants"), ("UBER *EATS", "dining.delivery"),
                         ("UBER *TRIP", "transport.rideshare"), ("PIZZA HUT 0042", "dining.fast_food"), ("LOWES FOODS #12", "groceries"),
                         ("PAYPAL *NETFLIX", "subscriptions.media.streaming"), ("Pos Debit 1234 Wawa 5145", "transport.gas")] {
        assert_eq!(cat(name, false).as_deref(), Some(want), "{name}");
    }
    assert_eq!(cat("STARBUCKS REFUND", true), None);
    assert_eq!(cat("ZELLE CREDIT", true).as_deref(), Some("transfer.p2p"));
    for name in ["ZQX HOLDINGS LLC", "EARNINGS TRANSFER ZQX", "SHELLFISH ZQX", ""] {
        assert_eq!(cat(name, false), None, "{name}");
    }
}

#[test]
fn builtin_yields_to_the_bank_and_to_your_choices() {
    let amazon = || raw("Pos Debit 1234 Amazon Mktplace Pm Amzn.com/bill", Some("OTHER"));
    let t = sort(amazon(), json!({}), json!({}), &[]);
    assert_eq!((t["category"].as_str(), t["category_source"].as_str(), &t["confirmed"], t["merchant"].as_str(), t["merchant_key"].as_str()),
               (Some("shopping.online"), Some("builtin"), &json!(false), Some("Amazon"), Some("amazon")));
    let t = sort(raw("AMAZON MKTPL*AB12", Some("FOOD_AND_DRINK")), json!({}), json!({}), &[]);
    assert_eq!(t["category_source"], "plaid");
    assert_eq!(sort(raw("ZQX HOLDINGS LLC", Some("OTHER")), json!({}), json!({}), &[])["category"], "other");
    assert_eq!(sort(amazon(), json!({}), json!({"t1": {"category": "fun"}}), &[])["category_source"], "edit");
    assert_eq!(sort(amazon(), json!({}), json!({}), &[json!({"pattern": "amazon", "field": "any", "category": "tech.gadgets"})])["category_source"], "rule");
    assert_eq!(sort(amazon(), json!({"amazon": {"category": "household"}}), json!({}), &[])["category_source"], "merchant");
    let model = json!({"amazon": {"category": "household", "source": "model", "confidence": 0.9, "confirmed": 0}});
    assert_eq!(sort(amazon(), model, json!({}), &[])["category_source"], "model");
}
