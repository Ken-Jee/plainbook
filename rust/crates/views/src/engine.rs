use crate::py::{truthy, Get};
use crate::tax::{Taxonomy, OUTFLOW_ROLES};
use crate::Fail;
use money_core::{Cents, Day};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::OnceLock;

pub const ENTRY_ACCOUNT: &str = "entry";
pub const ENTRY_PREFIX: &str = "entry:";
pub const SERIES_KINDS: &[&str] = &["bill", "subscription", "debt_payment"];

pub fn role_of(t: &Value) -> String {
    let r = t.s("role");
    if !r.is_empty() {
        return r.to_string();
    }
    let c = t.at("category").as_str().filter(|c| !c.is_empty()).unwrap_or("other");
    default_tax().role(c).to_string()
}

pub fn is_spend(t: &Value) -> bool {
    OUTFLOW_ROLES.contains(&role_of(t).as_str())
}

fn default_tax() -> &'static Taxonomy {
    static T: OnceLock<Taxonomy> = OnceLock::new();
    T.get_or_init(|| {
        Taxonomy::new(
            crate::tax::DEFAULT_NODES
                .iter()
                .enumerate()
                .map(|(k, (i, p, l, r))| crate::tax::Node {
                    id: i.to_string(),
                    parent_id: p.map(str::to_string),
                    label: l.to_string(),
                    role: r.map(str::to_string),
                    sort: k as i64,
                    archived: false,
                    merged_into: None,
                })
                .collect(),
        )
    })
}

pub fn counts_as_due(r: &Value) -> bool {
    if r.is("ended") {
        return false;
    }
    let st = r.at("status").as_str();
    if st == Some("cancelled") && r.is("charged_after_cancel") {
        return true;
    }
    !matches!(st, Some("notbill") | Some("cancelled"))
}

pub fn is_subscription(r: &Value) -> bool {
    r.at("kind").as_str() == Some("subscription")
}

pub fn month_of(d: &str) -> &str {
    d.get(..7).unwrap_or(d)
}

fn ym(m: &str) -> (i32, u32) {
    (m.get(..4).and_then(|s| s.parse().ok()).unwrap_or(0), m.get(5..7).and_then(|s| s.parse().ok()).unwrap_or(0))
}

pub fn prev_month(m: &str) -> String {
    let (y, mo) = ym(m);
    if mo == 1 { format!("{}-12", y - 1) } else { format!("{y}-{:02}", mo - 1) }
}

pub fn next_month(m: &str) -> String {
    let (y, mo) = ym(m);
    if mo == 12 { format!("{}-01", y + 1) } else { format!("{y}-{:02}", mo + 1) }
}

pub fn days_in_month(m: &str) -> u32 {
    let (y, mo) = ym(m);
    dim(y, mo)
}

pub fn dim(y: i32, m: u32) -> u32 {
    match m {
        2 if y % 4 == 0 && (y % 100 != 0 || y % 400 == 0) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

pub fn parse(d: &str) -> Day {
    Day::parse_iso(d.get(..10).unwrap_or(d)).expect("a stored date")
}

pub fn add_months(d: Day, n: i64) -> Result<Day, Fail> {
    let (y, m, dd) = d.ymd();
    let total = y as i64 * 12 + (m as i64 - 1) + n;
    let (y, m) = (total.div_euclid(12), total.rem_euclid(12) as u32 + 1);
    if !(1..=9999).contains(&y) {
        return Err(crate::pages::crash("ValueError"));
    }
    Day::from_ymd(y as i32, m, dd.min(dim(y as i32, m))).map_err(|_| crate::pages::crash("ValueError"))
}

pub fn next_due(due_day: i64, as_of: Day) -> Result<Day, Fail> {
    let last = dim(as_of.ymd().0, as_of.ymd().1) as i64;
    if due_day < 1 {
        return Err(crate::pages::crash("ValueError"));
    }
    let cand = as_of.with_day(due_day.min(last) as u32).unwrap();
    if cand >= as_of {
        return Ok(cand);
    }
    let first = add_months(as_of.with_day(1).unwrap(), 1)?;
    let (y, m, _) = first.ymd();
    Ok(first.with_day(due_day.min(dim(y, m) as i64) as u32).unwrap())
}

pub fn fmt(cents: i64) -> String {
    let (neg, dollars, c) = Cents(cents).parts();
    let sign = if neg { "−" } else { "" };
    if cents.unsigned_abs() >= 10000 {
        let up = c > 50 || (c == 50 && dollars % 2 == 1);
        format!("{sign}${}", group(dollars + up as u64))
    } else {
        format!("{sign}${}.{:02}", group(dollars), c)
    }
}

pub fn group(n: u64) -> String {
    let s = n.to_string();
    let mut out = String::new();
    for (i, ch) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

pub fn daily_balances(current: i64, txns: &[&Value], as_of: Day, days: usize, credit: bool) -> Vec<(String, i64)> {
    let sign = if credit { -1 } else { 1 };
    let mut by_day: HashMap<Day, i64> = HashMap::new();
    for t in txns {
        if t.is("pending") {
            continue;
        }
        *by_day.entry(parse(t.s("date"))).or_default() += t.i("amount_cents");
    }
    let mut out = Vec::with_capacity(days);
    let (mut bal, mut d) = (current, as_of);
    for _ in 0..days {
        out.push((d.iso(), bal));
        bal -= sign * by_day.get(&d).copied().unwrap_or(0);
        d = d.add_days(-1).expect("a date");
    }
    out.reverse();
    out
}

pub fn net_worth(accounts: &[Value], debts_cents: i64) -> Value {
    use rebuild::engine::dollar_account;
    let exclusions: Vec<_> = accounts.iter().filter_map(|a| {
        let mut reasons = Vec::new();
        if !matches!(a.s("type"), "depository" | "investment" | "credit" | "loan") { reasons.push("unclassified"); }
        if a.at("current_cents").as_i64().is_none() && !a.is("currency_excluded") {
            reasons.push("balance_unavailable");
        } else if !dollar_account(a) {
            reasons.push("unsupported_currency");
        }
        if reasons.is_empty() { None } else { Some(json!({"account_id":a.at("account_id"),"reasons":reasons})) }
    }).collect();
    let excluded: Vec<_> = exclusions.iter().map(|a| a.at("account_id").clone()).collect();
    let sum = |ty: &str| -> i64 { accounts.iter().filter(|a| dollar_account(a) && a.s("type") == ty).map(|a| a.i("current_cents")).sum() };
    let (cash, cards) = (sum("depository"), sum("credit"));
    let (investments, loans) = (sum("investment"), sum("loan"));
    json!({"complete":excluded.is_empty(),"exclusions":exclusions,"excluded_account_ids": excluded, "cash_cents": cash, "cards_cents": cards, "debts_cents": debts_cents, "bank_cents": cash - cards,
           "investments_cents": investments, "loans_cents": loans,
           "assets_cents": cash + investments, "liabilities_cents": cards + loans + debts_cents,
           "total_cents": cash + investments - cards - loans - debts_cents})
}

#[cfg(test)]
mod net_worth_tests {
    use super::*;
    #[test]
    fn missing_balance_is_distinct_from_an_excluded_currency() {
        let accounts = vec![
            json!({"type":"depository","currency":null,"current_cents":null}),
            json!({"type":"depository","currency":null,"current_cents":1000}),
            json!({"type":"depository","currency":"EUR","current_cents":null,"currency_excluded":true}),
        ];
        let result = net_worth(&accounts, 0);
        assert_eq!(result["total_cents"], 0);
        assert_eq!(result["exclusions"][0]["reasons"], json!(["balance_unavailable"]));
        assert_eq!(result["exclusions"][1]["reasons"], json!(["unsupported_currency"]));
        assert_eq!(result["exclusions"][2]["reasons"], json!(["unsupported_currency"]));
    }

    #[test]
    fn linked_assets_and_liabilities_include_overdrafts_and_credit_balances() {
        let accounts = vec![json!({"type":"depository","current_cents":-100}),
            json!({"type":"investment","current_cents":10000}),
            json!({"type":"credit","current_cents":-200}),
            json!({"type":"loan","current_cents":3000}),
            json!({"type":"other","current_cents":999999})];
        let result = net_worth(&accounts, 500);
        assert_eq!(result["total_cents"], 6600);
        assert_eq!(result["assets_cents"], 9900);
        assert_eq!(result["liabilities_cents"], 3300);
    }
}

/// The name of a transaction's account.
pub fn account_of(t: &Value, names: &HashMap<String, Value>) -> Value {
    let acct = t.s("account_id");
    match names.get(acct) {
        Some(n) if truthy(n) => n.clone(),
        _ if acct == ENTRY_ACCOUNT => Value::from("Your entries"),
        _ => Value::Null,
    }
}

pub fn txn_view(t: &Value, names: &HashMap<String, Value>, tax: &Taxonomy) -> Value {
    let acct = t.s("account_id");
    let account = account_of(t, names);
    let cat = t.s("category");
    json!({
        "id": t.at("transaction_id"), "account_id": t.at("account_id"), "account": account, "entry": acct == ENTRY_ACCOUNT,
        "date": t.at("date"), "amount_cents": t.at("amount_cents"), "merchant": t.at("merchant"), "merchant_key": t.at("merchant_key"),
        "category": t.at("category"), "category_label": tax.label(cat), "path": tax.path(cat), "role": t.at("role"),
        "category_source": t.at("category_source"), "confirmed": t.is("confirmed"), "pending": t.is("pending"), "note": t.at("note"),
        "channel": t.at("payment_channel"), "spend": is_spend(t), "split_of": t.at("split_of"), "superseded_by": t.at("superseded_by"), "tags": t.at("tags"),
    })
}

pub fn account_names(accounts: &[Value]) -> HashMap<String, Value> {
    accounts.iter().map(|a| (a.s("account_id").to_string(), a.at("name").clone())).collect()
}

pub fn next_cents(r: &Value, field: &str) -> Value {
    let n = r.at("next_cents");
    if n.is_null() { r.at(field).clone() } else { n.clone() }
}

pub fn proj_fields(r: &Value, out: &mut serde_json::Map<String, Value>) {
    let orig = if r.is("next_orig_date") { r.at("next_orig_date") } else { r.at("next_expected") };
    out.insert("key".into(), r.at("series_key").clone());
    out.insert("orig_date".into(), orig.clone());
    out.insert("rules".into(), if r.is("rules") { r.at("rules").clone() } else { json!([]) });
    out.insert("uncertain".into(), if r.is("uncertain") { r.at("uncertain").clone() } else { json!([]) });
    out.insert("cadence".into(), r.at("cadence").clone());
}

pub fn upcoming(rec: &[Value]) -> Vec<&Value> {
    let mut out: Vec<&Value> = rec
        .iter()
        .filter(|r| r.is("active") && r.is("next_expected") && r.s("kind") != "income" && r.get("counted").is_none_or(truthy))
        .collect();
    out.sort_by(|a, b| a.s("next_expected").cmp(b.s("next_expected")));
    out
}
