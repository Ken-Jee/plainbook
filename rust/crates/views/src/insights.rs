use crate::engine::fmt;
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

/// A typical month or income under $100 is too thin to compare against.
const MIN_BASE_CENTS: i64 = 10000;

fn plural(n: usize, one: &str, many: &str) -> String {
    format!("{n} {}", if n == 1 { one } else { many })
}

/// Each insight: a short `title` (the headline), `figures` (the numbers behind it, for a visual), the full `text`,
/// a `basis` and a `link` to the evidence.
pub fn insights(v: &View) -> Vec<Value> {
    let (d, tax, as_of) = (&v.d, &v.tax, v.as_of);
    let ts = d.at("ts");
    let safe = d.at("safe");
    let mut out = Vec::new();
    let cur = ts.at("current");
    let day = as_of.ymd().2;
    if safe.at("complete") == &json!(true) && safe.is("bills_count") {
        let n = safe.i("bills_count");
        let after = safe.i("safe_cents");
        let until = if safe.is("payday_known") { "payday" } else { "14 days" };
        out.push(json!({"kind": "cash",
            "title": if after >= 0 { format!("{} left after bills", fmt(after)) } else { format!("{} short for bills", fmt(-after)) },
            "text": format!("{n} bill{} ({}) come out before {}; cash after them is {}.",
            if n > 1 { "s" } else { "" }, fmt(safe.i("bills_cents")),
            if safe.is("payday_known") { "payday" } else { "the 14-day mark" }, fmt(after)),
            "figures": {"bills_cents": safe.i("bills_cents"), "count": n, "after_cents": after, "until": until},
            "link": "#/bills", "basis": safe.at("basis"), "estimate": safe.get("estimates").map_or(0, crate::py::int) > 0}));
    }
    let tot = ts.at("totals");
    if tot.is("typical_cents") && tot.i("typical_cents") >= MIN_BASE_CENTS && day >= 5 && !tot.at("projection_cents").is_null() {
        let (proj, typ) = (tot.i("projection_cents"), tot.i("typical_cents"));
        let diff = pct(proj, typ);
        if diff.abs() >= 8 {
            out.push(json!({"kind": "pace", "title": format!("On pace for {}", fmt(proj)),
                "text": format!("At this pace the month lands near {}, {}% {} a typical month ({}).",
                fmt(proj), diff.abs(), if diff > 0 { "above" } else { "below" }, fmt(typ)),
                "figures": {"so_far_cents": tot.i("this_month_cents"), "projection_cents": proj, "typical_cents": typ},
                "link": "#/spend", "basis": ts.at("basis").at("projection"), "estimate": true}));
        }
    }
    let nodes = ts.at("nodes").as_object();
    let mut movers: Vec<(i64, &str, i64, i64)> = Vec::new();
    for (nid, n) in nodes.into_iter().flatten() {
        let exp = n.at("typical_to_day_cents");
        // by-day comparisons are noise in the first days of a month or with under 3 months to compare
        if exp.is_null() || !FLEX_ROLES.contains(&n.s("role")) || n.i("depth") == 0 || day < 5 || n.i("typical_months") < 3 {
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
        out.push(json!({"kind": "mover",
            "title": format!("{}: {} {} than usual", n.s("label"), fmt(diff.abs()), if *diff > 0 { "more" } else { "less" }),
            "text": format!("{} is {} {} its usual by day {day} ({} so far; a typical month had {} by this day).",
            n.s("label"), fmt(diff.abs()), if *diff > 0 { "above" } else { "below" }, fmt(n.i("this_month_cents")), fmt(*expected)),
            "figures": {"category": nid, "so_far_cents": n.i("this_month_cents"), "usual_cents": expected, "day": day},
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
        let ti = tot.i("typical_income_cents");
        // income under $100, or under half the bills, means paychecks are not being seen: a share of it would mislead
        if fixed != 0 && ti >= MIN_BASE_CENTS && fixed <= 2 * ti {
            let share = round_half_even((100 * fixed) as f64 / ti as f64);
            out.push(json!({"kind": "load", "title": format!("Bills take {share}% of income"),
                "text": format!("Fixed bills, subscriptions and debt payments take about {share}% of a typical month's income ({} of {}).",
                fmt(fixed), fmt(ti)), "figures": {"bills_cents": fixed, "income_cents": ti}, "link": "#/spend",
                "basis": "typical = median of recent full months, for both sides; shown only when typical income is $100 or more and at least half the bills",
                "estimate": false}));
        }
    }
    let rec = arr(d, "recurring");
    let (subs, yearly, unknown) = crate::recurring::counted_subs(v);
    if subs > unknown {
        let monthly = yearly.div_euclid(12);
        out.push(json!({"kind": "subs", "title": format!("Subscriptions: {} a month", fmt(monthly)),
            "text": format!("{subs} subscription{} up to {} a month ({} a year){}.", if subs > 1 { "s add" } else { " adds" }, fmt(monthly), fmt(yearly),
                if unknown > 0 { format!(", with {unknown} amount{} unavailable", if unknown > 1 { "s" } else { "" }) } else { String::new() }),
            "figures": {"count": subs, "monthly_cents": monthly, "yearly_cents": yearly, "unknown_count": unknown},
            "link": "#/bills?view=subs", "basis": "active subscriptions seen in the bank or added by you; a free trial counts once it ends", "estimate": false}));
    }
    let since60 = as_of.add_days(-75).expect("a date").iso();
    let fresh = rec.iter().find(|r| r.is("active") && r.s("kind") != "income" && r.s("first_seen") >= since60.as_str());
    let changed = rec.iter().find(|r| r.is("active") && r.is("price_change"));
    let fs = crate::py::fstr;
    if let Some(r) = fresh {
        out.push(json!({"kind": "new", "title": format!("New repeat charge: {}", fs(r.at("merchant"))),
            "text": format!("New recurring charge: {} ({} {}), first seen {}.",
            fs(r.at("merchant")), fmt(r.i("typical_cents")), fs(r.at("cadence")), fs(r.at("first_seen"))),
            "figures": {"amount_cents": r.i("typical_cents"), "cadence": r.at("cadence"), "first_seen": r.at("first_seen")},
            "link": format!("#/merchant?key={}", r.get("merchant_key").map_or(String::new(), fs)),
            "basis": "a merchant that started repeating in the last 75 days", "estimate": false}));
    }
    if let Some(r) = changed {
        let pc = r.at("price_change");
        let (f, t) = (pc.i("from_cents"), pc.i("to_cents"));
        out.push(json!({"kind": "changed", "title": format!("{} went {} {}%", fs(r.at("merchant")), if t > f { "up" } else { "down" }, pct(t, f).abs()),
            "text": format!("{} changed from {} to {} ({}{}%).",
            fs(r.at("merchant")), fmt(f), fmt(t), if t > f { "+" } else { "" }, pct(t, f)),
            "figures": {"from_cents": f, "to_cents": t},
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
        out.push(json!({"kind": "fees", "title": format!("Fees and interest: {}", fmt(total)),
            "text": format!("Fees and interest cost {} in the last 90 days ({}).", fmt(total), plural(fees.len(), "charge", "charges")),
            "figures": {"total_cents": total, "count": fees.len(), "days": 90},
            "link": "#/category?id=fees", "basis": "charges in Fees & interest, last 90 days", "estimate": false}));
    }
    out
}

pub fn insights_route(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    Ok(Value::Array(insights(&v)))
}
