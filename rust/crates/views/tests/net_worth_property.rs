use rusqlite::Connection;
use serde_json::{json, Value};
use std::sync::Arc;
use views::{valuation, Config, Ctx, Fail, Source, View};

struct Fixture(Arc<View>);
impl Source for Fixture {
    fn view(&self) -> Result<Arc<View>, Fail> { Ok(self.0.clone()) }
}

fn generated(check: impl Fn(&Value, &[Value], i64, i64, bool)) {
    let mut seed = 0x5eed_1234_u64;
    for _ in 0..256 {
        let mut draw = || { seed ^= seed << 13; seed ^= seed >> 7; seed ^= seed << 17; seed };
        let types = [json!("depository"),json!("investment"),json!("credit"),json!("loan"),json!("other"),Value::Null,json!("unknown")];
        let accounts: Vec<Value> = (0..draw()%24).map(|i| {
            let ty = &types[(draw()%7) as usize];
            let balance = if draw()%4 == 0 { Value::Null } else { json!((draw()%200_000_000) as i64 - 10_000) };
            json!({"account_id":format!("a{i}"),"name":"Same name","type":ty,"current_cents":balance})
        }).collect();
        let (asset,debt,linked) = ((draw()%100_000_000) as i64,(draw()%100_000_000) as i64,(draw()%100_000_000) as i64);
        let target = format!("a{}", draw()%(accounts.len() as u64+1));
        let deduped = accounts.iter().any(|a| a["account_id"] == target && ["credit","loan"].contains(&a["type"].as_str().unwrap_or("")) && a["current_cents"].is_i64());
        let expected_manual = debt + if deduped {0} else {linked};
        let hub = Connection::open_in_memory().unwrap();
        hub.execute_batch("CREATE TABLE taxonomy(id TEXT,sort INTEGER,label TEXT); CREATE TABLE assets(id INTEGER,balance_cents INTEGER); CREATE TABLE debts(id INTEGER,name TEXT,linked_account_id TEXT,balance_cents INTEGER); CREATE TABLE manual_valuations(kind TEXT,item_id INTEGER,date TEXT,balance_cents INTEGER);").unwrap();
        hub.execute("INSERT INTO assets VALUES(1,?1)",[asset]).unwrap();
        hub.execute("INSERT INTO debts VALUES(1,'Same name',?1,?2)",rusqlite::params![target,linked]).unwrap();
        hub.execute("INSERT INTO debts VALUES(2,'Same name',NULL,?1)",[debt]).unwrap();
        let source = Fixture(Arc::new(View::from_value(json!({"as_of":"2030-06-15","accounts":accounts}),&hub).unwrap()));
        let cfg = Config::default();
        let ctx = Ctx {src:&source,hub:&hub,money:&hub,today:money_core::Day::parse_iso("2030-06-15").unwrap(),cfg:&cfg};
        let v = valuation::current(&ctx).unwrap();
        check(&v, &accounts, asset, expected_manual, deduped);
    }
}

#[test]
fn served_totals_reconcile_generated_manual_and_linked_rows() {
    generated(|v, accounts, asset, manual, _| {
        let known_sum = |types: &[&str]| accounts.iter().filter(|a| types.contains(&a["type"].as_str().unwrap_or(""))).filter_map(|a| a["current_cents"].as_i64()).sum::<i64>();
        let assets = asset + known_sum(&["depository","investment"]);
        let debt = manual + known_sum(&["credit","loan"]);
        assert_eq!(v["net_worth"]["assets_cents"],assets);
        assert_eq!(v["net_worth"]["liabilities_cents"],debt);
        assert_eq!(v["net_worth"]["total_cents"],assets-debt);
    });
}

#[test]
fn served_debts_deduplicate_only_known_exact_linked_identity() {
    generated(|v, _, _, manual, deduped| {
        assert_eq!(v["net_worth"]["debts_cents"],manual);
        assert_eq!(v["debts"][0]["counted"],!deduped);
        assert_eq!(v["debts"][1]["counted"],true);
    });
}

#[test]
fn served_accounts_preserve_every_row_in_one_explicit_bucket() {
    generated(|v, accounts, _, _, _| {
        let rows = v["accounts"].as_array().unwrap();
        assert_eq!(rows.len(),accounts.len());
        let mut excluded = Vec::new();
        for (row,input) in rows.iter().zip(accounts) {
            let bucket = match input["type"].as_str() { Some("depository"|"investment") => "asset",Some("credit"|"loan") => "liability",_ => "unclassified" };
            let counted = bucket != "unclassified" && input["current_cents"].is_i64();
            assert_eq!(row["account_id"],input["account_id"]);
            assert_eq!(row["current_cents"],input["current_cents"]);
            assert_eq!(row["valuation_bucket"],bucket);
            assert_eq!(row["counted"],counted);
            if !counted { excluded.push(input["account_id"].clone()); }
        }
        assert_eq!(v["net_worth"]["excluded_account_ids"],json!(excluded));
        assert_eq!(v["net_worth"]["complete"],excluded.is_empty());
    });
}
