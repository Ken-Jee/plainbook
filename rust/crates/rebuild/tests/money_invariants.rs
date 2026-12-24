use money_core::Day;
use rebuild::{engine, py::FastIndexMap, tx};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};

fn next(seed: &mut u64) -> i64 {
    *seed ^= *seed << 13;
    *seed ^= *seed >> 7;
    *seed ^= *seed << 17;
    (*seed % 100_000) as i64 + 1
}

fn row(id: &str, amount: i64, category: &str) -> Value {
    json!({"transaction_id":id,"account_id":"synthetic-a","date":"2030-06-15","amount_cents":amount,
        "name":"Synthetic purchase","entry_category":category,"pending":false,"pending_transaction_id":null})
}

fn classify(rows: Vec<Value>) -> Vec<Value> {
    engine::apply_overlays(rows,&FastIndexMap::default(),&FastIndexMap::default(),&[],engine::default_tax(),&Default::default())
}

#[test]
fn generated_cent_rollups_reconcile_to_underlying_rows() {
    let mut seed = 0x5eed_cafe_u64;
    for _ in 0..128 {
        let values: Vec<i64> = (0..24).map(|_| next(&mut seed)).collect();
        let rows = classify(values.iter().enumerate().map(|(i, cents)| row(&format!("synthetic-{i}"),-*cents,if i%2==0 {"groceries"} else {"dining.coffee"})).collect());
        let totals = engine::true_spend(&tx::view(&rows),engine::default_tax(),Day::from_ymd(2030,6,15).unwrap()).unwrap();
        assert_eq!(totals["totals"]["this_month_cents"],values.iter().sum::<i64>());
        assert_eq!(totals["nodes"]["groceries"]["this_month_cents"],values.iter().step_by(2).sum::<i64>());
        assert_eq!(totals["nodes"]["dining"]["this_month_cents"],values.iter().skip(1).step_by(2).sum::<i64>());
        assert_eq!(totals["nodes"]["dining.coffee"]["this_month_cents"],totals["nodes"]["dining"]["this_month_cents"]);
    }
}

#[test]
fn generated_transfers_splits_refunds_and_posted_pairs_count_once() {
    let mut seed = 0x5eed_babe_u64;
    for _ in 0..128 {
        let (charge, posted, refund, transfer) = (next(&mut seed)+2,next(&mut seed),next(&mut seed),next(&mut seed));
        let mut pending = row("pending",-posted-7,"groceries");
        pending["pending"] = json!(true);
        let mut replacement = row("posted",-posted,"groceries");
        replacement["pending_transaction_id"] = json!("pending");
        let mut rows = classify(vec![row("purchase",-charge,"groceries"),row("refund",refund,"groceries"),row("out",-transfer,"transfer.internal"),row("in",transfer,"transfer.internal"),pending,replacement]);
        let splits = FastIndexMap::from_iter([("purchase".to_owned(),vec![json!({"part":1,"amount_cents":1,"category":"groceries"}),json!({"part":2,"amount_cents":charge-1,"category":"groceries"})])]);
        rows = engine::apply_splits(rows,&splits,&FastIndexMap::default(),engine::default_tax()).unwrap();
        let totals = engine::true_spend(&tx::view(&rows),engine::default_tax(),Day::from_ymd(2030,6,15).unwrap()).unwrap();
        assert_eq!(totals["totals"]["this_month_cents"],charge+posted-refund);
        assert_eq!(totals["transfers_by_month"]["2030-06"],0);
        let canonical = engine::merge_splits(&rows).unwrap();
        assert_eq!(canonical.iter().find(|r|r["transaction_id"]=="purchase").unwrap()["amount_cents"],-charge);
    }
}

#[test]
fn generated_rows_keep_one_identity_and_one_bucket_including_uncategorized() {
    let mut seed = 0x5eed_dead_u64;
    for count in 1..65 {
        let input: Vec<Value> = (0..count).map(|i|row(&format!("synthetic-{i}"),-next(&mut seed),if i%3==0 {"unmapped-synthetic"} else {"groceries"})).collect();
        let ids: HashSet<&str> = input.iter().map(|r|r["transaction_id"].as_str().unwrap()).collect();
        let output = classify(input.clone());
        assert_eq!(output.len(),input.len());
        assert_eq!(output.iter().map(|r|r["transaction_id"].as_str().unwrap()).collect::<HashSet<_>>(),ids);
        let mut buckets: HashMap<&str,usize> = HashMap::new();
        for row in &output {
            let category = row["category"].as_str().unwrap();
            assert!(!category.is_empty());
            *buckets.entry(category).or_default() += 1;
        }
        assert_eq!(buckets.values().sum::<usize>(),count);
        assert_eq!(buckets["other"],(count+2)/3);
    }
}
