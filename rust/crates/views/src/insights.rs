use crate::engine::{counts_as_due, fmt, is_subscription};
use crate::py::{round_half_even, Get};
use crate::tax::Taxonomy;
use crate::{Ctx, Res, View};
use serde_json::{json, Value};

const FLEX_ROLES: &[&str] = &["essential", "discretionary", "fees", "unsorted"];

fn arr<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.at(k).as_array().map(Vec::as_slice).unwrap_or(&[])
}

fn pct(a: i64, b: i64) -> i64 {
    if b == 0 { 0 } else { round_half_even(100.0 * (a as f64 / b as f64 - 1.0)) }
}

fn role_of<'a>(t: &'a Value, tax: &'a Taxonomy) -> &'a str {
    let r = t.s("role");
    if !r.is_empty() {
        return r;
    }
    tax.role(t.at("category").as_str().filter(|c| !c.is_empty()).unwrap_or("other"))
}

pub fn insights(v: &View) -> Vec<Value> {
    let (d, tax, as_of) = (&v.d, &v.tax, v.as_of);
    let ts = d.at("ts");
    let safe = d.at("safe");
    let mut out = Vec::new();
    let cur = ts.at("current");
    let day = as_of.ymd().2;
    if safe.at("complete") == &json!(true) && safe.is("bills_count") {
        let n = safe.i("bills_count");
        out.push(json!({"kind": "cash", "text": format!("{n} bill{} ({}) come out before {}; cash after them is {}.",
            if n > 1 { "s" } else { "" }, fmt(safe.i("bills_cents")),
            if safe.is("payday_known") { "payday" } else { "the 14-day mark" }, fmt(safe.i("safe_cents"))),
            "link": "#/bills", "basis": safe.at("basis"), "estimate": safe.get("estimates").map_or(0, crate::py::int) > 0}));
    }
    let tot = ts.at("totals");
    if tot.is("typical_cents") && day >= 5 && !tot.at("projection_cents").is_null() {
        let (proj, typ) = (tot.i("projection_cents"), tot.i("typical_cents"));
        let diff = pct(proj, typ);
        if diff.abs() >= 8 {
            out.push(json!({"kind": "pace", "text": format!("At this pace the month lands near {}, {}% {} a typical month ({}).",
                fmt(proj), diff.abs(), if diff > 0 { "above" } else { "below" }, fmt(typ)),
                "link": "#/spend", "basis": ts.at("basis").at("projection"), "estimate": true}));
        }
    }
    let nodes = ts.at("nodes").as_object();
    let mut movers: Vec<(i64, &str, i64, i64)> = Vec::new();
    for (nid, n) in nodes.into_iter().flatten() {
        let exp = n.at("typical_to_day_cents");
        if exp.is_null() || !FLEX_ROLES.contains(&n.s("role")) || n.i("depth") == 0 {
            continue;
        }
        let expected = n.i("typical_to_day_cents");
        let diff = n.i("this_month_cents") - expected;
        if expected >= 2000 && (diff.abs() as f64) >= f64::max(2500.0, 0.3 * expected as f64) {
            movers.push((diff.abs(), nid.as_str(), diff, expected));
        }
    }
    movers.sort_by(|a, b| b.cmp(a));
    let typical_to_day = ts.at("basis").at("typical_to_day");
    for (_, nid, diff, expected) in movers.iter().take(2) {
        let n = &ts.at("nodes")[*nid];
        out.push(json!({"kind": "mover", "text": format!("{} is {} {} its usual by day {day} ({} so far; a typical month had {} by this day).",
            n.s("label"), fmt(diff.abs()), if *diff > 0 { "above" } else { "below" }, fmt(n.i("this_month_cents")), fmt(*expected)),
            "link": format!("#/category?id={nid}&month={}", crate::py::fstr(cur)),
            "basis": format!("usual by day {day} = {}", crate::py::fstr(typical_to_day)), "estimate": false}));
    }
    if tot.is("typical_income_cents") {
        let fixed: i64 = nodes
            .into_iter()
            .flatten()
            .map(|(_, n)| n)
            .filter(|n| n.i("depth") == 0 && matches!(n.s("role"), "fixed" | "subscription" | "debt"))
            .map(|n| n.i("typical_cents"))
            .sum();
        if fixed != 0 {
            let ti = tot.i("typical_income_cents");
            let share = round_half_even((100 * fixed) as f64 / ti as f64);
            out.push(json!({"kind": "load", "text": format!("Fixed bills, subscriptions and debt payments take about {share}% of a typical month's income ({} of {}).",
                fmt(fixed), fmt(ti)), "link": "#/spend", "basis": "typical = median of recent full months, for both sides", "estimate": false}));
        }
    }
    let rec = arr(d, "recurring");
    let subs: Vec<&Value> = rec.iter().filter(|r| is_subscription(r) && r.is("active") && counts_as_due(r)).collect();
    if !subs.is_empty() {
        let monthly = subs.iter().map(|r| r.i("yearly_cents")).sum::<i64>().div_euclid(12);
        out.push(json!({"kind": "subs", "text": format!("{} subscriptions add up to {} a month ({} a year).", subs.len(), fmt(monthly), fmt(monthly * 12)),
            "link": "#/bills?view=subs", "basis": "active recurring charges with a steady amount", "estimate": false}));
    }
    let since60 = as_of.add_days(-75).expect("a date").iso();
    let fresh = rec.iter().find(|r| r.is("active") && r.s("kind") != "income" && r.s("first_seen") >= since60.as_str());
    let changed = rec.iter().find(|r| r.is("active") && r.is("price_change"));
    let fs = crate::py::fstr;
    if let Some(r) = fresh {
        out.push(json!({"kind": "new", "text": format!("New recurring charge: {} ({} {}), first seen {}.",
            fs(r.at("merchant")), fmt(r.i("typical_cents")), fs(r.at("cadence")), fs(r.at("first_seen"))),
            "link": format!("#/merchant?key={}", r.get("merchant_key").map_or(String::new(), fs)),
            "basis": "a merchant that started repeating in the last 75 days", "estimate": false}));
    }
    if let Some(r) = changed {
        let pc = r.at("price_change");
        let (f, t) = (pc.i("from_cents"), pc.i("to_cents"));
        out.push(json!({"kind": "changed", "text": format!("{} changed from {} to {} ({}{}%).",
            fs(r.at("merchant")), fmt(f), fmt(t), if t > f { "+" } else { "" }, pct(t, f)),
            "link": format!("#/merchant?key={}", r.get("merchant_key").map_or(String::new(), fs)),
            "basis": "median of the last 3 charges vs the 3 before", "estimate": false}));
    }
    let since = as_of.add_days(-90).expect("a date").iso();
    let fees: Vec<&Value> = arr(d, "txns")
        .iter()
        .filter(|t| role_of(t, tax) == "fees" && t.i("amount_cents") < 0 && t.s("date") >= since.as_str())
        .collect();
    if !fees.is_empty() {
        let total = -fees.iter().map(|t| t.i("amount_cents")).sum::<i64>();
        out.push(json!({"kind": "fees", "text": format!("Fees and interest cost {} in the last 90 days ({} charges).", fmt(total), fees.len()),
            "link": "#/category?id=fees", "basis": "charges in Fees & interest, last 90 days", "estimate": false}));
    }
    out
}

pub fn insights_route(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    Ok(Value::Array(insights(&v)))
}
