use crate::py::fstr;
use std::borrow::Cow;
use crate::db::{self, Row};
use crate::engine::{self, account_names, is_spend, txn_view, ENTRY_ACCOUNT};
use crate::py::{truthy, Get, NULL};
use crate::tax::{Taxonomy, OUTFLOW_ROLES, PLAID_MAP, ROLES};
use crate::search::{self, Search};
use crate::{err, month_arg, periods, unicode, Ctx, Fail, Res, View, Q};
use indexmap::IndexMap;
use money_core::Day;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};

pub(crate) fn arr(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or(&[])
}

pub(crate) fn crash(name: &'static str) -> Fail {
    Fail::Crash(name)
}

pub(crate) fn role_of_tax(t: &Value, tax: &Taxonomy) -> String {
    let r = t.s("role");
    if !r.is_empty() {
        return r.to_string();
    }
    tax.role(t.at("category").as_str().filter(|c| !c.is_empty()).unwrap_or("other")).to_string()
}

pub(crate) fn plan_role(tax: &Taxonomy, nid: &str) -> &'static str {
    match tax.role(nid) {
        "essential" | "discretionary" | "unsorted" => "flex",
        "fixed" | "subscription" | "debt" => "fixed",
        "income" => "income",
        "transfer" => "excluded",
        _ => "other",
    }
}

pub(crate) fn date10(t: &Value) -> &str {
    let d = t.s("date");
    d.get(..10).unwrap_or(d)
}

pub(crate) fn rollup(leaf: &IndexMap<String, i64>, tax: &Taxonomy) -> IndexMap<String, i64> {
    let mut out: IndexMap<String, i64> = IndexMap::new();
    for (nid, v) in leaf {
        let anc = tax.ancestors(nid);
        if anc.is_empty() {
            *out.entry(nid.clone()).or_default() += v;
        } else {
            for a in anc {
                *out.entry(a).or_default() += v;
            }
        }
    }
    out
}

pub(crate) fn imap(m: &IndexMap<String, i64>) -> Value {
    Value::Object(m.iter().map(|(k, v)| (k.clone(), Value::from(*v))).collect())
}

pub(crate) fn median_int(vals: &[i64]) -> i64 {
    let mut s = vals.to_vec();
    s.sort();
    let n = s.len();
    if n % 2 == 1 { s[n / 2] } else { ((s[n / 2 - 1] + s[n / 2]) as f64 / 2.0) as i64 }
}

pub(crate) fn median_f(vals: &[i64]) -> f64 {
    let mut s = vals.to_vec();
    s.sort();
    let n = s.len();
    if n % 2 == 1 { s[n / 2] as f64 } else { (s[n / 2 - 1] + s[n / 2]) as f64 / 2.0 }
}

pub(crate) fn round_div(a: i64, b: i64) -> i64 {
    (a as f64 / b as f64).round_ties_even() as i64
}

pub(crate) fn pct1(num: i64, den: i64) -> Value {
    let r = crate::py::round1(100.0 * num as f64 / den as f64);
    Value::from(r)
}

pub(crate) fn min100(v: Value) -> Value {
    if v.as_f64().is_some_and(|f| f >= 100.0) { Value::from(100) } else { v }
}

fn chars(s: &str, a: usize, b: usize) -> String {
    s.chars().skip(a).take(b.saturating_sub(a)).collect()
}

fn ym(m: &str) -> (i64, i64) {
    (unicode::int(&chars(m, 0, 4)).unwrap_or(0), unicode::int(&chars(m, 5, 7)).unwrap_or(0))
}

fn fmt02(n: i64) -> String {
    if n < 0 { format!("-{}", (-n)) } else { format!("{n:02}") }
}

pub(crate) fn prev_month_py(m: &str) -> String {
    let (y, mo) = ym(m);
    if mo == 1 { format!("{}-12", y - 1) } else { format!("{y}-{}", fmt02(mo - 1)) }
}

pub(crate) fn days_in_month_py(m: &str) -> Result<i64, Fail> {
    let (y, mo) = ym(m);
    let ok = (1..=9999).contains(&y) && (1..=12).contains(&mo) && !(mo == 12 && y == 9999);
    if !ok {
        return Err(crash("ValueError"));
    }
    Ok(engine::dim(y as i32, mo as u32) as i64)
}

pub(crate) fn py_float(s: &str) -> Option<f64> {
    let mut t = String::new();
    for c in s.chars() {
        if unicode::is_space(c) {
            t.push(' ');
        } else if let Some(d) = unicode::digit(c) {
            t.push((b'0' + d as u8) as char);
        } else if c.is_ascii() {
            t.push(c);
        } else {
            return None;
        }
    }
    let t = t.trim_matches(|c: char| c == ' ' || ('\t'..='\r').contains(&c));
    let (sign, body) = match t.as_bytes().first() {
        Some(b'-') => (-1.0, &t[1..]),
        Some(b'+') => (1.0, &t[1..]),
        _ => (1.0, t),
    };
    let low = body.to_ascii_lowercase();
    if low == "inf" || low == "infinity" {
        return Some(sign * f64::INFINITY);
    }
    if low == "nan" {
        return Some(f64::NAN);
    }
    let b = body.as_bytes();
    let mut i = 0;
    let digits = |i: &mut usize| -> Option<usize> {
        let start = *i;
        let mut last_digit = false;
        while *i < b.len() {
            if b[*i].is_ascii_digit() {
                last_digit = true;
            } else if b[*i] == b'_' {
                if !last_digit || *i + 1 >= b.len() || !b[*i + 1].is_ascii_digit() {
                    return None;
                }
                last_digit = false;
            } else {
                break;
            }
            *i += 1;
        }
        Some(*i - start)
    };
    let int_n = digits(&mut i)?;
    let mut frac_n = 0;
    if i < b.len() && b[i] == b'.' {
        i += 1;
        frac_n = digits(&mut i)?;
    }
    if int_n == 0 && frac_n == 0 {
        return None;
    }
    if i < b.len() && (b[i] == b'e' || b[i] == b'E') {
        i += 1;
        if i < b.len() && (b[i] == b'+' || b[i] == b'-') {
            i += 1;
        }
        if digits(&mut i)? == 0 {
            return None;
        }
    }
    if i != b.len() {
        return None;
    }
    let clean: String = body.chars().filter(|c| *c != '_').collect();
    clean.parse::<f64>().ok().map(|f| sign * f)
}

pub(crate) fn or_text(t: &Value, k: &str) -> String {
    let v = t.at(k);
    if truthy(v) { fstr(v) } else { String::new() }
}

const FILTER_KEYS: &[&str] = &["q", "category", "account", "month", "merchant", "pending", "uncategorized", "unconfirmed", "role", "from", "to", "folder", "tags"];

fn parse_day_arg(k: &str, v: &str) -> Result<String, Fail> {
    Day::parse_iso(v).map(|d| d.iso()).map_err(|_| err(400, format!("{k} must be YYYY-MM-DD")))
}

/// All the text of a charge that a search can match, in lower case. `path` and `account` are in lower case already.
pub(crate) fn search_text(t: &Value, path: &str, account: &str) -> String {
    let (mut out, mut ascii) = (String::with_capacity(192), true);
    let mut add = |s: &str| {
        ascii &= s.is_ascii();
        out.push_str(s);
        out.push(' ');
    };
    for k in ["merchant", "name", "merchant_name"] {
        add(t.text(k));
    }
    out.push_str(path);
    out.push(' ');
    let mut add = |s: &str| {
        ascii &= s.is_ascii();
        out.push_str(s);
        out.push(' ');
    };
    add(t.text("note"));
    arr(t.at("tags")).iter().filter_map(Value::as_str).for_each(add);
    out.push('\n');
    out.push_str(account);
    if ascii {
        out.make_ascii_lowercase();
        out
    } else {
        search::plain(&out)
    }
}

fn filter<'a>(items: Vec<&'a Value>, q: &Q, tax: &Taxonomy, accounts: &[Value]) -> Result<Vec<&'a Value>, Fail> {
    let mut items = items;
    if let Some(tags) = q.get("tags") {
        let tags: Vec<String> = serde_json::from_str(tags).map_err(|_| err(400, "tags must be a JSON list"))?;
        items.retain(|t| tags.iter().all(|tag| arr(t.at("tags")).iter().any(|x| x.as_str().is_some_and(|s| s.to_lowercase() == tag.to_lowercase()))));
    }
    if let Some(cat) = q.get("category") {
        if !tax.has(cat) {
            return Err(err(404, "no such category"));
        }
        let allowed: HashSet<String> = tax.descendants(cat).into_iter().collect();
        items.retain(|t| allowed.contains(t.s("category")));
    }
    if let Some(r) = q.get("role") {
        items.retain(|t| t.at("role").as_str() == Some(r) || t.s("role") == rebuild::engine::UPCOMING && tax.role(t.s("category")) == r);
    }
    if let Some(a) = q.get("account") {
        items.retain(|t| t.at("account_id").as_str() == Some(a));
    }
    if let Some(m) = q.get("month") {
        items.retain(|t| t.s("date").get(..7).unwrap_or(t.s("date")) == m);
    }
    if let Some(f) = q.get("from") {
        let v = parse_day_arg("from", f)?;
        items.retain(|t| t.s("date") >= v.as_str());
    }
    if let Some(f) = q.get("to") {
        let v = parse_day_arg("to", f)?;
        items.retain(|t| t.s("date") <= v.as_str());
    }
    if let Some(m) = q.get("merchant") {
        items.retain(|t| t.at("merchant_key").as_str() == Some(m));
    }
    if q.get("pending") == Some("1") {
        items.retain(|t| t.is("pending"));
    }
    if q.get("uncategorized") == Some("1") {
        items.retain(|t| t.at("category").as_str() == Some("other"));
    }
    if q.get("unconfirmed") == Some("1") {
        items.retain(|t| !t.is("confirmed"));
    }
    if let Some(search) = Search::new(q.get("q").unwrap_or("")) {
        let names = account_names(accounts);
        // Few categories and accounts, many charges: each one's text is made once.
        let (mut paths, mut accts) = (HashMap::new(), HashMap::new());
        items.retain(|t| {
            let path = paths.entry(t.s("category")).or_insert_with_key(|c| search::plain(&tax.path(c)));
            let acct = accts.entry(t.s("account_id")).or_insert_with(|| search::plain(engine::account_of(t, &names).as_str().unwrap_or("")));
            search.hit(t.s("date"), t.i("amount_cents"), &search_text(t, path, acct))
        });
    }
    Ok(items)
}

pub fn transactions(ctx: &Ctx, q: &Q) -> Res {
    let v = ctx.view()?;
    v.memo_list(&format!("transactions?{}", q.key()), || transactions_now(ctx, q))
}

fn selected_transactions<'a>(v: &'a View, q: &Q) -> Result<Vec<&'a Value>, Fail> {
    let d = &v.d;
    let all = arr(&d["txns"]);
    let mut items: Vec<&Value> = all.iter().collect();
    if let Some(slug) = q.get("folder") {
        let f = crate::folders::folder_by_slug(&v, slug, crate::folders::VIEWER)?;
        let ids: HashSet<&str> = arr(&d["folders"]["membership"][f.i("id").to_string()]).iter().filter_map(|x| x.as_str()).collect();
        items.retain(|t| ids.contains(t.s("transaction_id")));
    }
    filter(items, q, &v.tax, arr(&d["accounts"]))
}

pub fn transaction_tags(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let mut tags: Vec<String> = arr(&v.d["txns"]).iter().flat_map(|t| arr(t.at("tags")).iter().filter_map(Value::as_str).map(str::to_owned)).collect();
    tags.sort_by_key(|s| s.to_lowercase());
    tags.dedup_by(|a, b| a.to_lowercase() == b.to_lowercase());
    let mut recent: Vec<String> = Vec::new();
    for row in db::rows(ctx.hub, "SELECT tags FROM txn_overrides WHERE tags != '[]' ORDER BY updated_at DESC, transaction_id", [])? {
        let names: Vec<String> = serde_json::from_str(row.s("tags")).unwrap_or_default();
        for name in names {
            if tags.iter().any(|s| s == &name) && !recent.iter().any(|s| s.to_lowercase() == name.to_lowercase()) && recent.len() < 5 { recent.push(name); }
        }
    }
    Ok(json!({"tags": tags, "recent": recent}))
}

pub fn transactions_csv(ctx: &Ctx, q: &Q) -> Res {
    let v = ctx.view()?;
    let items = selected_transactions(&v, q)?;
    let names = account_names(arr(&v.d["accounts"]));
    // Excel reads the accents right only when the file starts with a UTF-8 mark.
    let mut csv = String::from("\u{feff}id,date,merchant,account,category,amount_cents,pending,role,note,tags,split_of,superseded_by,category_role\r\n");
    let cell = |csv: &mut String, s: &str| {
        let formula = s.trim_start().starts_with(['=', '+', '-', '@', '\t', '\r', '\n']) || s.starts_with(['\t', '\r', '\n']);
        csv.push_str(if formula { "\"'" } else { "\"" });
        csv.push_str(&s.replace('"', "\"\""));
        csv.push('"');
    };
    for t in items {
        let account = engine::account_of(t, &names);
        for text in [t.s("transaction_id"), t.s("date"), t.s("merchant"), account.as_str().unwrap_or(""), t.s("category")] {
            cell(&mut csv, text);
            csv.push(',');
        }
        csv.push_str(&format!("{},{}", t.i("amount_cents"), t.is("pending")));
        for text in [t.s("role"), t.s("note"), &t.at("tags").to_string(), t.s("split_of"), t.s("superseded_by"), v.tax.role(t.s("category"))] {
            csv.push(',');
            cell(&mut csv, text);
        }
        csv.push_str("\r\n");
    }
    Ok(Value::String(csv))
}

fn transactions_now(ctx: &Ctx, q: &Q) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let tax = &v.tax;
    let all = arr(&d["txns"]);
    let items = selected_transactions(&v, q)?;
    let total = items.len() as i128;
    let offset = q.int("offset", 0)?.max(0) as i128;
    let limit = q.int("limit", 100)?.clamp(1, 500) as i128;
    let lo = offset.min(total) as usize;
    let hi = (offset + limit).min(total) as usize;
    let page = &items[lo..hi.max(lo)];
    let names = account_names(arr(&d["accounts"]));
    let filtered = FILTER_KEYS.iter().any(|k| q.get(k).is_some());
    let months_on: HashSet<&str> = page.iter().map(|t| t.s("date").get(..7).unwrap_or("")).collect();
    let days_on: HashSet<&str> = page.iter().map(|t| date10(t)).collect();
    let mut months: IndexMap<String, (i64, i64)> = IndexMap::new();
    let mut days: IndexMap<String, i64> = IndexMap::new();
    for t in &items {
        let m = t.s("date").get(..7).unwrap_or("");
        let dd = date10(t);
        let sp = if is_spend(t) { -t.i("amount_cents") } else { 0 };
        if months_on.contains(m) {
            let e = months.entry(m.to_string()).or_insert((0, 0));
            e.0 += 1;
            e.1 += sp;
        }
        if days_on.contains(dd) {
            *days.entry(dd.to_string()).or_default() += sp;
        }
    }
    if !filtered {
        let ms: Vec<String> = months.keys().cloned().collect();
        for (m, val) in periods::month_spend(all, tax, v.as_of, &ms) {
            if let Some(e) = months.get_mut(&m) {
                e.1 = val;
            }
        }
    }
    let shown_n = ((offset + limit).min(total)) as usize;
    Ok(json!({
        "items": page.iter().map(|t| txn_view(t, &names, tax)).collect::<Vec<_>>(),
        "total": total as i64, "offset": offset as i64,
        "next_offset": if offset + limit < total { Value::from((offset + limit) as i64) } else { Value::Null },
        "sum_cents": items.iter().map(|t| t.i("amount_cents")).sum::<i64>(),
        "spend_cents": items.iter().filter(|t| is_spend(t)).map(|t| -t.i("amount_cents")).sum::<i64>(),
        "filtered": filtered,
        "months": Value::Object(months.iter().map(|(k, (c, s))| (k.clone(), json!({"count": c, "spend_cents": s}))).collect()),
        "days": imap(&days),
        "shown": periods::shown_totals(&items[..shown_n], tax),
    }))
}

pub fn transaction(ctx: &Ctx, tid: &str) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let tax = &v.tax;
    let txns = arr(&d["txns"]);
    let mut t = txns.iter().find(|x| x.s("transaction_id") == tid);
    if t.is_none() {
        t = txns.iter().find(|x| x.at("split_of").as_str() == Some(tid));
    }
    let Some(t) = t else { return Err(err(404, "no such transaction")) };
    let names = account_names(arr(&d["accounts"]));
    let key = t.s("merchant_key");
    let same = counting(&txns.iter().filter(|x| x.s("merchant_key") == key).collect::<Vec<_>>());
    let count = same.iter().map(|x| x.at("split_of").as_str().unwrap_or(x.s("transaction_id"))).collect::<HashSet<_>>().len();
    let mut out = txn_view(t, &names, tax);
    let o = out.as_object_mut().unwrap();
    o.insert("merchant_stats".into(), json!({
        "count": count, "total_cents": same.iter().map(|x| x.i("amount_cents")).sum::<i64>(),
        "first": same.iter().map(|x| x.s("date")).min(), "last": same.iter().map(|x| x.s("date")).max()}));
    o.insert("raw_name".into(), t.at("name").clone());
    o.insert("plaid_category".into(), crate::py::or(t.at("category_detailed"), t.at("category_primary")).clone());
    let meta = match d["merchants"].get(key) {
        Some(m) if truthy(m) => {
            let mut mm = Map::new();
            for k in ["what", "reason", "confidence", "source", "confirmed", "kind"] {
                mm.insert(k.into(), m.at(k).clone());
            }
            Value::Object(mm)
        }
        _ => Value::Null,
    };
    o.insert("merchant_meta".into(), meta);
    let recurring = crate::recurring::transaction_series(d, t);
    o.insert("recurring".into(), recurring.map(|r| crate::recurring::series_row(&v, r)).unwrap_or(Value::Null));
    if t.is("split_of") {
        let of = t.at("split_of");
        let parts: Vec<Value> = txns
            .iter()
            .filter(|x| x.at("split_of") == of)
            .map(|x| json!({"id": x.at("transaction_id"), "part": x.at("split_part"), "category": x.at("category"),
                "path": tax.path(x.s("category")), "amount_cents": x.at("amount_cents")}))
            .collect();
        let total = of.as_str().and_then(|s| d["bank_amounts"].get(s)).cloned().unwrap_or(Value::Null);
        o.insert("split".into(), json!({"of": of, "total_cents": total, "parts": parts}));
    }
    Ok(out)
}

pub(crate) fn merge_splits<'a>(items: &[&'a Value]) -> Vec<Cow<'a, Value>> {
    if !items.iter().any(|t| t.is("split_of")) {
        return items.iter().map(|t| Cow::Borrowed(*t)).collect();
    }
    let mut out: Vec<Cow<Value>> = Vec::new();
    let mut groups: HashMap<String, (usize, i64)> = HashMap::new();
    for t in items {
        let sid = t.at("split_of");
        if !truthy(sid) {
            out.push(Cow::Borrowed(*t));
            continue;
        }
        let sid_s = crate::py::fstr(sid);
        let idx = match groups.get(&sid_s) {
            Some((i, _)) => *i,
            None => {
                let mut g = (*t).clone();
                let o = g.as_object_mut().unwrap();
                o.insert("transaction_id".into(), sid.clone());
                o.insert("amount_cents".into(), Value::from(0));
                o.shift_remove("split_of");
                out.push(Cow::Owned(g));
                groups.insert(sid_s.clone(), (out.len() - 1, 0));
                out.len() - 1
            }
        };
        let a = t.i("amount_cents");
        let g = out[idx].to_mut().as_object_mut().unwrap();
        let cur = g.i("amount_cents");
        g.insert("amount_cents".into(), Value::from(cur + a));
        let big = groups.get_mut(&sid_s).unwrap();
        if a.abs() > big.1 {
            big.1 = a.abs();
            g.insert("category".into(), t.at("category").clone());
            g.insert("role".into(), t.at("role").clone());
        }
    }
    out
}

/// The months from the first item to today, oldest first: at most the newest 120.
fn month_range(items: &[&Value], as_of: Day) -> Vec<String> {
    let first = items.iter().map(|t| engine::month_of(t.s("date"))).min();
    let mut m = as_of.month();
    let mut out = vec![m.clone()];
    while out.len() < 120 && first.is_some_and(|f| f < m.as_str()) {
        m = engine::prev_month(&m);
        out.push(m.clone());
    }
    out.reverse();
    out
}

fn monthly_series(items: &[&Value], months: &[String]) -> Value {
    let mut by: HashMap<&str, (i64, i64)> = HashMap::new();
    for t in items {
        let e = by.entry(engine::month_of(t.s("date"))).or_default();
        e.0 += -t.i("amount_cents");
        e.1 += 1;
    }
    Value::Array(months.iter().map(|m| {
        let (c, n) = by.get(m.as_str()).copied().unwrap_or((0, 0));
        json!({"month": m, "cents": c, "count": n})
    }).collect())
}

fn price_change(items: &[&Value]) -> Value {
    let mut s: Vec<&&Value> = items.iter().collect();
    s.sort_by(|a, b| a.s("date").cmp(b.s("date")));
    let amts: Vec<i64> = s.iter().filter(|t| !t.is("pending")).map(|t| t.i("amount_cents").abs()).collect();
    if amts.len() < 6 {
        return Value::Null;
    }
    let n = amts.len();
    let (a, b) = (median_f(&amts[n - 6..n - 3]), median_f(&amts[n - 3..]));
    if (b - a).abs() >= 200f64.max(0.1 * a) {
        return json!({"from_cents": a as i64, "to_cents": b as i64});
    }
    Value::Null
}

/// The rows a total may add up: not a replaced pending row, not a charge dated after today.
fn counting<'a>(items: &[&'a Value]) -> Vec<&'a Value> {
    items.iter().copied().filter(|t| !rebuild::engine::NOT_COUNTED.contains(&t.s("role"))).collect()
}

fn detail_stats(items: &[&Value], as_of: Day) -> Value {
    let items = &counting(items);
    let posted: Vec<&Value> = items.iter().copied().filter(|t| !t.is("pending")).collect();
    let outs: Vec<i64> = posted.iter().filter(|t| t.i("amount_cents") < 0).map(|t| -t.i("amount_cents")).collect();
    let year = as_of.iso()[..4].to_string();
    let this_year: i64 = posted.iter().filter(|t| t.s("date").starts_with(&year)).map(|t| -t.i("amount_cents")).sum();
    let avg = if outs.is_empty() { Value::Null } else { Value::from((outs.iter().sum::<i64>() as f64 / outs.len() as f64) as i64) };
    json!({
        "count": items.len(), "pending_count": items.len() - posted.len(),
        "all_time_cents": posted.iter().map(|t| -t.i("amount_cents")).sum::<i64>(),
        "this_year_cents": this_year,
        "avg_cents": avg,
        "min_cents": outs.iter().min(), "max_cents": outs.iter().max(),
        "first": items.iter().map(|t| t.s("date")).min(), "last": items.iter().map(|t| t.s("date")).max(),
        "price_change": price_change(&posted),
        "basis": "posted charges; refunds net against the total; pending shown but not in the totals",
    })
}

fn on_time(items: &[&Value], due_day: i64) -> Res {
    let mut s: Vec<&Value> = items.to_vec();
    s.sort_by(|a, b| a.s("date").cmp(b.s("date")));
    let mut out = Vec::new();
    for t in s {
        if t.is("pending") {
            continue;
        }
        let d = engine::parse(t.s("date"));
        let dim = engine::days_in_month(&t.s("date")[..7]) as i64;
        let due = d.with_day(due_day.min(dim) as u32).expect("a day");
        let mut delta = d.days_since(due);
        if delta > 15 {
            delta = d.days_since(engine::add_months(due, 1)?);
        } else if delta < -15 {
            delta = d.days_since(engine::add_months(due, -1)?);
        }
        let status = if delta > 3 { "late" } else if delta < -3 { "early" } else { "on time" };
        out.push(json!({"date": t.at("date"), "days": delta, "status": status, "amount_cents": -t.i("amount_cents")}));
    }
    Ok(Value::Array(out))
}

pub fn merchant(ctx: &Ctx, key: &str, _q: &Q) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let tax = &v.tax;
    let items: Vec<&Value> = arr(&d["txns"]).iter().filter(|t| t.s("merchant_key") == key).collect();
    if items.is_empty() {
        return Err(err(404, "no such merchant"));
    }
    let s = arr(&d["recurring"]).iter().find(|r| r.s("merchant_key") == key);
    let bill = arr(&d["bills"]["bills"]).iter().find(|b| b.at("merchant_key").as_str() == Some(key));
    let m = d["merchants"].get(key).filter(|m| truthy(m)).unwrap_or(&NULL);
    let months = month_range(&items, v.as_of);
    let months = &months[months.len().saturating_sub(24)..];
    let names = account_names(arr(&d["accounts"]));
    let whole = merge_splits(&items);
    let wref: Vec<&Value> = whole.iter().map(|t| &**t).collect();
    let stats = detail_stats(&wref, v.as_of);
    let due_day = {
        let a = bill.map(|b| b.at("real_due_day")).unwrap_or(&NULL);
        if truthy(a) { a } else { s.map(|s| s.at("due_day")).unwrap_or(&NULL) }
    };
    let cat = items[0].s("category");
    let typical = d["ts"]["nodes"].get(cat).map(|n| n.at("typical_cents").clone()).unwrap_or(Value::Null);
    let mut charges = wref.clone();
    charges.sort_by(|a, b| a.s("date").cmp(b.s("date")));
    let mut raw: Vec<String> = items.iter().map(|t| or_text(t, "name")).collect::<HashSet<_>>().into_iter().collect();
    raw.sort();
    raw.truncate(3);
    let ontime = match s {
        Some(s) if ["bill", "subscription", "debt_payment"].contains(&s.s("kind")) && truthy(due_day) => on_time(&wref, crate::py::int(due_day))?,
        _ => json!([]),
    };
    let mut meta = Map::new();
    for k in ["what", "reason", "confidence", "kind", "label"] {
        meta.insert(k.into(), m.at(k).clone());
    }
    Ok(json!({
        "merchant_key": key, "merchant": items[0].at("merchant"), "category": cat, "path": tax.path(cat), "role": tax.role(cat),
        "confirmed": items[0].at("confirmed"), "source": items[0].at("category_source"),
        "meta": meta,
        "series": s.map(|s| crate::recurring::series_row(&v, s)), "bill": bill, "raw_names": raw,
        "monthly": monthly_series(&counting(&items), months),
        "charges": charges.iter().map(|t| json!({"date": t.at("date"), "amount_cents": t.at("amount_cents"), "pending": t.is("pending"), "id": t.at("transaction_id")})).collect::<Vec<_>>(),
        "on_time": ontime,
        "stats": stats, "typical_month_cents": typical,
        "transactions": items.iter().take(300).map(|t| txn_view(t, &names, tax)).collect::<Vec<_>>(), "transactions_total": items.len(),
        "basis": {"typical": if s.is_some() { Value::from("median of the posted charges in the series") } else { Value::Null },
                  "monthly": "sum of charges per month, refunds netted, pending included and marked"},
    }))
}

fn neg_date_cmp(a: &str, b: &str) -> std::cmp::Ordering {
    let (x, y): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    for (p, q) in x.iter().zip(y.iter()) {
        if p != q {
            return q.cmp(p);
        }
    }
    x.len().cmp(&y.len())
}

pub fn category(ctx: &Ctx, nid: &str, q: &Q) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let tax = &v.tax;
    let ts = &d["ts"];
    if !tax.has(nid) {
        return Err(err(404, "no such category"));
    }
    let allowed: HashSet<String> = tax.descendants(nid).into_iter().collect();
    let items: Vec<&Value> = arr(&d["txns"]).iter().filter(|t| allowed.contains(t.s("category"))).collect();
    let tm = arr(&ts["months"]);
    let months = &tm[tm.len().saturating_sub(24)..];
    let n = ts["nodes"].get(nid).ok_or(crash("KeyError"))?;
    let current = ts.s("current");
    let month = match q.get("month") {
        Some(m) => Some(month_arg(Some(m), current)?),
        None => None,
    };
    let shown_month = month.clone().unwrap_or_else(|| current.to_string());
    let bm = ts["by_month"].get(&shown_month);
    let mut kids = Vec::new();
    for c in tax.kids(Some(nid)) {
        let node = ts["nodes"].get(&c).ok_or(crash("KeyError"))?;
        let month_cents = bm.and_then(|b| b.get(&c)).cloned().unwrap_or(Value::from(0));
        if !node.is("all_time_cents") && !truthy(&month_cents) {
            continue;
        }
        let mut k = node.as_object().cloned().unwrap_or_default();
        k.insert("month_cents".into(), month_cents);
        kids.push(Value::Object(k));
    }
    let own = ts["own_by_month"].get(&shown_month).and_then(|b| b.get(nid)).cloned().unwrap_or(Value::from(0));
    let mut merchants: IndexMap<String, Map<String, Value>> = IndexMap::new();
    for t in counting(&items) {
        let k = t.s("merchant_key").to_string();
        let m = merchants.entry(k.clone()).or_insert_with(|| {
            let mut m = Map::new();
            m.insert("merchant_key".into(), Value::from(k));
            m.insert("merchant".into(), t.at("merchant").clone());
            m.insert("count".into(), Value::from(0));
            m.insert("cents".into(), Value::from(0));
            m.insert("last".into(), t.at("date").clone());
            m.insert("category".into(), t.at("category").clone());
            m
        });
        let (c, ce) = (m.i("count"), m.i("cents"));
        m.insert("count".into(), Value::from(c + 1));
        m.insert("cents".into(), Value::from(ce - t.i("amount_cents")));
    }
    let mut top: Vec<Map<String, Value>> = merchants.into_values().collect();
    top.sort_by_key(|m| -m.i("cents"));
    top.truncate(12);
    let names = account_names(arr(&d["accounts"]));
    let mut shown: Vec<&Value> = items.iter().copied().filter(|t| month.as_deref().is_none_or(|m| t.s("date").get(..7) == Some(m))).collect();
    let mut rng = Map::new();
    if let Some(m) = &month {
        rng.insert("month".into(), Value::from(m.clone()));
    }
    if month.is_none() {
        if let Some(p) = q.get("period").filter(|p| periods::KINDS.contains(p) && *p != "all") {
            let (s0, e0) = crate::catbars::bounds(p, v.as_of)?;
            rng.insert("from".into(), Value::from(s0.iso()));
            rng.insert("to".into(), Value::from(e0.min(v.as_of).iso()));
            rng.insert("period".into(), Value::from(p));
        }
        for k in ["from", "to"] {
            if let Some(x) = q.get(k) {
                rng.insert(k.into(), Value::from(parse_day_arg(k, x)?));
            }
        }
    }
    if let Some(f) = rng.get("from").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
        shown.retain(|t| date10(t) >= f);
    }
    if let Some(f) = rng.get("to").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
        shown.retain(|t| date10(t) <= f);
    }
    let mut accts: Vec<&str> = shown.iter().map(|t| t.s("account_id")).collect::<HashSet<_>>().into_iter().collect();
    accts.sort();
    if let Some(a) = q.get("account") {
        shown.retain(|t| t.s("account_id") == a);
    }
    let amount = q.get("amount").unwrap_or("all");
    if !["all", "out", "in"].contains(&amount) {
        return Err(err(400, "amount is all, out or in"));
    }
    if amount != "all" {
        shown.retain(|t| (t.i("amount_cents") < 0) == (amount == "out"));
    }
    let sort = q.get("sort").unwrap_or("new");
    match sort {
        "new" => shown.sort_by(|a, b| neg_date_cmp(a.s("date"), b.s("date")).then_with(|| a.s("transaction_id").cmp(b.s("transaction_id")))),
        "old" => shown.sort_by(|a, b| a.s("date").cmp(b.s("date")).then_with(|| a.s("transaction_id").cmp(b.s("transaction_id")))),
        "big" => shown.sort_by(|a, b| a.i("amount_cents").cmp(&b.i("amount_cents")).then_with(|| a.s("date").cmp(b.s("date")))),
        "small" => shown.sort_by(|a, b| (-a.i("amount_cents")).cmp(&-b.i("amount_cents")).then_with(|| a.s("date").cmp(b.s("date")))),
        _ => return Err(err(400, "sort is new, old, big, small")),
    }
    let has_cbm = ts.is("count_by_month");
    Ok(json!({
        "node": n,
        "ancestors": tax.ancestors(nid).iter().map(|a| json!({"id": a, "label": tax.label(a)})).collect::<Vec<_>>(),
        "monthly": months.iter().map(|m| {
            let ms = m.as_str().unwrap_or("");
            let cents = ts["by_month"].get(ms).and_then(|b| b.get(nid)).cloned().unwrap_or(Value::from(0));
            let count = if has_cbm { ts["count_by_month"].get(ms).and_then(|b| b.get(nid)).cloned().unwrap_or(Value::from(0)) } else { Value::Null };
            json!({"month": m, "cents": cents, "count": count})
        }).collect::<Vec<_>>(),
        "kids": kids, "own_cents": own, "shown_month": shown_month, "top_merchants": top, "stats": detail_stats(&items, v.as_of),
        "transactions": shown.iter().take(300).map(|t| txn_view(t, &names, tax)).collect::<Vec<_>>(), "transactions_total": shown.len(),
        "month": month, "range": rng, "sort": sort, "amount": amount, "account": q.get("account"),
        "accounts": accts.iter().map(|a| {
            let name = match names.get(*a) { Some(n) if truthy(n) => n.clone(), _ if *a == ENTRY_ACCOUNT => Value::from("Your entries"), _ => Value::from(*a) };
            json!({"account_id": a, "name": name})
        }).collect::<Vec<_>>(),
        "foot": periods::shown_totals(&shown, tax),
        "basis": ts["basis"],
    }))
}

pub fn spend(ctx: &Ctx, q: &Q) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let tax = &v.tax;
    let ts = &d["ts"];
    let tm = arr(&ts["months"]);
    let months: Vec<&str> = tm[tm.len().saturating_sub(24)..].iter().map(|m| m.as_str().unwrap_or("")).collect();
    let show = month_arg(q.get("month"), ts.s("current"))?;
    let bm = &ts["by_month"];
    if bm.get(&show).is_none() {
        return Err(err(404, "no data for that month"));
    }
    fn node_row(nid: &str, ts: &Value, tax: &Taxonomy, show: &str, months: &[&str]) -> Result<Value, Fail> {
        let mut n = ts["nodes"].get(nid).and_then(|x| x.as_object()).cloned().ok_or(crash("KeyError"))?;
        n.insert("month_cents".into(), ts["by_month"][show].get(nid).cloned().unwrap_or(Value::from(0)));
        let mut kids = Vec::new();
        for c in tax.kids(Some(nid)) {
            if months.iter().any(|m| ts["by_month"][*m].get(&c).is_some_and(truthy)) {
                kids.push(node_row(&c, ts, tax, show, months)?);
            }
        }
        n.insert("kids".into(), Value::Array(kids));
        Ok(Value::Object(n))
    }
    let mut buckets = Vec::new();
    for b in tax.buckets() {
        if OUTFLOW_ROLES.contains(&tax.role(&b)) {
            buckets.push(node_row(&b, ts, tax, &show, &months)?);
        }
    }
    let mut table = Vec::new();
    for m in &months {
        let row = bm.get(*m).and_then(|x| x.as_object()).ok_or(crash("KeyError"))?;
        let spend: i64 = row.iter().filter(|(n, _)| tax.depth(n) == 0 && OUTFLOW_ROLES.contains(&tax.role(n))).map(|(_, v)| crate::py::int(v)).sum();
        let inc = ts["income_by_month"].get(*m).ok_or(crash("KeyError"))?;
        let pend = ts["pending_by_month"].get(*m).ok_or(crash("KeyError"))?;
        let bk: Map<String, Value> = tax.buckets().into_iter().map(|b| { let x = row.get(&b).cloned().unwrap_or(Value::from(0)); (b, x) }).collect();
        table.push(json!({"month": m, "spend_cents": spend, "income_cents": inc, "pending_cents": pend, "partial": *m == ts.s("current"),
            "net_cents": crate::py::int(inc) - spend, "buckets": bk}));
    }
    Ok(json!({"month": show, "months": months, "current": ts["current"], "last_full": ts["last_full"], "typical_from": ts["typical_from"],
        "totals": ts["totals"], "basis": ts["basis"], "table": table, "buckets": buckets,
        "reconcile": {"ok": d["reconcile"]["ok"], "checks": d["reconcile"]["checks"]}}))
}

fn roles_list() -> Value {
    Value::Array(ROLES.iter().map(|r| json!({"id": r, "label": crate::tax::role_label(r)})).collect())
}

pub fn taxonomy(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let tax = &v.tax;
    let mut counts: HashMap<String, i64> = HashMap::new();
    let mut memo: HashMap<&str, Vec<String>> = HashMap::new();
    for t in arr(&v.d["txns"]) {
        let c = t.s("category");
        let anc = memo.entry(c).or_insert_with(|| tax.ancestors(c));
        for a in anc.iter() {
            *counts.entry(a.clone()).or_default() += 1;
        }
    }
    let mut nodes = tax.as_list();
    for n in &mut nodes {
        let c = counts.get(n.s("id")).copied().unwrap_or(0);
        n.as_object_mut().unwrap().insert("txn_count".into(), Value::from(c));
    }
    Ok(json!({"nodes": nodes, "roles": roles_list()}))
}

pub fn category_hints(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let tax = &v.tax;
    let since = v.as_of.add_days(-90).map_err(|_| crash("OverflowError"))?.iso();
    let mut used: IndexMap<String, i64> = IndexMap::new();
    let mut names: IndexMap<String, IndexMap<String, i64>> = IndexMap::new();
    for t in arr(&v.d["txns"]) {
        let c = t.s("category");
        if !tax.active(c) {
            continue;
        }
        if t.s("date") >= since.as_str() {
            *used.entry(c.to_string()).or_default() += 1;
        }
        let m = unicode::strip(t.text("merchant"));
        if !m.is_empty() {
            *names.entry(c.to_string()).or_default().entry(m.to_string()).or_default() += 1;
        }
    }
    let rank = |m: &IndexMap<String, i64>| -> Vec<String> {
        let mut x: Vec<(&String, &i64)> = m.iter().collect();
        x.sort_by(|a, b| b.1.cmp(a.1).then_with(|| a.0.cmp(b.0)));
        x.into_iter().take(8).map(|(k, _)| k.clone()).collect()
    };
    let top = rank(&used);
    let merchants: Map<String, Value> = names.iter().map(|(c, ms)| (c.clone(), json!(rank(ms)))).collect();
    let mut picks: Vec<(String, String)> = Vec::new();
    for r in db::rows(ctx.hub, "SELECT created_at, payload FROM feedback WHERE undone_at IS NULL ORDER BY id DESC LIMIT 200", [])? {
        let p = db::loads(r.at("payload").as_str()).filter(truthy).unwrap_or(json!({}));
        let Some(po) = p.as_object() else { return Err(crash("AttributeError")) };
        let mut cs = vec![po.at("category").clone()];
        match po.at("parts") {
            Value::Array(a) => cs.extend(a.iter().filter_map(|x| x.as_object().map(|o| o.at("category").clone()))),
            Value::String(_) | Value::Object(_) | Value::Null | Value::Bool(false) => {}
            x if !truthy(x) => {}
            _ => return Err(crash("TypeError")),
        }
        for c in cs {
            if let Value::String(c) = c {
                picks.push((r.at("created_at").as_str().unwrap_or("").to_string(), c));
            }
        }
    }
    for sql in ["SELECT updated_at, category FROM merchants WHERE source='user' AND category IS NOT NULL ORDER BY updated_at DESC LIMIT 50",
                "SELECT updated_at, category FROM txn_overrides WHERE category IS NOT NULL ORDER BY updated_at DESC LIMIT 50"] {
        for r in db::rows(ctx.hub, sql, [])? {
            picks.push((r.at("updated_at").as_str().unwrap_or("").to_string(), crate::py::fstr(r.at("category"))));
        }
    }
    picks.sort_by(|a, b| b.0.cmp(&a.0));
    let mut recent: Vec<String> = Vec::new();
    for (_, c) in picks {
        if !recent.contains(&c) && tax.active(&c) {
            recent.push(c);
        }
        if recent.len() == 6 {
            break;
        }
    }
    let mut plaid: IndexMap<String, Vec<String>> = IndexMap::new();
    for (code, node) in PLAID_MAP {
        if tax.has(node) {
            plaid.entry(node.to_string()).or_default().push(code.replace('_', " ").to_lowercase());
        }
    }
    Ok(json!({"recent": recent, "top": top, "merchants": merchants, "plaid": plaid}))
}

fn spent_by_category(txns: &[Value], month: &str) -> IndexMap<String, i64> {
    let mut out: IndexMap<String, i64> = IndexMap::new();
    for t in txns {
        if engine::month_of(t.s("date")) != month || !is_spend(t) {
            continue;
        }
        *out.entry(t.s("category").to_string()).or_default() += -t.i("amount_cents");
    }
    out
}

fn rollover_on(b: &Row) -> bool {
    b.get("rollover").is_none_or(truthy)
}

pub fn plan_month(txns: &[Value], budgets: &[Row], month: &str, tax: &Taxonomy) -> Value {
    #[derive(Default)]
    struct Month<'a> {
        changes: Vec<&'a Row>,
        spending: IndexMap<&'a str, i64>,
    }
    let first = budgets.iter().map(|b| b.s("month_from")).min().unwrap_or(month).min(month);
    let mut months: BTreeMap<&str, Month> = BTreeMap::new();
    months.entry(month).or_default();
    for b in budgets {
        let m = b.s("month_from");
        if m <= month {
            months.entry(m).or_default().changes.push(b);
        }
    }
    for t in txns {
        let m = engine::month_of(t.s("date"));
        if first <= m && m <= month && is_spend(t) {
            *months.entry(m).or_default().spending.entry(t.s("category")).or_default() -= t.i("amount_cents");
        }
    }

    let mut active: BTreeMap<&str, &Row> = BTreeMap::new();
    let mut carry: HashMap<&str, i64> = HashMap::new();
    let mut rows = Vec::new();
    let mut overlaps = Vec::new();
    let mut unplanned_leaf: IndexMap<String, i64> = IndexMap::new();
    let spent_all: i64 = months[month].spending.values().sum();
    let mut previous = None;
    for (m, data) in months {
        // A single empty month fills each rolling budget to its cap.
        if previous.is_some_and(|p: &str| p != prev_month_py(m)) {
            carry = active.iter().filter(|(_, b)| rollover_on(b)).map(|(&c, b)| (c, b.i("amount_cents"))).collect();
        }
        previous = Some(m);
        for b in data.changes {
            let c = b.s("category");
            if b.is("removed") {
                active.remove(c);
                carry.remove(c);
            } else {
                active.insert(c, b);
            }
        }
        let mut spent: HashMap<String, i64> = HashMap::new();
        for (c, value) in data.spending {
            let mut path = tax.ancestors(c);
            if path.is_empty() { path.push(c.to_string()); }
            if let Some(target) = path.iter().rev().find(|a| active.contains_key(a.as_str())) {
                *spent.entry(target.clone()).or_default() += value;
            } else if m == month {
                let k = path.get(1).map_or(c, String::as_str);
                *unplanned_leaf.entry(k.to_string()).or_default() += value;
            }
        }
        for (&c, b) in &active {
            let planned = b.i("amount_cents");
            let ro = rollover_on(b);
            let carried = if ro { carry.get(c).copied().unwrap_or(0) } else { 0 };
            let s = spent.get(c).copied().unwrap_or(0);
            let left = planned + carried - s;
            carry.insert(c, if ro { left.max(0).min(planned) } else { 0 });
            if m == month {
                if let Some(parent) = tax.ancestors(c).into_iter().rev().find(|a| a != c && active.contains_key(a.as_str())) {
                    overlaps.push(json!({"parent": parent, "child": c}));
                }
                rows.push(json!({"category": c, "label": tax.label(c), "path": tax.path(c), "role": plan_role(tax, c),
                    "planned_cents": planned, "carried_cents": carried, "spent_cents": s, "left_cents": left, "rollover": ro}));
            }
        }
    }
    let mut up: Vec<(&String, &i64)> = unplanned_leaf.iter().collect();
    up.sort_by_key(|kv| -kv.1);
    let unplanned: Vec<Value> = up.into_iter().filter(|kv| *kv.1 > 0).map(|(c, val)| json!({"category": c, "label": tax.label(c), "spent_cents": val})).collect();
    let planned: i64 = rows.iter().map(|r| r.i("planned_cents")).sum();
    let carried: i64 = rows.iter().map(|r| r.i("carried_cents")).sum();
    let spent: i64 = rows.iter().map(|r| r.i("spent_cents")).sum();
    json!({"month": month, "rows": rows, "unplanned": unplanned, "planned_cents": planned, "carried_cents": carried,
        "spent_cents": spent, "left_cents": planned + carried - spent, "spent_all_cents": spent_all, "overlaps": overlaps})
}

#[cfg(test)]
mod money_properties {
    use super::*;
    use crate::tax::Node;

    #[test]
    fn rollover_tracks_the_previous_close_for_two_years_and_corrections() {
        let tax = Taxonomy::new(vec![Node { id: "dining".into(), parent_id: None, label: "Dining".into(),
            role: Some("essential".into()), sort: 0, archived: false, merged_into: None }]);
        let budget = |month: &str, rollover: bool| json!({"category":"dining","month_from":month,
            "amount_cents":10000,"rollover":rollover}).as_object().unwrap().clone();
        let mut budgets = vec![budget("2030-01", true)];
        let mut txns: Vec<_> = (0..25).map(|i| json!({"date":format!("{}-{:02}-02",2030+i/12,1+i%12),
            "category":"dining","role":"essential","amount_cents":-9900})).collect();
        for (i, t) in txns.iter().enumerate() {
            let plan = plan_month(&txns, &budgets, &t.s("date")[..7], &tax);
            assert_eq!(plan.i("carried_cents"), 100 * i as i64);
            assert_eq!(plan.i("left_cents"), 100 * (i as i64 + 1));
        }
        txns[0]["amount_cents"] = json!(-9950);
        assert_eq!(plan_month(&txns, &budgets, "2032-01", &tax).i("carried_cents"), 2350);
        budgets.extend([budget("2031-10", false), budget("2031-11", true)]);
        assert_eq!(plan_month(&txns, &budgets, "2032-01", &tax).i("carried_cents"), 200);
    }

    #[test]
    fn generated_budget_rollups_reconcile_to_underlying_cents() {
        let tax = Taxonomy::new([("groceries",None),("dining",None),("dining.coffee",Some("dining"))].into_iter().map(|(id,parent)|Node {
            id:id.into(),parent_id:parent.map(str::to_owned),label:id.into(),role:Some("essential".into()),sort:0,archived:false,merged_into:None,
        }).collect());
        let mut seed = 0x5eed_9876_u64;
        for _ in 0..128 {
            let mut draw = || { seed ^= seed<<13; seed ^= seed>>7; seed ^= seed<<17; (seed%100_000) as i64+1 };
            let (a,b,refund,p1,p2) = (draw(),draw(),draw(),draw(),draw());
            let rows = vec![json!({"date":"2030-06-15","category":"groceries","role":"essential","amount_cents":-a}),
                json!({"date":"2030-06-15","category":"dining.coffee","role":"essential","amount_cents":-b}),
                json!({"date":"2030-06-15","category":"groceries","role":"essential","amount_cents":refund}),
                json!({"date":"2030-06-15","category":"groceries","role":"superseded","amount_cents":-a}),
                json!({"date":"2030-06-15","category":"transfer.internal","role":"transfer","amount_cents":-b})];
            let budgets = vec![json!({"category":"groceries","month_from":"2030-06","amount_cents":p1,"rollover":false}).as_object().unwrap().clone(),
                json!({"category":"dining","month_from":"2030-06","amount_cents":p2,"rollover":false}).as_object().unwrap().clone()];
            let plan = plan_month(&rows,&budgets,"2030-06",&tax);
            assert_eq!(plan["planned_cents"],p1+p2);
            assert_eq!(plan["spent_cents"],a+b-refund);
            assert_eq!(plan["spent_all_cents"],a+b-refund);
            assert_eq!(plan["left_cents"],p1+p2-a-b+refund);
            // Moving a separately planned category under another budget must not double its split or refund.
            let mut nested = budgets.clone();
            nested.push(json!({"category":"dining.coffee","month_from":"2030-06","amount_cents":10000}).as_object().unwrap().clone());
            let mut split = rows.clone();
            split[2]["category"] = json!("dining.coffee");
            split[3]["amount_cents"] = json!(-a-b);
            let moved = plan_month(&split, &nested, "2030-06", &tax);
            assert_eq!(moved["spent_cents"], a+b-refund);
            assert_eq!(moved["spent_cents"], moved["spent_all_cents"]);
            assert_eq!(moved["left_cents"], p1+p2+10000-a-b+refund);
            assert_eq!(moved["rows"][0]["spent_cents"], 0);
            assert_eq!(moved["rows"][1]["spent_cents"], b-refund);
            assert_eq!(moved["overlaps"], json!([{"parent":"dining","child":"dining.coffee"}]));
            assert_eq!(plan["rows"].as_array().unwrap().iter().map(|r|r["spent_cents"].as_i64().unwrap()).sum::<i64>(),a+b-refund);
        }
    }
}

fn py_floordiv(a: f64, b: f64) -> f64 {
    let m = a % b;
    let mut div = (a - m) / b;
    if m != 0.0 && ((b < 0.0) != (m < 0.0)) {
        div -= 1.0;
    }
    if div != 0.0 {
        let mut fd = div.floor();
        if div - fd > 0.5 {
            fd += 1.0;
        }
        fd
    } else {
        0.0f64.copysign(a / b)
    }
}

/// The average of the last three months, or of the ones the history covers: a first month that starts late counts only when it is all there is.
pub fn suggest_budgets(txns: &[Value], as_of: Day, tax: &Taxonomy) -> Vec<(String, i64, i64)> {
    let mut m = as_of.month();
    let first = txns.iter().map(|t| t.s("date")).min().unwrap_or("");
    let late = first.get(8..10).is_some_and(|day| day > "07");
    let mut totals: IndexMap<String, Vec<i64>> = IndexMap::new();
    let walk = tax.walk(None);
    for _ in 0..3 {
        m = engine::prev_month(&m);
        if !totals.is_empty() && (m.as_str() < engine::month_of(first) || late && m == engine::month_of(first)) {
            break;
        }
        let s = rollup(&spent_by_category(txns, &m), tax);
        for c in &walk {
            if tax.depth(c) == 1 && ["flex", "fixed"].contains(&plan_role(tax, c)) {
                totals.entry(c.clone()).or_default().push(s.get(c).copied().unwrap_or(0));
            }
        }
    }
    let mut out = Vec::new();
    for (c, vals) in totals {
        let avg = if vals.is_empty() { 0.0 } else { vals.iter().sum::<i64>() as f64 / vals.len() as f64 };
        if avg <= 0.0 {
            continue;
        }
        let amount = (-py_floordiv(-avg, 500.0) * 500.0) as i64;
        let rollover = (plan_role(tax, &c) == "flex") as i64;
        out.push((c, amount, rollover));
    }
    out.sort_by_key(|(_, a, _)| -a);
    out
}

pub fn plan(ctx: &Ctx, month: Option<&str>) -> Res {
    let v = ctx.view()?;
    let cur = v.as_of.month();
    let month = month_arg(month, &cur)?;
    let budgets = db::rows(ctx.hub, "SELECT * FROM budget_versions", [])?;
    let txns = arr(&v.d["txns"]);
    let mut p = plan_month(txns, &budgets, &month, &v.tax);
    let days = days_in_month_py(&month);
    let o = p.as_object_mut().unwrap();
    o.insert("has_plan".into(), Value::from(o.is("rows")));
    o.insert("suggested".into(), if budgets.is_empty() {
        suggest_budgets(txns, v.as_of, &v.tax).into_iter().map(|(c, amount, rollover)| json!({"category": c, "amount_cents": amount, "rollover": rollover})).collect()
    } else { json!([]) });
    o.insert("day".into(), if month == cur { Value::from(v.as_of.ymd().2) } else { Value::Null });
    o.insert("days".into(), Value::from(days?));
    o.insert("goals".into(), goals_list(ctx, &v)?);
    Ok(p)
}

fn goals_list(ctx: &Ctx, v: &View) -> Res {
    let accounts = arr(&v.d["accounts"]);
    let balances: HashMap<&str, Value> = accounts.iter().filter(|a| a.s("type") == "depository").map(|a| (a.s("account_id"), a.at("current_cents").clone())).collect();
    let mut out = Vec::new();
    for mut g in db::rows(ctx.hub, "SELECT * FROM goals ORDER BY done_at IS NOT NULL, id", [])? {
        let saved = if g.is("account_id") {
            balances.get(g.s("account_id")).cloned().unwrap_or(Value::Null)
        } else {
            g.at("saved_cents").clone()
        };
        let target = g.at("target_cents").clone();
        let pct = if saved.is_null() { Value::Null } else if truthy(&target) {
            min100(pct1(crate::py::int(&saved), crate::py::int(&target)))
        } else {
            Value::from(0)
        };
        let safe = v.d.at("safe");
        let active_pay: std::collections::HashSet<_> = arr(v.d.at("pay").at("active")).iter().map(|p| p.s("key")).collect();
        let pay = arr(v.d.at("projection").at("occurrences")).iter()
            .filter(|o| o.s("kind") == "pay" && active_pay.contains(o.s("key")) && o.s("date") >= v.as_of.iso().as_str())
            .min_by_key(|o| o.s("date"));
        let timing = if g.is("done_at") { Value::Null }
            else if let Some(pay) = pay { json!({"date": pay.at("date"), "basis": "Review after your expected payday; confirm the deposit and bills first.", "estimate": true}) }
            else if safe.at("complete") == &json!(true) && safe.i("safe_cents") > 0 {
                json!({"date": v.as_of.iso(), "basis": "Review today's safe-to-spend amount before contributing.", "estimate": true})
            } else { Value::Null };
        g.insert("timing".into(), timing);
        let next = if g.i("contribution_cents") > 0 && !g.is("done_at") {
            Day::parse_iso(g.s("contribution_date")).ok().and_then(|anchor| {
                let (cadence, days) = rebuild::engine::parse_cadence(g.s("contribution_cadence"))?;
                rebuild::engine::first_on_or_after(anchor, &cadence, &days, v.as_of.max(anchor)).ok().flatten()
            }).map(|d| d.iso())
        } else { None };
        g.insert("next_contribution_date".into(), json!(next));
        g.insert("software_only".into(), json!(true));
        g.insert("current_cents".into(), saved);
        g.insert("pct".into(), pct);
        out.push(Value::Object(g));
    }
    if !out.iter().any(|g| g.s("kind") == "emergency") {
        let ts = &v.d["ts"];
        let tax = &v.tax;
        let mut ess = 0;
        for b in tax.buckets() {
            if ["fixed", "essential", "debt"].contains(&tax.role(&b)) {
                ess += ts["nodes"].get(&b).ok_or(crash("KeyError"))?.i("typical_cents");
            }
        }
        // The largest, not the first by name: that one may be closed.
        let savings = accounts.iter().filter(|a| a.s("type") == "depository" && a.text("subtype") == "savings")
            .rev().max_by_key(|a| a.at("current_cents").as_i64().unwrap_or(i64::MIN));
        let cur = savings.map(|a| a.at("current_cents").clone()).unwrap_or(Value::Null);
        out.insert(0, json!({"id": null, "name": "Emergency fund", "kind": "emergency", "target_cents": ess, "suggested": true,
            "account_id": savings.map(|a| a.at("account_id").clone()), "current_cents": cur,
            "pct": cur.as_i64().map(|n| if ess != 0 { min100(pct1(n, ess)) } else { Value::from(0) }),
            "note": "One typical month of fixed bills, essentials and debt payments (median of recent full months)."}));
    }
    Ok(Value::Array(out))
}

pub fn goals(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    goals_list(ctx, &v)
}

fn utilization(accounts: &[Value]) -> Value {
    let mut cards = Vec::new();
    let (mut used, mut limit) = (0i64, 0i64);
    for a in accounts {
        if a.s("type") != "credit" || a.at("current_cents").is_null() || a.at("limit_cents").is_null() {
            continue;
        }
        let (bal, lim) = (a.i("current_cents"), a.i("limit_cents"));
        let pct = if lim != 0 { pct1(bal, lim) } else { Value::Null };
        cards.push(json!({"account_id": a.at("account_id"), "name": a.at("name"), "balance_cents": bal, "limit_cents": lim, "pct": pct}));
        used += bal;
        limit += lim;
    }
    json!({"cards": cards, "balance_cents": used, "limit_cents": limit, "pct": if limit != 0 { pct1(used, limit) } else { Value::Null }})
}

pub fn accounts(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let txns = arr(&d["txns"]);
    let valuation = crate::valuation::current(ctx)?;
    let accts = arr(&valuation["accounts"]);
    let mut by_acct: HashMap<&str, Vec<&Value>> = HashMap::new();
    for t in txns {
        by_acct.entry(t.s("account_id")).or_default().push(t);
    }
    let mut out = Vec::new();
    for a in accts {
        let own = by_acct.get(a.s("account_id")).map(Vec::as_slice).unwrap_or(&[]);
        let hist = if a.at("current_cents").is_null() { vec![] } else { engine::daily_balances(a.i("current_cents"), own, v.as_of, 90, a.s("type") == "credit" || a.is("owed_unsigned")) };
        let mut o = a.as_object().cloned().unwrap_or_default();
        o.insert("history".into(), Value::Array(hist.into_iter().map(|(dd, c)| json!({"date": dd, "cents": c})).collect()));
        o.insert("txn_count".into(), Value::from(own.len()));
        out.push(Value::Object(o));
    }
    let items = db::rows(ctx.money, "SELECT item_id, env, institution_name FROM items", [])?;
    Ok(json!({"accounts": out, "same_accounts": crate::same::same_accounts(accts, &items), "utilization": utilization(accts), "net_worth": valuation.at("net_worth"),
        "net_worth_history": crate::home::net_worth_history(&v, valuation.at("net_worth"))?,
        "manual_assets":valuation.at("assets"),"manual_debts":valuation.at("debts"),
        "manual_history":valuation.at("manual_history"),"valuation_snapshots":crate::valuation::snapshots(ctx)?,
        "reconcile": {"ok": d["reconcile"]["ok"]}}))
}

pub fn account(ctx: &Ctx, aid: &str) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let tax = &v.tax;
    let accts = arr(&d["accounts"]);
    let Some(a) = accts.iter().find(|x| x.s("account_id") == aid) else { return Err(err(404, "no such account")) };
    let own: Vec<&Value> = arr(&d["txns"]).iter().filter(|t| t.s("account_id") == aid).collect();
    let hist = if a.at("current_cents").is_null() { vec![] } else { engine::daily_balances(a.i("current_cents"), &own, v.as_of, 365, a.s("type") == "credit" || a.is("owed_unsigned")) };
    let names = account_names(accts);
    let months = month_range(&own, v.as_of);
    let months = &months[months.len().saturating_sub(24)..];
    let spend: Vec<&Value> = own.iter().copied().filter(|t| is_spend(t)).collect();
    let mut o = a.as_object().cloned().unwrap_or_default();
    o.insert("history".into(), Value::Array(hist.into_iter().map(|(dd, c)| json!({"date": dd, "cents": c})).collect()));
    o.insert("monthly".into(), monthly_series(&spend, months));
    o.insert("transactions".into(), Value::Array(own.iter().take(300).map(|t| txn_view(t, &names, tax)).collect()));
    o.insert("txn_count".into(), Value::from(own.len()));
    o.insert("recent".into(), Value::Array(own.iter().take(20).map(|t| txn_view(t, &names, tax)).collect()));
    Ok(Value::Object(o))
}
