use crate::Error;
use crate::py::{self, Obj, Py};
use crate::store::rows;
use indexmap::IndexMap;
use money_core::{Cents, Day};
use rusqlite::Connection;
use serde_json::{Value, json};
use foldhash::HashSet;
use std::collections::BTreeSet;

pub const CHECK_PREFIX: &str = "statement:";
pub const NOT_TRACKED: &str = "not_tracked";
const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

pub fn load(conn: &Connection) -> Result<Vec<Value>, Error> {
    rows(
        conn,
        "SELECT id, biller_key, label, statement_date, period_end, amount_cents, due_date, prior_paid_cents \
         FROM bill_statements ORDER BY biller_key, id",
        [],
    )
}

pub fn not_tracked(conn: &Connection) -> Result<BTreeSet<String>, Error> {
    let mut st = conn.prepare_cached("SELECT key FROM check_marks WHERE key LIKE ? AND action=?")?;
    let mut q = st.query([format!("{CHECK_PREFIX}%"), NOT_TRACKED.to_string()])?;
    let mut out = BTreeSet::new();
    let n = CHECK_PREFIX.chars().count() as isize;
    while let Some(r) = q.next()? {
        if let Value::String(k) = crate::store::cell(r.get_ref(0)?) {
            out.insert(py::slice(&k, n, None).to_string());
        }
    }
    Ok(out)
}

fn period_of(s: &Value) -> String {
    for k in ["due_date", "period_end", "statement_date"] {
        if s.t(k) {
            return s.s(k).to_string();
        }
    }
    String::new()
}

fn stmt_date_or(s: &Value, alt: &str) -> String {
    if s.t("statement_date") { s.s("statement_date").to_string() } else { alt.to_string() }
}

pub fn periods(rows: &[Value]) -> IndexMap<String, Vec<Value>> {
    let mut by: IndexMap<String, Vec<&Value>> = IndexMap::new();
    for s in rows {
        by.entry(s.s("biller_key").to_string()).or_default().push(s);
    }
    let mut out = IndexMap::new();
    for (key, mut ss) in by {
        ss.sort_by_key(|a| (stmt_date_or(a, &period_of(a)), a.i("id")));
        let mut groups: IndexMap<String, Vec<&Value>> = IndexMap::new();
        for s in ss {
            groups.entry(period_of(s)).or_default().push(s);
        }
        let mut ps: Vec<(String, Value)> = Vec::new();
        for (k, g) in &groups {
            let mut p: Obj = py::obj(g[g.len() - 1]).clone();
            p.insert("period".into(), json!(k));
            p.insert("copies".into(), json!(g.len()));
            let sort_key = groups[k].iter().map(|s| stmt_date_or(s, k)).max().unwrap_or_default();
            ps.push((sort_key, Value::Object(p)));
        }
        ps.sort_by(|(ka, a), (kb, b)| (ka, a.i("id")).cmp(&(kb, b.i("id"))));
        let mut ps: Vec<Value> = ps.into_iter().map(|(_, p)| p).collect();
        for i in 0..ps.len() {
            let mut paid = Value::Null;
            if let Some(nxt) = ps.get(i + 1)
                && let Some(g) = groups.get(nxt.s("period"))
                && let Some(s) = g.iter().find(|s| s.c("prior_paid_cents") > Cents::ZERO)
            {
                paid = s.at("prior_paid_cents").clone();
            }
            py::obj_mut(&mut ps[i]).insert("paid_cents".into(), paid);
        }
        out.insert(key, ps);
    }
    out
}

pub fn money(cents: Cents) -> String {
    let (neg, whole, frac) = cents.parts();
    format!("{}${}.{frac:02}", if neg { "−" } else { "" }, py::thousands(whole))
}

pub fn short_date(iso: &str) -> Result<String, Error> {
    let d = Day::parse_iso(iso).map_err(|_| Error::Py("ValueError"))?;
    let (_, m, day) = d.ymd();
    Ok(format!("{} {day}", MONTHS[m as usize - 1]))
}

fn view(p: &Value) -> Value {
    json!({"amount_cents": p.at("amount_cents"), "due_date": p.at("due_date"), "period_end": p.at("period_end"),
           "statement_date": p.at("statement_date"), "portal": p.at("amount_cents").is_null(), "paid_cents": p.at("paid_cents")})
}

pub fn line(p: &Value) -> Result<String, Error> {
    if p.at("amount_cents").is_null() {
        return Ok("statement ready, open the biller app".into());
    }
    let amt = p.c("amount_cents");
    if amt < Cents::ZERO {
        return Ok("From statement: credit, nothing due".into());
    }
    let due = if p.t("due_date") { format!(" due {}", short_date(p.s("due_date"))?) } else { String::new() };
    Ok(format!("From statement: {}{due}", money(amt)))
}

pub fn attach(bill_rows: &mut [Value], rows: &[Value]) -> Result<(), Error> {
    let ps = periods(rows);
    for b in bill_rows.iter_mut() {
        let key = if b.t("statement_key") { b.s("statement_key").to_string() } else { String::new() };
        let mine = ps.get(&key).filter(|m| !m.is_empty());
        let o = py::obj_mut(b);
        let Some(mine) = mine else {
            o.insert("statement".into(), Value::Null);
            continue;
        };
        let cur = &mine[mine.len() - 1];
        let prev = if mine.len() > 1 { Some(&mine[mine.len() - 2]) } else { None };
        let mut st = if let Value::Object(o) = view(cur) { o } else { Obj::new() };
        st.insert("prior".into(), prev.map_or(Value::Null, view));
        st.insert("count".into(), json!(mine.len()));
        st.insert(
            "basis".into(),
            json!("from the biller's statement; the bank data may not show it"),
        );
        o.insert("statement".into(), Value::Object(st));
        o.insert("statement_line".into(), json!(line(cur)?));
    }
    Ok(())
}

fn score(label: &str, bill_label: &str) -> i64 {
    let (a, b) = (crate::bills::tokens(label), crate::bills::tokens(bill_label));
    let n = a.intersection(&b).count();
    if n > 0 {
        return n as i64;
    }
    a.iter()
        .flat_map(|t| b.iter().map(move |w| (t, w)))
        .filter(|(t, w)| (w.starts_with(t.as_str()) || t.starts_with(w.as_str())) && t.len().min(w.len()) >= 3)
        .count() as i64
}

pub fn open_items(rows: &[Value], bill_rows: &[Value], answered_not_tracked: &BTreeSet<String>) -> Result<Vec<Value>, Error> {
    let mapped: HashSet<&str> = bill_rows.iter().filter(|b| b.t("statement_key")).map(|b| b.s("statement_key")).collect();
    let free: Vec<&Value> = bill_rows.iter().filter(|b| !b.t("statement_key")).collect();
    let mut ps_all: Vec<(String, Vec<Value>)> = periods(rows).into_iter().collect();
    ps_all.sort_by(|a, b| a.0.cmp(&b.0));
    let mut items = Vec::new();
    for (key, ps) in ps_all {
        if mapped.contains(key.as_str()) || answered_not_tracked.contains(&key) {
            continue;
        }
        let cur = &ps[ps.len() - 1];
        let label = cur.s("label");
        let mut ranked: Vec<(i64, usize)> = free.iter().enumerate().map(|(i, b)| (score(label, b.s("label")), i)).collect();
        ranked.sort_by(|(sa, a), (sb, b)| {
            (-sa, free[*a].s("label").to_lowercase(), free[*a].i("id")).cmp(&(-sb, free[*b].s("label").to_lowercase(), free[*b].i("id")))
        });
        let top: Vec<usize> = ranked.iter().filter(|(s, _)| *s > 0).map(|(_, i)| *i).take(2).collect();
        let new = json!({"action": "new", "label": "Add it as a new bill"});
        let map = |i: usize| json!({"action": "map", "bill_id": free[i].at("id"), "label": free[i].at("label")});
        let mut options: Vec<Value> = top.iter().map(|&i| map(i)).collect();
        if options.is_empty() {
            options.push(new.clone());
        }
        options.push(json!({"action": NOT_TRACKED, "label": "Not a bill I track"}));
        let mut more: Vec<Value> = ranked.iter().filter(|(_, i)| !top.contains(i)).map(|(_, i)| map(*i)).collect();
        if !top.is_empty() {
            more.push(new);
        }
        let amt = cur.at("amount_cents");
        let cents = if py::truthy(amt) { amt.clone() } else { json!(0) };
        let impact = Cents(py::int_of(&cents).max(0)).checked_mul(12)?;
        let guess = match top.first() {
            Some(&i) => json!({"action": "map", "bill_id": free[i].at("id"), "label": free[i].at("label"), "category": null,
                               "confidence": null, "source": "name"}),
            None => Value::Null,
        };
        items.push(json!({"kind": "statement", "key": format!("{CHECK_PREFIX}{key}"), "biller_key": key, "merchant": label,
            "cents": cents, "due_date": cur.at("due_date"), "portal": amt.is_null(), "statements": ps.len(), "impact_cents": impact,
            "impact_basis": if amt.is_null() { "the statement's amount is unknown (open the biller app)" } else { "yearly: the latest statement × 12" },
            "guess": guess, "options": options, "more": more, "question": format!("Which bill is this? {label}?")}));
    }
    Ok(items)
}
