//! tests/data/due-dates.json: the dates both programs must give. tests/test_due_dates.py reads the same table.
use money_core::Day;
use rebuild::{engine, planner, py, tx};
use serde_json::{Value, json};

fn table() -> Value {
    serde_json::from_str(include_str!("../../../../tests/data/due-dates.json")).unwrap()
}

fn day(s: &str) -> Day {
    Day::parse_iso(s).unwrap()
}

fn row(day: &str, cents: i64, pending: i64, category: &str, role: &str) -> Value {
    json!({"transaction_id": format!("{day}{cents}{pending}"), "account_id": "chk", "date": day, "amount_cents": cents, "merchant": "Oak",
        "merchant_key": "oak", "name": "OAK", "merchant_name": null, "category": category, "category_source": "app", "role": role, "pending": pending})
}

fn charge(day: &str, cents: i64, pending: i64) -> Value {
    row(day, -cents, pending, "rent", "fixed")
}

fn recurring(rows: &[Value], now: Day) -> Result<Vec<Value>, rebuild::Error> {
    engine::detect_recurring(rows, now)
}

#[test]
fn next_due_date() {
    for case in py::arr(&table()["bills"]) {
        let paid: Vec<Value> = py::arr(&case["paid"]).iter().map(|d| charge(d.as_str().unwrap(), 120000, 0)).collect();
        for (today, want) in case["days"].as_object().unwrap() {
            let rows = recurring(&paid, day(today)).unwrap();
            assert_eq!(rows.len(), 1, "{case}");
            assert_eq!(&json!([rows[0]["next_expected"], rows[0]["late"]]), want, "{} on {today}", case["name"]);
        }
    }
}

#[test]
fn next_payday() {
    for case in py::arr(&table()["pay"]) {
        let deposits: Vec<Value> = py::arr(&case["paid"]).iter().map(|d| row(d.as_str().unwrap(), 200000, 0, "income.pay", "income")).collect();
        for (today, want) in case["next"].as_object().unwrap() {
            let now = day(today);
            let found = recurring(&deposits, now).unwrap();
            let pay = planner::pay_series(&found, &tx::view(&deposits), &[], &Value::Null, now).unwrap();
            let proj = engine::project(py::arr(&pay["series"]), &[], now, now.add_days(60).unwrap()).unwrap();
            let days = planner::paydays(&proj, py::arr(&pay["active"]), now).unwrap();
            assert_eq!(&days[0]["date"], want, "{} on {today}", case["name"]);
        }
    }
}

#[test]
fn dates_after_a_move_and_over_short_months() {
    let filled = |base: Value, more: &Value| {
        let mut o = base.as_object().unwrap().clone();
        o.extend(more.as_object().unwrap().clone());
        Value::Object(o)
    };
    for case in py::arr(&table()["projected"]) {
        for (today, want) in case["days"].as_object().unwrap() {
            let now = day(today);
            let paid: Vec<Value> = case.get("paid").map_or(vec![], |p| py::arr(p).iter().map(|d| charge(d.as_str().unwrap(), 120000, 0)).collect());
            let listed: Vec<Value> = case.get("bill").map(|b| filled(json!({"id": 1, "label": "Rent", "amount_cents": 120000}), b)).into_iter().collect();
            let hand: Vec<Value> = case.get("pay").map(|b| filled(json!({"id": 1, "label": "Pay", "source": "hand", "active": 1}), b)).into_iter().collect();
            let mut series = planner::bill_series(&recurring(&paid, now).unwrap(), &listed, now).unwrap();
            series.extend(py::arr(&planner::pay_series(&[], &[], &hand, &Value::Null, now).unwrap()["series"]).to_vec());
            let rules: Vec<Value> = case.get("rule").into_iter().map(|r| json!({"id": 1, "series_key": series[0]["key"], "field": "day", "scope": r[0], "from_date": r[1], "value": r[2]})).collect();
            let found = engine::project(&series, &rules, now, now.add_days(220).unwrap()).unwrap().occurrences;
            let n = py::arr(want).len();
            let got: Vec<Value> = found.iter().take(n).map(|o| json!([o["date"], o["late"]])).collect();
            assert_eq!(&json!(got), want, "{} on {today}", case["name"]);
        }
    }
}

#[test]
fn pending_charge_of_the_bills_size_is_its_payment() {
    for bill in py::arr(&table()["pending"]) {
        for case in py::arr(&bill["cases"]) {
            let pending = case.get("pending").is_some();
            let extra = &case[if pending { "pending" } else { "posted" }];
            let mut rows: Vec<Value> = py::arr(&bill["paid"]).iter().map(|d| charge(d.as_str().unwrap(), 120000, 0)).collect();
            rows.push(charge(extra[0].as_str().unwrap(), extra[1].as_i64().unwrap(), pending as i64));
            for (today, want) in case["days"].as_object().unwrap() {
                let found = recurring(&rows, day(today)).unwrap();
                assert_eq!(&json!([found[0]["next_expected"], found[0]["late"]]), want, "{} on {today}", case["why"]);
            }
        }
    }
}

#[test]
fn a_pending_charge_pays_only_the_bill_nearest_its_size() {
    for case in py::arr(&table()["two_bills"]) {
        let now = day(case["today"].as_str().unwrap());
        let rows: Vec<Value> = [("paid", 0), ("pending", 1)]
            .iter()
            .flat_map(|(k, pending)| py::arr(&case[k]).iter().map(|c| row(c[0].as_str().unwrap(), -c[1].as_i64().unwrap(), *pending, "subscriptions.media", "subscription")).collect::<Vec<_>>())
            .collect();
        let found = recurring(&rows, now).unwrap();
        let next: serde_json::Map<String, Value> = found.iter().map(|r| (r["typical_cents"].to_string(), r["next_expected"].clone())).collect();
        assert_eq!(Value::Object(next), case["next"], "{}", case["name"]);
        let proj = engine::project(&planner::bill_series(&found, &[], now).unwrap(), &[], now, now.add_days(60).unwrap()).unwrap();
        let account = json!({"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": 10000, "available_cents": null});
        let safe = engine::safe_to_spend(&[account], &found, now, &proj, None, Some(day("2026-12-15")), None).unwrap();
        assert_eq!(safe["safe_cents"], case["safe_of_100_dollars"], "{}", case["name"]);
    }
}

#[test]
fn a_pending_bill_leaves_safe_to_spend_once() {
    let now = day("2026-12-05");
    let mut rows: Vec<Value> = py::arr(&table()["pending"][0]["paid"]).iter().map(|d| charge(d.as_str().unwrap(), 120000, 0)).collect();
    rows.push(charge("2026-12-05", 120000, 1));
    let found = recurring(&rows, now).unwrap();
    let proj = engine::project(&planner::bill_series(&found, &[], now).unwrap(), &[], now, now.add_days(60).unwrap()).unwrap();
    // null: the bank gives only the balance before the pending rent.
    for available in [json!(80000), Value::Null] {
        let account = json!({"account_id": "chk", "type": "depository", "subtype": "checking", "current_cents": 200000, "available_cents": available});
        let safe = engine::safe_to_spend(&[account], &found, now, &proj, None, Some(day("2026-12-15")), None).unwrap();
        assert_eq!((&safe["safe_cents"], &safe["bills"]), (&json!(80000), &json!([])), "available {available}");
    }
}
