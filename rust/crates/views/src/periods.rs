use crate::catbars::{self, bounds, month_bounds};
use crate::engine::{self, is_spend};
use crate::pages::{arr, date10, role_of_tax, rollup, round_div};
use crate::py::Get;
use crate::tax::{Taxonomy, OUTFLOW_ROLES};
use crate::{err, Ctx, Fail, Res, View, Q};
use indexmap::IndexMap;
use money_core::Day;
use serde_json::{json, Map, Value};
use std::collections::HashMap;

pub const KINDS: &[&str] = &["week", "month", "quarter", "year", "all"];
const BILL_ROLES: &[&str] = &["fixed", "subscription", "debt"];

fn tiles(kind: &str) -> usize {
    match kind {
        "quarter" => 9,
        _ => 12,
    }
}

const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

fn label(kind: &str, s: Day) -> String {
    let (y, m, d) = s.ymd();
    match kind {
        "week" => format!("{m}/{d}"),
        "month" => MONTHS[m as usize - 1].to_string(),
        "quarter" => format!("Q{} '{:02}", (m - 1) / 3 + 1, y % 100),
        _ => y.to_string(),
    }
}

fn day_before(d: Day) -> Result<Day, Fail> {
    d.add_days(-1).map_err(|_| Fail::Crash("OverflowError"))
}

fn windows(kind: &str, as_of: Day, data_start: Day) -> Result<Vec<(Day, Day)>, Fail> {
    let mut out = Vec::new();
    let (mut s, mut e) = bounds(kind, as_of)?;
    while e >= data_start {
        out.push((s, e));
        let p = day_before(s)?;
        (s, e) = bounds(kind, p)?;
    }
    out.reverse();
    Ok(out)
}

pub(crate) fn total(rolled: &IndexMap<String, i64>, tax: &Taxonomy) -> i64 {
    rolled.iter().filter(|(n, _)| tax.depth(n) == 0 && OUTFLOW_ROLES.contains(&tax.role(n))).map(|(_, v)| v).sum()
}

pub fn daily_cumulative(v: &View) -> Value {
    let tax = &v.tax;
    let rows: Vec<&Value> = arr(&v.d["txns"]).iter().filter(|t| is_spend(t)).collect();
    let cur = v.as_of.with_day(1).unwrap();
    let prev = cur.add_days(-1).unwrap().with_day(1).unwrap();
    let cum = |start: Day, last_day: i64| -> Vec<i64> {
        let m = start.month();
        let mut per_day: HashMap<i64, IndexMap<String, i64>> = HashMap::new();
        for t in &rows {
            let ds = t.s("date");
            if ds.get(..7) == Some(m.as_str()) {
                let dd: i64 = ds.get(8..10).and_then(|x| x.parse().ok()).unwrap_or(0);
                if dd <= last_day {
                    *per_day.entry(dd).or_default().entry(t.s("category").to_string()).or_default() += -t.i("amount_cents");
                }
            }
        }
        let mut out = Vec::new();
        let mut run = 0;
        for d in 1..=last_day {
            if let Some(x) = per_day.get(&d) {
                run += total(&rollup(x, tax), tax);
            }
            out.push(run);
        }
        out
    };
    json!({"this": cum(cur, v.as_of.ymd().2 as i64), "last": cum(prev, engine::days_in_month(&prev.month()) as i64),
           "days": engine::days_in_month(&cur.month())})
}

pub fn shown_totals(rows: &[&Value], tax: &Taxonomy) -> Value {
    let spent: i64 = -rows.iter().filter(|t| is_spend(t)).map(|t| t.i("amount_cents")).sum::<i64>();
    let income: i64 = rows.iter().filter(|t| role_of_tax(t, tax) == "income").map(|t| t.i("amount_cents")).sum();
    json!({"count": rows.len(), "spent_cents": spent, "income_cents": income})
}

struct Win {
    rolled: IndexMap<String, i64>,
    spend: i64,
    income: i64,
}

struct Charge<'a> {
    date: &'a str,
    cents: i64,
    category: &'a str,
    spend: bool,
    income: bool,
}

/// The transactions up to today by date, so a window reads only its own days.
struct ByDate<'a>(Vec<Charge<'a>>);

impl<'a> ByDate<'a> {
    fn new(rows: &[&'a Value], tax: &Taxonomy) -> Self {
        let mut all: Vec<Charge> = rows
            .iter()
            .map(|t| Charge { date: date10(t), cents: t.i("amount_cents"), category: t.s("category"), spend: is_spend(t), income: role_of_tax(t, tax) == "income" })
            .collect();
        all.sort_by_key(|c| c.date);
        ByDate(all)
    }

    fn window(&self, tax: &Taxonomy, s: Day, e: Day, as_of: Day) -> Win {
        let (a, b) = (s.iso(), e.min(as_of).iso());
        let days = &self.0[self.0.partition_point(|c| c.date < a.as_str())..];
        let days = &days[..days.partition_point(|c| c.date <= b.as_str())];
        let mut leaf: IndexMap<String, i64> = IndexMap::new();
        for c in days.iter().filter(|c| c.spend) {
            match leaf.get_mut(c.category) {
                Some(x) => *x -= c.cents,
                None => { leaf.insert(c.category.to_string(), -c.cents); }
            }
        }
        let rolled = rollup(&leaf, tax);
        let income = days.iter().filter(|c| c.income).map(|c| c.cents).sum();
        let spend = total(&rolled, tax);
        Win { rolled, spend, income }
    }
}

/// Spending by top category, all spending, and income between two days, added up as on the Spending page.
pub fn spent_between(rows: &[&Value], tax: &Taxonomy, s: Day, e: Day, as_of: Day) -> (Vec<(String, i64)>, i64, i64) {
    let w = ByDate::new(rows, tax).window(tax, s, e, as_of);
    let mut top: Vec<_> = w.rolled.into_iter().filter(|(n, v)| *v != 0 && tax.depth(n) == 0 && OUTFLOW_ROLES.contains(&tax.role(n))).collect();
    top.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    (top, w.spend, w.income)
}

pub fn month_spend(txns: &[Value], tax: &Taxonomy, as_of: Day, months: &[String]) -> Vec<(String, i64)> {
    let ao = as_of.iso();
    let rows: Vec<&Value> = txns.iter().filter(|t| date10(t) <= ao.as_str()).collect();
    let by_date = ByDate::new(&rows, tax);
    let mut ms: Vec<&String> = months.iter().collect();
    ms.sort();
    ms.dedup();
    let mut out = Vec::new();
    for m in ms {
        let Ok(d) = Day::parse_iso(&format!("{m}-01")) else { continue };
        let (s, e) = month_bounds(d);
        out.push((m.clone(), by_date.window(tax, s, e, as_of).spend));
    }
    out
}

fn slim(t: &Value, tax: &Taxonomy) -> Value {
    json!({"id": t.at("transaction_id"), "date": date10(t), "merchant": t.at("merchant"), "merchant_key": t.at("merchant_key"),
        "category": t.at("category"), "category_label": tax.label(t.s("category")), "amount_cents": t.at("amount_cents"),
        "pending": t.is("pending")})
}

fn largest(rows: &[&Value], tax: &Taxonomy, bills: bool) -> Vec<Value> {
    let mut s: Vec<&Value> = rows.to_vec();
    s.sort_by_key(|t| t.i("amount_cents"));
    let mut seen: Vec<Value> = Vec::new();
    let mut out = Vec::new();
    for t in s {
        if !bills && BILL_ROLES.contains(&tax.role(t.s("category"))) {
            continue;
        }
        let k = crate::py::or(t.at("merchant_key"), t.at("merchant")).clone();
        if seen.contains(&k) {
            continue;
        }
        seen.push(k);
        out.push(slim(t, tax));
        if out.len() == 5 {
            break;
        }
    }
    out
}

pub fn figures(kind: &str, txns: &[Value], tax: &Taxonomy, as_of: Day, at: Option<Day>) -> Result<Value, Fail> {
    let n = tiles(kind);
    let ao = as_of.iso();
    let rows: Vec<&Value> = txns.iter().filter(|t| date10(t) <= ao.as_str()).collect();
    if rows.is_empty() {
        return Ok(json!({"kind": kind, "tiles": [], "selected": null, "empty": true}));
    }
    let data_start = Day::parse_iso(rows.iter().map(|t| date10(t)).min().unwrap()).map_err(|_| Fail::Crash("ValueError"))?;
    let tile_kind = if kind == "all" { "year" } else { kind };
    let every = windows(tile_kind, as_of, data_start)?;
    let mut i = every.len() - 1;
    if let (Some(at), true) = (at, kind != "all") {
        let s0 = bounds(kind, at)?.0;
        match every.iter().position(|(s, _)| *s == s0) {
            Some(j) => i = j,
            None => return Err(err(404, "no such period in the bank data")),
        }
    }
    let wins: &[(Day, Day)] = if i + n >= every.len() { &every[every.len().saturating_sub(n)..] } else { &every[(i + 1).saturating_sub(n)..i + 1] };
    let spend_rows: Vec<&Value> = rows.iter().copied().filter(|t| is_spend(t)).collect();
    let by_date = ByDate::new(&rows, tax);
    let wf = |s: Day, e: Day| by_date.window(tax, s, e, as_of);
    let mut tiles_out = Vec::new();
    for (s, e) in wins {
        let f = wf(*s, *e);
        tiles_out.push(json!({"start": s.iso(), "end": e.iso(), "label": label(tile_kind, *s), "partial": *e >= as_of,
            "selected": kind == "all" || (*s, *e) == every[i], "spend_cents": f.spend, "income_cents": f.income}));
    }
    let (sel, months_txt, cat_all) = if kind == "all" {
        let sel = wf(data_start, as_of);
        let months = catbars::months_between(&data_start.month(), &as_of.month());
        let mtot: i64 = months.iter().map(|m| { let (s, e) = month_bounds(Day::parse_iso(&format!("{m}-01")).unwrap()); wf(s, e).spend }).sum();
        let mt = json!({"from": data_start.iso(), "months": months.len(),
            "avg_cents": if months.is_empty() { Value::Null } else { Value::from(round_div(mtot, months.len() as i64)) }});
        let ca = catbars::all_time_nodes(&rows, tax, as_of);
        (sel, Some(mt), ca)
    } else {
        let (s, e) = every[i];
        (wf(s, e), None, Map::new())
    };
    let rolled = &sel.rolled;
    let mut buckets: Vec<Map<String, Value>> = Vec::new();
    for b in tax.buckets() {
        let rb = rolled.get(&b).copied().unwrap_or(0);
        if !OUTFLOW_ROLES.contains(&tax.role(&b)) || rb == 0 {
            continue;
        }
        let mut kids: Vec<(i64, Value)> = tax
            .kids(Some(&b))
            .into_iter()
            .filter_map(|k| { let c = rolled.get(&k).copied().unwrap_or(0); (c != 0).then(|| (c, json!({"id": k, "label": tax.label(&k), "cents": c}))) })
            .collect();
        kids.sort_by_key(|(c, _)| -c);
        let mut m = Map::new();
        m.insert("id".into(), Value::from(b.clone()));
        m.insert("label".into(), Value::from(tax.label(&b)));
        m.insert("role".into(), Value::from(tax.role(&b)));
        m.insert("bill".into(), Value::from(BILL_ROLES.contains(&tax.role(&b))));
        m.insert("cents".into(), Value::from(rb));
        m.insert("kids".into(), Value::Array(kids.into_iter().map(|(_, v)| v).collect()));
        m.insert("avg_month_cents".into(), cat_all.get(&b).map(|x| x.at("average_cents").clone()).unwrap_or(Value::Null));
        buckets.push(m);
    }
    buckets.sort_by_key(|b| -b.i("cents"));
    let tot = sel.spend;
    for b in &mut buckets {
        let share = if tot != 0 { Value::from(crate::py::round_to(b.i("cents") as f64 / tot as f64, 4)) } else { Value::from(0) };
        b.insert("share".into(), share);
    }
    let (ra, rb) = if kind == "all" { (data_start.iso(), as_of.iso()) } else { (every[i].0.iso(), every[i].1.min(as_of).iso()) };
    let in_range = |t: &Value| { let d = date10(t); ra.as_str() <= d && d <= rb.as_str() };
    let mut by_bucket: HashMap<String, Vec<&Value>> = HashMap::new();
    for t in spend_rows.iter().copied().filter(|t| in_range(t)) {
        let anc = tax.ancestors(t.s("category"));
        let k = anc.first().cloned().unwrap_or_else(|| t.s("category").to_string());
        by_bucket.entry(k).or_default().push(t);
    }
    let sort_new = |v: &mut Vec<&Value>| v.sort_by(|a, b| b.s("date").cmp(a.s("date")));
    for b in &mut buckets {
        let mut rws = by_bucket.get(b.s("id")).cloned().unwrap_or_default();
        sort_new(&mut rws);
        b.insert("count".into(), Value::from(rws.len()));
        b.insert("rows".into(), Value::Array(rws.iter().take(40).map(|t| json!({"id": t.at("transaction_id"), "date": date10(t),
            "merchant": t.at("merchant"), "merchant_key": t.at("merchant_key"), "category": t.at("category"),
            "category_label": tax.label(t.s("category")), "amount_cents": t.at("amount_cents"), "pending": t.is("pending")})).collect()));
    }
    let mut period_rows: Vec<&Value> = spend_rows.iter().copied().filter(|t| in_range(t)).collect();
    sort_new(&mut period_rows);
    let mut freq: IndexMap<String, Vec<&Value>> = IndexMap::new();
    let visits = crate::pages::merge_splits(&period_rows);  // a split charge is one visit, at what was paid
    for t in visits.iter().map(|t| &**t) {
        if t.i("amount_cents") < 0 {
            let k = crate::py::or(crate::py::or(t.at("merchant_key"), t.at("merchant")), &Value::Null);
            let k = if crate::py::truthy(k) { crate::py::fstr(k) } else { "?".into() };
            freq.entry(k).or_default().push(t);
        }
    }
    let mut frequent: Vec<(i64, i64, Value)> = freq
        .iter()
        .filter(|(_, v)| v.len() >= 2)
        .map(|(k, v)| {
            let tot: i64 = -v.iter().map(|x| x.i("amount_cents")).sum::<i64>();
            (v.len() as i64, tot, json!({"merchant": v[0].at("merchant"), "merchant_key": k, "count": v.len(), "total_cents": tot,
                "avg_cents": round_div(tot, v.len() as i64)}))
        })
        .collect();
    frequent.sort_by_key(|a| (-a.0, -a.1));
    let bills_cents: i64 = buckets.iter().filter(|b| b.is("bill")).map(|b| b.i("cents")).sum();
    let mut out = Map::new();
    out.insert("kind".into(), Value::from(kind));
    out.insert("tiles".into(), Value::Array(tiles_out));
    out.insert("spend_cents".into(), Value::from(tot));
    out.insert("income_cents".into(), Value::from(sel.income));
    out.insert("net_cents".into(), Value::from(sel.income - tot));
    out.insert("buckets".into(), Value::Array(buckets.into_iter().map(Value::Object).collect()));
    out.insert("as_of".into(), Value::from(as_of.iso()));
    out.insert("bills_cents".into(), Value::from(bills_cents));
    // The week list is added up and sorted by amount on screen, so it needs every row.
    let listed = if kind == "week" { period_rows.len() } else { 60 };
    out.insert("rows".into(), Value::Array(period_rows.iter().take(listed).map(|t| slim(t, tax)).collect()));
    out.insert("row_count".into(), Value::from(period_rows.len()));
    out.insert("largest".into(), Value::Array(largest(&period_rows, tax, true)));
    out.insert("largest_nobills".into(), Value::Array(largest(&period_rows, tax, false)));
    out.insert("frequent".into(), Value::Array(frequent.into_iter().take(5).map(|x| x.2).collect()));
    if kind == "all" {
        let mt = months_txt.unwrap();
        out.insert("all".into(), mt.clone());
        out.insert("avg_month_cents".into(), mt["avg_cents"].clone());
    } else {
        let (s, e) = every[i];
        out.insert("start".into(), Value::from(s.iso()));
        out.insert("end".into(), Value::from(e.iso()));
        out.insert("label".into(), Value::from(label(kind, s)));
        out.insert("partial".into(), Value::from(e >= as_of));
        out.insert("current".into(), Value::from(i == every.len() - 1));
        if i > 0 {
            let (ps, pe) = every[i - 1];
            let to = if e <= as_of { pe } else { ps.add_days(as_of.days_since(s)).map_err(|_| Fail::Crash("OverflowError"))?.min(pe) };
            out.insert("prev".into(), json!({"start": ps.iso(), "end": pe.iso(), "to": to.iso(), "label": label(kind, ps),
                "spend_cents": wf(ps, pe).spend, "to_date_cents": wf(ps, to).spend}));
        }
    }
    Ok(Value::Object(out))
}

pub fn periods(ctx: &Ctx, q: &Q) -> Res {
    let kind = q.get("kind").unwrap_or("month");
    if !KINDS.contains(&kind) {
        return Err(err(400, "kind is week, month, quarter, year or all"));
    }
    let at = match q.get("at") {
        Some(a) => Some(Day::parse_iso(a).map_err(|_| err(400, "at is a date (YYYY-MM-DD)"))?),
        None => None,
    };
    let v = ctx.view()?;
    let mut out = figures(kind, arr(&v.d["txns"]), &v.tax, v.as_of, at)?;
    out.as_object_mut().unwrap().insert("as_of_data".into(), crate::folders::as_of_data(&v));
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_window_takes_its_own_days_up_to_today() {
        let t = |date: &str, category: &str, role: &str, cents: i64| json!({"date": date, "category": category, "role": role, "amount_cents": cents});
        let txns = [
            t("2030-03-02", "food", "essential", -900), t("2030-03-01", "food", "essential", -100), t("2030-02-28T09:00:00", "food", "essential", -20),
            t("2030-02-01", "food", "essential", -3), t("2030-02-10", "food", "essential", 5), t("2030-02-10", "income", "income", 7000),
            t("2030-01-31", "food", "essential", -40000), t("2030-02-11", "transfer", "transfer", -800),
        ];
        let node = |id: &str, role: &str| crate::tax::Node { id: id.into(), parent_id: None, label: id.into(), role: Some(role.into()), sort: 0, archived: false, merged_into: None };
        let tax = Taxonomy::new(vec![node("food", "essential"), node("income", "income"), node("transfer", "transfer")]);
        let day = |s: &str| Day::parse_iso(s).unwrap();
        let rows: Vec<&Value> = txns.iter().collect();
        let by_date = ByDate::new(&rows, &tax);
        let feb = by_date.window(&tax, day("2030-02-01"), day("2030-02-28"), day("2030-03-01"));
        assert_eq!((feb.spend, feb.income), (18, 7000));
        assert_eq!(by_date.window(&tax, day("2030-03-01"), day("2030-03-31"), day("2030-03-01")).spend, 100);
        assert_eq!(by_date.window(&tax, day("2030-04-01"), day("2030-04-30"), day("2030-03-01")).spend, 0);
        let months = ["2030-02".to_string(), "2030-01".to_string(), "2030-02".to_string()];
        assert_eq!(month_spend(&txns, &tax, day("2030-03-01"), &months), [("2030-01".to_string(), 40000), ("2030-02".to_string(), 18)]);
    }
}
