use crate::engine::{self, counts_as_due, is_spend};
use crate::folders::{self, as_of_data, in_band, member_matches, Nodes};
use crate::pages::{arr, crash, date10, median_int, rollup, round_div};
use crate::py::fstr;
use crate::py::{truthy, Get};
use crate::tax::{Taxonomy, OUTFLOW_ROLES};
use crate::{err, Ctx, Fail, Res, View, Q};
use indexmap::IndexMap;
use money_core::Day;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

pub const PERIODS: &[&str] = &["week", "month", "quarter", "year", "all"];
const DUE_KINDS: &[&str] = &["bill", "subscription", "debt_payment"];

fn need(period: &str) -> usize {
    if period == "year" { 1 } else { 2 }
}

pub fn bounds(period: &str, day: Day) -> Result<(Day, Day), Fail> {
    let (y, m, _) = day.ymd();
    let over = |_| crash("OverflowError");
    Ok(match period {
        "week" => {
            let s = day.add_days(-(day.weekday() as i64)).map_err(over)?;
            (s, s.add_days(6).map_err(over)?)
        }
        "month" => month_bounds(day),
        "quarter" => {
            let q0 = (m - 1) / 3 * 3 + 1;
            let s = Day::from_ymd(y, q0, 1).unwrap();
            let e = Day::from_ymd(y, q0 + 2, engine::dim(y, q0 + 2)).unwrap();
            (s, e)
        }
        _ => (Day::from_ymd(y, 1, 1).unwrap(), Day::from_ymd(y, 12, 31).unwrap()),
    })
}

pub fn month_bounds(day: Day) -> (Day, Day) {
    let (y, m, _) = day.ymd();
    (day.with_day(1).unwrap(), day.with_day(engine::dim(y, m)).unwrap())
}

fn day(s: &str) -> Result<Day, Fail> {
    Day::parse_iso(s).map_err(|_| crash("ValueError"))
}

fn complete_periods(period: &str, as_of: Day, data_start: Option<Day>, months: &Value) -> Result<Vec<(Day, Day)>, Fail> {
    let Some(ds) = data_start else { return Ok(Vec::new()) };
    if period == "month" {
        let mut out = Vec::new();
        for m in arr(months) {
            let s = day(&format!("{}-01", m.as_str().unwrap_or("")))?;
            out.push((s, month_bounds(s).1));
        }
        return Ok(out);
    }
    let cur_start = bounds(period, as_of)?.0;
    let mut out = Vec::new();
    let mut p_end = cur_start.add_days(-1).map_err(|_| crash("OverflowError"))?;
    while out.len() < 6 {
        let (s, e) = bounds(period, p_end)?;
        let covered = if period == "week" { ds <= s } else { ds <= s.add_days(6).unwrap() };
        if !covered {
            break;
        }
        out.push((s, e));
        match s.add_days(-1) {
            Ok(p) => p_end = p,
            Err(_) => return Err(crash("OverflowError")),
        }
    }
    out.reverse();
    Ok(out)
}

fn period_label(period: &str, start: Day) -> String {
    let (y, m, _) = start.ymd();
    match period {
        "week" => format!("week of {}", start.iso()),
        "month" => start.month(),
        "quarter" => format!("Q{} {y}", (m - 1) / 3 + 1),
        "year" => y.to_string(),
        _ => "all time".into(),
    }
}

fn tol(cadence: &str) -> Result<i64, Fail> {
    match cadence {
        "weekly" => Ok(2),
        "biweekly" => Ok(3),
        "monthly" => Ok(5),
        "quarterly" => Ok(10),
        "yearly" => Ok(20),
        _ => Err(crash("StopIteration")),
    }
}

fn step(d: Day, cadence: &str) -> Result<Day, Fail> {
    match cadence {
        "weekly" => d.add_days(7).map_err(|_| crash("OverflowError")),
        "biweekly" => d.add_days(14).map_err(|_| crash("OverflowError")),
        "monthly" => engine::add_months(d, 1),
        "quarterly" => engine::add_months(d, 3),
        "yearly" => engine::add_months(d, 12),
        _ => Err(crash("KeyError")),
    }
}

fn due_period(bill: Option<&Value>, d: Day) -> Result<Option<&Value>, Fail> {
    let Some(st) = bill.map(|b| b.at("statement")).filter(|s| truthy(s)) else { return Ok(None) };
    for p in [st, st.at("prior")] {
        if !truthy(p) || p.at("amount_cents").is_null() || !p.at("paid_cents").is_null() || !truthy(p.at("due_date")) {
            continue;
        }
        if day(p.s("due_date"))?.days_since(d).abs() <= 7 {
            return Ok(Some(p));
        }
    }
    Ok(None)
}

pub(crate) fn amount_for(bill: Option<&Value>, d: Day) -> Result<Option<i64>, Fail> {
    Ok(due_period(bill, d)?.map(|p| p.i("amount_cents")).filter(|a| *a >= 0))
}

pub(crate) fn credit_for(bill: Option<&Value>, d: Day) -> Result<bool, Fail> {
    if let Some(p) = due_period(bill, d)? {
        return Ok(p.i("amount_cents") < 0);
    }
    let Some(b) = bill else { return Ok(false) };
    let st = b.at("statement");
    if !truthy(st) || truthy(st.at("due_date")) || st.at("amount_cents").is_null() || st.i("amount_cents") >= 0
        || !st.at("paid_cents").is_null() || !b.is("due_day") {
        return Ok(false);
    }
    let base = if truthy(st.at("period_end")) { st.at("period_end") } else { st.at("statement_date") };
    Ok(engine::next_due(b.i("due_day"), day(base.as_str().unwrap_or(""))?)? == d)
}

fn nth(anchor: Day, cad: &str, k: i64) -> Result<Day, Fail> {
    match cad {
        "weekly" => anchor.add_days(7 * k).map_err(|_| crash("OverflowError")),
        "biweekly" => anchor.add_days(14 * k).map_err(|_| crash("OverflowError")),
        "monthly" => engine::add_months(anchor, k),
        "quarterly" => engine::add_months(anchor, 3 * k),
        _ => engine::add_months(anchor, 12 * k),
    }
}

fn occurrences(b: &Value, start: Day, end: Day, as_of: Day) -> Result<Vec<Day>, Fail> {
    let anchor = if b.is("next_date") {
        let s = b.s("next_date");
        Day::parse_iso(s.get(..10).unwrap_or(s)).ok()
    } else if b.is("due_day") {
        Some(engine::next_due(b.i("due_day"), as_of)?)
    } else {
        None
    };
    let Some(anchor) = anchor else { return Ok(Vec::new()) };
    if end < start {
        return Ok(Vec::new());
    }
    let cad = crate::trials::cadence_of(b);
    let stop = if b.is("ends_on") { let s = b.s("ends_on"); end.min(day(s.get(..10).unwrap_or(s))?) } else { end };
    let span = match cad { "weekly" => 7.0, "biweekly" => 14.0, "monthly" => 30.44, "quarterly" => 91.3, _ => 365.25 };
    let mut k = (start.days_since(anchor) as f64 / span).floor() as i64 - 1;
    while nth(anchor, cad, k)? < start {
        k += 1;
    }
    while nth(anchor, cad, k - 1)? >= start {
        k -= 1;
    }
    let mut out = Vec::new();
    loop {
        let d = nth(anchor, cad, k)?;
        if d > stop {
            return Ok(out);
        }
        out.push(d);
        k += 1;
    }
}

fn outflow_cat(tax: &Taxonomy, cat: &Value) -> bool {
    cat.as_str().is_some_and(|c| !c.is_empty() && tax.has(c) && OUTFLOW_ROLES.contains(&tax.role(c)))
}

fn due_items(recurring: &[Value], listed: &[Value], txns: &[Value], as_of: Day, end: Day, tax: &Taxonomy) -> Result<Vec<Map<String, Value>>, Fail> {
    let active = |b: &Value| b.get("active").is_none_or(truthy);
    let mut by_series: HashMap<String, &Value> = HashMap::new();
    for b in listed {
        if b.is("matched") && b.is("series_key") && active(b) {
            by_series.insert(fstr(b.at("series_key")), b);
        }
    }
    let mut pending: HashMap<&str, Vec<&Value>> = HashMap::new();
    for t in txns {
        if t.is("pending") && t.i("amount_cents") < 0 {
            pending.entry(t.s("merchant_key")).or_default().push(t);
        }
    }
    let mut out: Vec<Map<String, Value>> = Vec::new();
    for r in recurring {
        if !(r.is("active") && DUE_KINDS.contains(&r.s("kind")) && counts_as_due(r) && r.is("next_expected")) {
            continue;
        }
        let cat = r.at("category");
        if !outflow_cat(tax, cat) {
            continue;
        }
        let mut d = day(r.s("next_expected"))?;
        let tl = tol(r.s("cadence"))?;
        let typ = if r.is("band") { Some(r.i("typical_cents")) } else { None };
        if !r.is("late") {
            let lo = d.add_days(-tl).map_err(|_| crash("OverflowError"))?;
            let mut hit = false;
            for t in pending.get(r.s("merchant_key")).map(Vec::as_slice).unwrap_or(&[]) {
                let td = day(t.s("date"))?;
                if lo <= td && td <= as_of && in_band(t, typ) {
                    hit = true;
                    break;
                }
            }
            if hit {
                d = step(d, r.s("cadence"))?;
            }
        }
        let bill = by_series.get(&fstr(r.at("series_key"))).copied();
        let last = if r.is("ends_on") { end.min(day(r.s("ends_on"))?) } else { end };
        while d <= last {
            if !credit_for(bill, d)? {
                let st = amount_for(bill, d)?;
                let mut m = Map::new();
                m.insert("key".into(), r.at("series_key").clone());
                m.insert("label".into(), r.at("merchant").clone());
                m.insert("merchant_key".into(), r.at("merchant_key").clone());
                m.insert("series_key".into(), r.at("series_key").clone());
                m.insert("bill_id".into(), bill.map(|b| b.at("id").clone()).unwrap_or(Value::Null));
                m.insert("category".into(), cat.clone());
                m.insert("date".into(), Value::from(d.iso()));
                m.insert("kind".into(), r.at("kind").clone());
                m.insert("cents".into(), st.map(Value::from).unwrap_or_else(|| r.at("typical_cents").clone()));
                m.insert("estimate".into(), Value::from(false));
                m.insert("late".into(), Value::from(r.is("late") && d < as_of));
                let occ = r.get("occurrences").map(fstr).unwrap_or_else(|| "?".into());
                m.insert("basis".into(), Value::from(if st.is_some() { "the biller's statement".to_string() } else { format!("typical of {occ} charges") }));
                out.push(m);
            }
            d = step(d, r.s("cadence"))?;
        }
    }
    for b in listed {
        let cat = b.at("category");
        if b.is("keyed") && !b.is("matched") {
            if !active(b) || b.is("ended") || !b.is("next_expected") || !b.is("amount_cents") || b.text("paid_from") == "elsewhere" || !outflow_cat(tax, cat) {
                continue;
            }
            let first = day(b.s("next_expected"))?;
            for d in occurrences(b, first, end, as_of)? {
                if credit_for(Some(b), d)? {
                    continue;
                }
                let st = amount_for(Some(b), d)?;
                let mut m = Map::new();
                m.insert("key".into(), Value::from(format!("bill:{}", fstr(b.at("id")))));
                m.insert("label".into(), b.at("label").clone());
                m.insert("merchant_key".into(), b.at("match_key").clone());
                m.insert("series_key".into(), Value::Null);
                m.insert("bill_id".into(), b.at("id").clone());
                m.insert("category".into(), cat.clone());
                m.insert("date".into(), Value::from(d.iso()));
                m.insert("kind".into(), if b.is("kind") { b.at("kind").clone() } else { Value::from("bill") });
                m.insert("cents".into(), Value::from(st.unwrap_or_else(|| b.i("amount_cents"))));
                m.insert("estimate".into(), Value::from(b.is("estimate") && st.is_none()));
                m.insert("late".into(), Value::from(d < as_of));
                m.insert("keyed".into(), Value::from(true));
                m.insert("basis".into(), if b.is("basis") { b.at("basis").clone() } else { Value::from("your amount and dates") });
                out.push(m);
            }
            continue;
        }
        if !active(b) || b.is("matched") || b.is("series_key") || !b.is("due_day") {
            continue;
        }
        if b.text("paid_from") == "elsewhere" || !outflow_cat(tax, cat) {
            continue;
        }
        let due_day = b.i("due_day");
        let mut d = engine::next_due(due_day, as_of)?;
        while d <= end {
            let st = amount_for(Some(b), d)?;
            let cents = st.map(Value::from).unwrap_or_else(|| b.at("amount_cents").clone());
            if truthy(&cents) && !credit_for(Some(b), d)? {
                let mut m = Map::new();
                m.insert("key".into(), Value::from(format!("bill:{}", fstr(b.at("id")))));
                m.insert("label".into(), b.at("label").clone());
                m.insert("merchant_key".into(), Value::Null);
                m.insert("series_key".into(), Value::Null);
                m.insert("bill_id".into(), b.at("id").clone());
                m.insert("category".into(), cat.clone());
                m.insert("date".into(), Value::from(d.iso()));
                m.insert("kind".into(), Value::from("bill"));
                m.insert("cents".into(), Value::from(crate::py::int(&cents)));
                m.insert("estimate".into(), Value::from(st.is_none()));
                m.insert("late".into(), Value::from(false));
                m.insert("basis".into(), Value::from(if st.is_some() { "the biller's statement; not seen in the bank data yet" } else { "from your list; not seen in the bank data yet" }));
                out.push(m);
            }
            let nxt = engine::add_months(d.with_day(1).unwrap(), 1)?;
            let (y, mo, _) = nxt.ymd();
            d = nxt.with_day(due_day.min(engine::dim(y, mo) as i64) as u32).unwrap();
        }
    }
    out.sort_by(|a, b| (a.s("date"), fstr(a.at("label"))).cmp(&(b.s("date"), fstr(b.at("label")))));
    Ok(out)
}

fn sum_by(rows: &[&Value], start: Day, end: Day) -> IndexMap<String, i64> {
    let (a, b) = (start.iso(), end.iso());
    let mut out: IndexMap<String, i64> = IndexMap::new();
    for t in rows {
        let d = date10(t);
        if a.as_str() <= d && d <= b.as_str() {
            *out.entry(t.s("category").to_string()).or_default() += -t.i("amount_cents");
        }
    }
    out
}

fn median(vals: &[i64], need: usize) -> Option<i64> {
    (vals.len() >= need).then(|| median_int(vals))
}

pub(crate) fn months_between(first: &str, cur: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut m = first.to_string();
    while m.as_str() < cur && out.len() < 1200 {
        out.push(m.clone());
        m = engine::next_month(&m);
    }
    out
}

fn first_dates(rows: &[&Value], tax: &Taxonomy) -> HashMap<String, String> {
    let mut first: HashMap<String, String> = HashMap::new();
    let mut memo: HashMap<&str, Vec<String>> = HashMap::new();
    for t in rows {
        let c = t.s("category");
        let anc = memo.entry(c).or_insert_with(|| { let a = tax.ancestors(c); if a.is_empty() { vec![c.to_string()] } else { a } });
        for a in anc.iter() {
            let d = t.s("date");
            match first.get(a) {
                Some(f) if d >= f.as_str() => {}
                _ => { first.insert(a.clone(), d.get(..10).unwrap_or(d).to_string()); }
            }
        }
    }
    first
}

fn basis(period: &str, n: usize, start: Option<Day>, end: Day) -> Value {
    if period == "all" {
        return json!({"spent": format!("every charge to {}: posted and pending, refunds netted, transfers and income excluded", end.iso()),
            "average": "the complete months from the category's first charge, added up and divided by their number; this month is in the total, not in the average"});
    }
    let unit = match period { "week" => "weeks (Monday to Sunday)", "month" => "full months", "quarter" => "complete calendar quarters", _ => "complete calendar years" };
    let typical = if n > 0 {
        format!("median of the last {n} {unit}{}; never the current period",
            if period == "month" { " with activity, data-gap months left out (the same months as Spend's typical)" } else { "" })
    } else {
        format!("no complete {unit} in the bank data yet")
    };
    json!({"spent": format!("charges dated {} to today: posted and pending, refunds netted, transfers and income excluded", start.unwrap().iso()),
        "projected": format!("spent so far + every bill, subscription and debt payment still due by {}: detected ones at their typical amount (or the biller's statement), cancelled and \"not a bill\" left out; bills from your list the bank has not shown are estimates. Scheduled items only: no guess for the rest of the period's spending", end.iso()),
        "typical": typical})
}

fn all_time(rows: &[&Value], tax: &Taxonomy, as_of: Day, nodes: &[String], first: &HashMap<String, String>) -> Value {
    let cur = as_of.month();
    let ao = as_of.iso();
    let total = rollup(&sum_by(rows, Day::from_ymd(1, 1, 1).unwrap(), as_of), tax);
    let mut by_month: IndexMap<String, IndexMap<String, i64>> = IndexMap::new();
    for t in rows {
        if date10(t) <= ao.as_str() {
            *by_month.entry(t.s("date").get(..7).unwrap_or("").to_string()).or_default().entry(t.s("category").to_string()).or_default() += -t.i("amount_cents");
        }
    }
    let rolled: HashMap<String, IndexMap<String, i64>> = by_month.iter().filter(|(m, _)| m.as_str() < cur.as_str()).map(|(m, v)| (m.clone(), rollup(v, tax))).collect();
    let get = |m: &str, n: &str| rolled.get(m).and_then(|x| x.get(n)).copied().unwrap_or(0);
    let mut out = Map::new();
    for n in nodes {
        let Some(f) = first.get(n) else { continue };
        let months = months_between(&f[..7], &cur);
        let avg = if months.is_empty() { Value::Null } else { Value::from(round_div(months.iter().map(|m| get(m, n)).sum(), months.len() as i64)) };
        out.insert(n.clone(), json!({"spent_cents": total.get(n).copied().unwrap_or(0), "average_cents": avg, "average_n": months.len(), "first": f, "history": !months.is_empty()}));
    }
    let roots: Vec<&String> = nodes.iter().filter(|n| tax.depth(n) == 0).collect();
    let first_any = roots.iter().filter_map(|n| first.get(*n)).min().cloned();
    let months = first_any.as_ref().map(|f| months_between(&f[..7], &cur)).unwrap_or_default();
    let msum: i64 = months.iter().map(|m| roots.iter().map(|n| get(m, n)).sum::<i64>()).sum();
    let tot = json!({"spent_cents": roots.iter().map(|n| total.get(*n).copied().unwrap_or(0)).sum::<i64>(),
        "average_cents": if months.is_empty() { Value::Null } else { Value::from(round_div(msum, months.len() as i64)) },
        "average_n": months.len(), "first": first_any});
    json!({"period": "all", "start": null, "end": ao, "as_of": ao, "nodes": out, "total": tot, "basis": basis("all", 0, None, as_of)})
}

pub(crate) fn all_time_nodes(txns: &[&Value], tax: &Taxonomy, as_of: Day) -> Map<String, Value> {
    let rows: Vec<&Value> = txns.iter().copied().filter(|t| is_spend(t)).collect();
    let first = first_dates(&rows, tax);
    let nodes: Vec<String> = tax.walk(None).into_iter().filter(|n| OUTFLOW_ROLES.contains(&tax.role(n))).collect();
    match all_time(&rows, tax, as_of, &nodes, &first) {
        Value::Object(mut o) => match o.remove("nodes") { Some(Value::Object(n)) => n, _ => Map::new() },
        _ => Map::new(),
    }
}

fn due_view(x: &Map<String, Value>) -> Value {
    let mut m = Map::new();
    for k in ["label", "date", "cents", "estimate", "late", "kind", "basis"] {
        m.insert(k.into(), x.at(k).clone());
    }
    Value::Object(m)
}

struct Shared {
    data_start: Option<Day>,
    start: Day,
    end: Day,
    due: Vec<Map<String, Value>>,
    windows: Vec<(Day, Day)>,
}

fn shared(period: &str, txns: &[Value], tax: &Taxonomy, as_of: Day, ts: &Value, recurring: &[Value], listed: &[Value]) -> Result<Shared, Fail> {
    let data_start = match txns.iter().map(|t| t.s("date")).min() { Some(m) => Some(day(m.get(..10).unwrap_or(m))?), None => None };
    let (start, end) = bounds(period, as_of)?;
    let due = due_items(recurring, listed, txns, as_of, end, tax)?;
    let windows = complete_periods(period, as_of, data_start, ts.at("typical_from"))?;
    Ok(Shared { data_start, start, end, due, windows })
}

fn figures(period: &str, v: &View) -> Result<(Value, Option<Shared>), Fail> {
    let d = &v.d;
    let tax = &v.tax;
    let as_of = v.as_of;
    let txns = arr(&d["txns"]);
    let rows: Vec<&Value> = txns.iter().filter(|t| is_spend(t)).collect();
    let first = first_dates(&rows, tax);
    let nodes: Vec<String> = tax.walk(None).into_iter().filter(|n| OUTFLOW_ROLES.contains(&tax.role(n))).collect();
    if period == "all" {
        if let Some(m) = txns.iter().map(|t| t.s("date")).min() {
            day(m.get(..10).unwrap_or(m))?;
        }
        return Ok((all_time(&rows, tax, as_of, &nodes, &first), None));
    }
    let sh = shared(period, txns, tax, as_of, &d["ts"], arr(&d["recurring"]), arr(&d["bills"]["bills"]))?;
    let spent = rollup(&sum_by(&rows, sh.start, as_of), tax);
    let mut due_by: HashMap<String, Vec<&Map<String, Value>>> = HashMap::new();
    for x in &sh.due {
        let c = x.s("category");
        let anc = tax.ancestors(c);
        for a in if anc.is_empty() { vec![c.to_string()] } else { anc } {
            due_by.entry(a).or_default().push(x);
        }
    }
    let per_window: Vec<IndexMap<String, i64>> = sh.windows.iter().map(|(s, e)| rollup(&sum_by(&rows, *s, *e), tax)).collect();
    let nd = need(period);
    let st = sh.start.iso();
    let mut out = Map::new();
    for n in &nodes {
        let items = due_by.get(n).map(Vec::as_slice).unwrap_or(&[]);
        if !first.contains_key(n) && items.is_empty() {
            continue;
        }
        let s = spent.get(n).copied().unwrap_or(0);
        let due_cents: i64 = items.iter().map(|x| x.i("cents")).sum();
        let history = first.get(n).is_some_and(|f| f.as_str() < st.as_str());
        let vals: Vec<i64> = per_window.iter().map(|w| w.get(n).copied().unwrap_or(0)).collect();
        let typ = if history { median(&vals, nd) } else { None };
        out.insert(n.clone(), json!({"spent_cents": s, "due_cents": due_cents, "projected_cents": s + due_cents, "typical_cents": typ,
            "typical_n": if typ.is_some() { vals.len() } else { 0 }, "history": history,
            "due": items.iter().map(|x| due_view(x)).collect::<Vec<_>>()}));
    }
    let roots: Vec<&String> = nodes.iter().filter(|n| tax.depth(n) == 0).collect();
    let tot_spent: i64 = roots.iter().map(|n| spent.get(*n).copied().unwrap_or(0)).sum();
    let tot_due: i64 = sh.due.iter().map(|x| x.i("cents")).sum();
    let tvals: Vec<i64> = per_window.iter().map(|w| roots.iter().map(|n| w.get(*n).copied().unwrap_or(0)).sum()).collect();
    let tot_typ = if sh.data_start.is_some_and(|ds| ds < sh.start) { median(&tvals, nd) } else { None };
    let total = json!({"spent_cents": tot_spent, "due_cents": tot_due, "projected_cents": tot_spent + tot_due, "typical_cents": tot_typ,
        "typical_n": if tot_typ.is_some() { tvals.len() } else { 0 }});
    let out = json!({"period": period, "start": st, "end": sh.end.iso(), "as_of": as_of.iso(), "nodes": out, "total": total,
        "typical_periods": sh.windows.iter().map(|(s, _)| period_label(period, *s)).collect::<Vec<_>>(), "due_total_cents": tot_due,
        "basis": basis(period, sh.windows.len(), Some(sh.start), sh.end)});
    Ok((out, Some(sh)))
}

fn due_in_folder(x: &Map<String, Value>, members: &[Value], tax: &Taxonomy, ctx: &Value, nodes: &mut Nodes) -> bool {
    let label = x.at("label").clone();
    let fake = json!({"transaction_id": format!("due:{}", fstr(x.at("key"))), "merchant_key": if x.is("merchant_key") { x.at("merchant_key").clone() } else { Value::from("") },
        "category": x.at("category"), "amount_cents": -x.i("cents"), "name": label, "merchant_name": label, "merchant": label});
    let hit = |m: &Value, nodes: &mut Nodes| -> bool {
        let k = m.s("kind");
        if k == "bill" && !x.at("bill_id").is_null() && fstr(m.at("ref")) == fstr(x.at("bill_id")) {
            return true;
        }
        if ["series", "bill", "merchant", "rule"].contains(&k) && !x.is("merchant_key") {
            return false;
        }
        member_matches(m, &fake, tax, ctx, nodes)
    };
    let mut any_in = false;
    for m in members.iter().filter(|m| m.s("mode") != "out" && m.s("kind") != "txn") {
        if hit(m, nodes) {
            any_in = true;
            break;
        }
    }
    if !any_in {
        return false;
    }
    !members.iter().filter(|m| m.s("mode") == "out" && m.s("kind") != "txn").any(|m| hit(m, nodes))
}

fn folder_figures(period: &str, v: &View, live: &[&Value], sh: Option<&Shared>) -> Result<Vec<Value>, Fail> {
    let d = &v.d;
    let fd = &d["folders"];
    let tax = &v.tax;
    let ao = v.as_of.iso();
    let mut out = Vec::new();
    for f in live {
        let fid = fstr(f.at("id"));
        let mut seen = HashSet::new();
        let rows: Vec<&Value> = arr(&fd["membership"][&fid])
            .iter()
            .filter_map(|i| i.as_str())
            .filter(|i| seen.insert(*i))
            .map(|i| rebuild::folders::row(d, i).ok_or(crash("KeyError")))
            .collect::<Result<Vec<_>, _>>()?
            .into_iter()
            .filter(|t| is_spend(t))
            .collect();
        let first = rows.iter().map(|t| date10(t)).min();
        let mut item = Map::new();
        item.insert("slug".into(), f.at("slug").clone());
        item.insert("name".into(), f.at("name").clone());
        if period == "all" {
            let tot: i64 = rows.iter().filter(|t| date10(t) <= ao.as_str()).map(|t| -t.i("amount_cents")).sum();
            let months = first.map(|f| months_between(&f[..7], &v.as_of.month())).unwrap_or_default();
            let mset: HashSet<&str> = months.iter().map(String::as_str).collect();
            let mtot: i64 = rows.iter().filter(|t| mset.contains(t.s("date").get(..7).unwrap_or(""))).map(|t| -t.i("amount_cents")).sum();
            item.insert("spent_cents".into(), Value::from(tot));
            item.insert("average_cents".into(), if months.is_empty() { Value::Null } else { Value::from(round_div(mtot, months.len() as i64)) });
            item.insert("average_n".into(), Value::from(months.len()));
            item.insert("history".into(), Value::from(!months.is_empty()));
            item.insert("empty".into(), Value::from(rows.is_empty()));
        } else {
            let sh = sh.unwrap();
            let a = sh.start.iso();
            let s: i64 = rows.iter().filter(|t| { let x = date10(t); a.as_str() <= x && x <= ao.as_str() }).map(|t| -t.i("amount_cents")).sum();
            let members = arr(&fd["members"][&fid]);
            let mut nodes: Nodes = HashMap::new();
            let mine: Vec<&Map<String, Value>> = sh.due.iter().filter(|x| due_in_folder(x, members, tax, &fd["ctx"], &mut nodes)).collect();
            let history = first.is_some_and(|f| f < a.as_str());
            let vals: Vec<i64> = sh.windows.iter().map(|(ws, we)| {
                let (p, q) = (ws.iso(), we.iso());
                rows.iter().filter(|t| { let x = date10(t); p.as_str() <= x && x <= q.as_str() }).map(|t| -t.i("amount_cents")).sum()
            }).collect();
            let typ = if history { median(&vals, need(period)) } else { None };
            let dc: i64 = mine.iter().map(|x| x.i("cents")).sum();
            item.insert("spent_cents".into(), Value::from(s));
            item.insert("due_cents".into(), Value::from(dc));
            item.insert("projected_cents".into(), Value::from(s + dc));
            item.insert("typical_cents".into(), typ.map(Value::from).unwrap_or(Value::Null));
            item.insert("typical_n".into(), Value::from(if typ.is_some() { vals.len() } else { 0 }));
            item.insert("history".into(), Value::from(history));
            item.insert("empty".into(), Value::from(rows.is_empty() && mine.is_empty()));
            item.insert("due".into(), Value::Array(mine.iter().map(|x| due_view(x)).collect()));
        }
        out.push(Value::Object(item));
    }
    Ok(out)
}

pub fn category_bars(ctx: &Ctx, q: &Q) -> Res {
    let period = q.get("period").unwrap_or("month");
    if !PERIODS.contains(&period) {
        return category_bars_now(ctx, q);
    }
    ctx.view()?.memo(&format!("category-bars:{period}"), || category_bars_now(ctx, q))
}

fn category_bars_now(ctx: &Ctx, q: &Q) -> Res {
    let period = q.get("period").unwrap_or("month");
    if !PERIODS.contains(&period) {
        return Err(err(400, "period is week, month, quarter, year or all"));
    }
    let v = ctx.view()?;
    let (mut out, sh) = figures(period, &v)?;
    let fd = &v.d["folders"];
    let live: Vec<&Value> = folders::visible_folders(&v, folders::VIEWER, false)
        .into_iter()
        .filter(|f| fd["members"].get(fstr(f.at("id"))).is_some_and(truthy))
        .collect();
    let sh = match (period, sh) {
        ("all", _) => None,
        (_, Some(s)) => Some(s),
        (_, None) => None,
    };
    let ff = folder_figures(period, &v, &live, sh.as_ref())?;
    let o = out.as_object_mut().unwrap();
    o.insert("folders".into(), Value::Array(ff));
    o.insert("as_of_data".into(), as_of_data(&v));
    Ok(out)
}
