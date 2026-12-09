//! Deposits that look like a paycheck when none is set. Twin of `moneyhub_oss/paysuggest.py`.

use crate::Error;
use crate::engine::{self, CadDays};
use crate::planner;
use crate::py::{self, Py};
use crate::tx;
use money_core::Day;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};

pub const PAY_WORDS: &[&str] = &["payroll", "salary", "wages", "wage", "adp", "gusto", "paychex", "trinet", "justworks", "rippling",
    "paylocity", "paycom", "dayforce", "ceridian", "insperity", "dir dep", "direct dep", "direct deposit"];
pub const NOT_PAY_WORDS: &[&str] = &["transfer", "tfr", "trf", "xfer", "zelle", "venmo", "cash app", "cashapp", "paypal", "apple cash",
    "payment received", "refund", "return", "reversal", "interest", "dividend", "atm", "mobile", "edeposit", "branch", "cashback",
    "rewards", "tax ref", "irs"];
const CADENCES: [&str; 3] = ["weekly", "biweekly", "monthly"];
pub const PICK_CADENCES: [&str; 4] = ["weekly", "biweekly", "semimonthly", "monthly"];
const PICK_DAYS: i64 = 120;
const PICK_LIMIT: usize = 100;
const PICK_SKIP: [&str; 2] = ["transfer.own", "transfer.card_payment"];
const STEADY_SHARE: f64 = 0.25;
const STEADY_LAST: usize = 6;
pub const INCOME_CATEGORY: &str = "income.pay";

fn words(text: &str) -> HashSet<String> {
    let low = text.to_lowercase();
    let toks: Vec<&str> = low.split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit())).filter(|w| !w.is_empty()).collect();
    let mut out: HashSet<String> = toks.iter().map(|w| w.to_string()).collect();
    out.extend(toks.windows(2).map(|w| format!("{} {}", w[0], w[1])));
    out
}

fn any_of(ws: &HashSet<String>, list: &[&str]) -> bool {
    list.iter().any(|w| ws.contains(*w))
}

fn maybe_pay(t: &Value) -> bool {
    let role = engine::role_of(t);
    matches!(role.as_ref(), "income" | "unsorted") || t.s("category") == "transfer"
}

fn series_as_pay(key: &str, items: &[&Value], as_of: Day, min_occ: usize) -> Result<Option<Value>, Error> {
    let as_pay: Vec<Value> = items.iter().map(|t| {
        let mut v = (*t).clone();
        v["category"] = json!(INCOME_CATEGORY);
        v["role"] = json!("income");
        v
    }).collect();
    let txs = tx::view(as_pay.iter());
    let refs: Vec<&tx::Tx> = txs.iter().collect();
    engine::series(key, true, &refs, &[], as_of, min_occ, false)
}

fn oldest_first(items: &mut [&Value]) {
    items.sort_by(|a, b| (a.s("date"), a.s("transaction_id")).cmp(&(b.s("date"), b.s("transaction_id"))));
}

/// The paycheck these deposits (oldest first) make: who pays, how often, the usual amount and the next payday.
/// `cadence` is the rhythm found in them; with `chosen` it is the one the user picked and is taken as given.
pub fn offer(key: &str, items: &[&Value], as_of: Day, cadence: &str, chosen: bool) -> Result<Option<Value>, Error> {
    let dates: Vec<Day> = items.iter().map(|t| py::day_of(t.at("date"))).collect::<Result<_, _>>()?;
    let (cad, days) = if chosen {
        (cadence.to_string(), if cadence == "semimonthly" { vec![15, 31] } else { vec![] })
    } else {
        planner::pay_cadence(&dates, Some(cadence))?
    };
    let last = *dates.last().ok_or(Error::Py("IndexError"))?;
    let Some(mut nxt) = engine::first_on_or_after(last, &cad, &CadDays::Ints(days.clone()), py::add_days(last.max(as_of), 1)?)? else {
        return Ok(None);
    };
    if engine::ROLL_BACK_CADENCES.contains(&cad.as_str()) {
        nxt = engine::prior_business_day(nxt)?;
    }
    let amts: Vec<i64> = items[items.len().saturating_sub(8)..].iter().map(|t| t.i("amount_cents")).collect();
    let typical = py::median(amts.iter().copied())?.trunc();
    let approx = amts.len() < 2 || (amts[amts.len() - 1] - amts[amts.len() - 2]).abs() > 100;
    let deposits: Vec<Value> = items[items.len().saturating_sub(STEADY_LAST)..].iter().rev()
        .map(|t| json!({"date": t.s("date").get(..10).unwrap_or(t.s("date")), "amount_cents": t.at("amount_cents")}))
        .collect();
    let latest = items[items.len() - 1];
    Ok(Some(json!({"merchant_key": key, "series_key": format!("{key}|in"), "label": planner::pay_label(latest.at("merchant"), Some(latest)),
        "cadence": planner::cadence_text_ints(&cad, &days)?, "next": nxt.iso(), "last": last.iso(), "amount_cents": typical,
        "approx": approx, "count": items.len(), "first": dates[0].iso(), "deposits": deposits,
        "basis": format!("{} deposits since {}, {}; the amount is the median of the last {}", items.len(), dates[0].iso(), cad, amts.len())})))
}

/// A deposit the user might tick as a paycheck: money in, settled and whole, not a move between their own accounts or a card payment.
pub fn pickable(t: &Value) -> bool {
    t.i("amount_cents") > 0 && !t.t("pending") && !t.t("split_of") && !PICK_SKIP.contains(&t.s("category"))
        && matches!(engine::role_of(t).as_ref(), "income" | "unsorted" | "transfer")
}

/// Recent deposits, newest first, to tick the paychecks among; and the paycheck the ticked ones make. Twin of
/// paysuggest.picks: the rhythm, amount and next payday come from the ticks by `offer`; with no clear rhythm the user's
/// `cadence` is used, and only then.
pub fn picks(txns: &[Value], as_of: Day, ids: &[String], cadence: Option<&str>) -> Result<Value, Error> {
    let can: Vec<&Value> = txns.iter().filter(|t| pickable(t)).collect();
    let since = py::add_days(as_of, -PICK_DAYS)?.iso();
    let mut recent: Vec<&Value> = can.iter().copied().filter(|t| t.s("date").get(..10).unwrap_or(t.s("date")) >= since.as_str()).collect();
    oldest_first(&mut recent);
    let rows: Vec<Value> = recent.iter().rev().take(PICK_LIMIT).map(|t| json!({"id": t.at("transaction_id"),
        "date": t.s("date").get(..10).unwrap_or(t.s("date")), "amount_cents": t.at("amount_cents"),
        "label": planner::pay_label(t.at("merchant"), Some(t)), "merchant_key": t.at("merchant_key")})).collect();
    let want: HashSet<&str> = ids.iter().map(String::as_str).collect();
    let mut got: Vec<&Value> = can.iter().copied().filter(|t| want.contains(t.s("transaction_id"))).collect();
    if got.is_empty() {
        return Ok(json!({"deposits": rows, "pick": null}));
    }
    oldest_first(&mut got);
    let keys: HashSet<&str> = got.iter().map(|t| t.s("merchant_key")).collect();
    if keys.len() > 1 {
        return Ok(json!({"deposits": rows, "pick": {"payers": keys.len(), "rhythm": false, "offer": null, "label": null, "amount_cents": null}}));
    }
    let key = got[0].s("merchant_key");
    let s = series_as_pay(key, &got, as_of, 2)?;
    let rhythm = s.as_ref().is_some_and(|s| CADENCES.contains(&s.s("cadence")));
    let o = match (&s, cadence) {
        (Some(s), _) if rhythm => offer(key, &got, as_of, s.s("cadence"), false)?,
        (_, Some(c)) if PICK_CADENCES.contains(&c) => offer(key, &got, as_of, c, true)?,
        _ => None,
    };
    let latest = got[got.len() - 1];
    let typical = py::median(got[got.len().saturating_sub(8)..].iter().map(|t| t.i("amount_cents")))?.trunc();
    Ok(json!({"deposits": rows, "pick": {"payers": 1, "rhythm": rhythm, "offer": o, "label": planner::pay_label(latest.at("merchant"), Some(latest)),
        "amount_cents": typical}}))
}

/// One payer's deposits on a regular payday, steady in amount and still arriving, best first. Each is what the
/// planner shows once the user says yes: the deposits become income.pay and pay_series reads them like any paycheck.
pub fn suggest(txns: &[Value], as_of: Day, skip: &HashSet<String>) -> Result<Vec<Value>, Error> {
    let mut order: Vec<&str> = Vec::new();
    let mut groups: HashMap<&str, Vec<&Value>> = HashMap::new();
    for t in txns {
        if t.i("amount_cents") > 0 && !t.t("pending") && !t.t("split_of") {
            let k = t.s("merchant_key");
            groups.entry(k).or_insert_with(|| {
                order.push(k);
                Vec::new()
            }).push(t);
        }
    }
    let mut out: Vec<Value> = Vec::new();
    for key in order {
        if skip.contains(&format!("{key}|in")) {
            continue;
        }
        let mut items = groups.remove(key).unwrap_or_default();
        items.sort_by(|a, b| a.s("date").cmp(b.s("date")));
        let latest = *items.last().expect("group");
        let ws = words(&format!("{} {} {}", latest.s("merchant"), latest.s("name"), latest.s("merchant_name")));
        let payroll = any_of(&ws, PAY_WORDS);
        if !maybe_pay(latest) || (any_of(&ws, NOT_PAY_WORDS) && !payroll) {
            continue;
        }
        let Some(s) = series_as_pay(key, &items, as_of, 3)? else { continue };
        if !s.t("active") || !CADENCES.contains(&s.s("cadence")) || s.c("typical_cents") < planner::PAY_FLOOR_CENTS {
            continue;
        }
        let recent: Vec<i64> = items[items.len().saturating_sub(STEADY_LAST)..].iter().map(|t| t.i("amount_cents")).collect();
        let mid = py::median(recent.iter().copied())?.f();
        let steady = recent.iter().filter(|&&a| (a as f64 - mid).abs() <= STEADY_SHARE * mid).count();
        if !payroll && 3 * steady < 2 * recent.len() {
            continue;
        }
        if let Some(mut o) = offer(key, &items, as_of, s.s("cadence"), false)? {
            o["payroll_words"] = json!(payroll);
            out.push(o);
        }
    }
    out.sort_by(|a, b| {
        (!a.t("payroll_words"), -a.i("amount_cents"), a.s("merchant_key")).cmp(&(!b.t("payroll_words"), -b.i("amount_cents"), b.s("merchant_key")))
    });
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dep(day: &str, cents: i64, name: &str, cat: &str) -> Value {
        json!({"transaction_id": format!("{name}{day}"), "account_id": "chk", "date": day, "amount_cents": cents, "name": name,
            "merchant_name": null, "pending": false, "merchant": name, "merchant_key": name.to_lowercase(), "category": cat,
            "role": engine::default_tax().role(cat)})
    }

    fn every(days: i64, n: i64, last: Day, cents: i64, name: &str, cat: &str) -> Vec<Value> {
        (0..n).map(|i| dep(&py::add_days(last, -days * (n - 1 - i)).unwrap().iso(), cents, name, cat)).collect()
    }

    #[test]
    fn a_transfer_labelled_biweekly_payer_is_pay_and_people_and_own_accounts_are_not() {
        let as_of = Day::parse_iso("2030-06-15").unwrap();
        let fri = Day::parse_iso("2030-06-14").unwrap();
        let mut txns = every(14, 9, fri, 198_000, "Northwind Deposit", "transfer");
        txns.extend(every(14, 9, fri, 60_000, "Transfer from Jordan Lee", "transfer"));
        txns.extend(every(14, 9, fri, 50_000, "Zelle Cr Jordan Lee", "transfer"));
        txns.extend(every(14, 9, fri, 90_000, "Shares", "transfer.own"));
        txns.extend(every(7, 12, Day::parse_iso("2030-02-01").unwrap(), 104_000, "Kestrel Group Deposit", "transfer"));
        let got = suggest(&txns, as_of, &HashSet::new()).unwrap();
        assert_eq!(got.len(), 1, "{got:?}");
        assert_eq!((got[0].s("label"), got[0].s("cadence"), got[0].s("next"), got[0].i("amount_cents")),
            ("Northwind", "biweekly", "2030-06-28", 198_000));
        let skip: HashSet<String> = ["northwind deposit|in".to_string()].into();
        assert!(suggest(&txns, as_of, &skip).unwrap().is_empty());
    }

    #[test]
    fn ticked_deposits_make_the_paycheck_and_one_tick_asks_how_often() {
        let as_of = Day::parse_iso("2030-06-15").unwrap();
        let fri = Day::parse_iso("2030-06-14").unwrap();
        let mut txns = every(14, 6, fri, 198_000, "Northwind Deposit", "transfer");
        txns.extend(every(14, 6, fri, 90_000, "Shares", "transfer.own"));
        let ids: Vec<String> = txns[2..6].iter().map(|t| t.s("transaction_id").to_string()).collect();
        let p = picks(&txns, as_of, &ids, None).unwrap();
        assert_eq!(p["deposits"].as_array().unwrap().len(), 6, "own-account moves are not offered");
        assert_eq!(p["deposits"][0]["date"], json!("2030-06-14"));
        let o = &p["pick"]["offer"];
        assert_eq!((o.s("label"), o.s("cadence"), o.s("next"), o.i("amount_cents")), ("Northwind", "biweekly", "2030-06-28", 198_000));
        let one = picks(&txns, as_of, &ids[..1], None).unwrap();
        assert_eq!((one["pick"]["rhythm"].clone(), one["pick"]["offer"].clone()), (json!(false), Value::Null));
        let chosen = picks(&txns, as_of, &ids[..1], Some("monthly")).unwrap();
        assert_eq!(chosen["pick"]["offer"].s("cadence"), "monthly");
        assert_eq!(picks(&txns, as_of, &ids, Some("monthly")).unwrap()["pick"]["offer"].s("cadence"), "biweekly", "a clear rhythm wins");
    }

    #[test]
    fn the_payer_reads_like_a_merchant_and_a_typed_name_stays() {
        for (name, want) in [("Deposit - BRAMBLE BRAMBLE DEPOSIT", "Bramble"), ("Direct Deposit from Acme Corp", "Acme Corp"),
            ("JOHNSON & JOHNSON DIRECT DEP", "Johnson & Johnson"), ("ACME CORP PAYROLL", "Acme Corp Payroll"), ("DEPOSIT", "Deposit")] {
            let t = json!({"name": name, "merchant_name": null});
            assert_eq!(planner::pay_label(&Value::from(engine::clean_merchant(Some(name), None)), Some(&t)), json!(want), "{name}");
        }
        let typed = json!("Deposit Bramble Bramble Deposit");
        assert_eq!(planner::pay_label(&typed, Some(&json!({"name": "BRAMBLE", "merchant_name": null}))), typed);
    }
}
