use std::collections::{BTreeMap, HashSet};

use indexmap::IndexMap;
use money_core::{Cents, Day};
use rusqlite::Connection;
use serde_json::{Value, json};

use crate::categorize::in_tx;
use crate::pyv::{
    Fail, Obj, R, cents, dumps_obj, dumps_sorted, get_setting, head, i, letters, loads_obj, now,
    one_i64, py_eq, rows, s, set_setting, truthy,
};
use crate::tax::Tax;

pub const WINDOW: (i64, i64) = (-1, 5);
const TWIN_DAYS: i64 = 1;
const MAX_PARTS: usize = 12;
const MAX_ASK: usize = 3;
pub const STORE_MAP: &str = "receipts.store_merchants";
pub const LIVE: [&str; 2] = ["linked", "pending_hint"];
pub const COUNTING: [&str; 5] = ["decoded", "linked", "pending_hint", "asked", "unmatched"];

pub type Bank = IndexMap<String, Value>;

#[derive(Debug, Clone)]
pub struct Want {
    pub status: String,
    pub rows: IndexMap<String, (String, Option<String>, Value)>,
    pub parts: Vec<(String, i64, String, Cents)>,
    pub m: Option<Obj>,
}

pub fn nothing() -> Want {
    Want {
        status: "decoded".into(),
        rows: IndexMap::new(),
        parts: vec![],
        m: None,
    }
}

fn ts<'a>(t: &'a Value, k: &str) -> Option<&'a str> {
    t.get(k).and_then(Value::as_str)
}

fn tc(t: &Value, k: &str) -> Option<Cents> {
    t.get(k).and_then(Value::as_i64).map(Cents)
}

pub fn day(t: &Value) -> String {
    let d = [ts(t, "authorized_date"), ts(t, "date")]
        .into_iter()
        .flatten()
        .find(|x| !x.is_empty())
        .unwrap_or("");
    head(d, 10).to_string()
}

pub fn snapshot(t: &Value) -> Obj {
    let mut out = Obj::new();
    out.insert(
        "account_id".into(),
        t.get("account_id").cloned().unwrap_or(Value::Null),
    );
    out.insert(
        "amount_cents".into(),
        t.get("amount_cents").cloned().unwrap_or(Value::Null),
    );
    out.insert("date".into(), Value::String(day(t)));
    out.insert(
        "merchant_key".into(),
        t.get("merchant_key").cloned().unwrap_or(Value::Null),
    );
    out
}

pub fn known_store(store: Option<&str>) -> bool {
    let k = letters(store);
    k.len() >= 3 && k != "generic"
}

pub fn learned(conn: &Connection) -> R<Obj> {
    let raw = get_setting(conn, STORE_MAP)?
        .filter(|r| !r.is_empty())
        .unwrap_or_else(|| "{}".into());
    Ok(match serde_json::from_str::<Value>(&raw) {
        Ok(Value::Object(m)) => m,
        _ => Obj::new(),
    })
}

fn words(text: &str) -> Vec<String> {
    let mut out = vec![];
    let mut cur = String::new();
    for c in text.to_lowercase().chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() {
            cur.push(c);
        } else if !cur.is_empty() {
            out.push(std::mem::take(&mut cur));
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

pub fn store_match(store: Option<&str>, t: &Value, learned_map: &Obj) -> bool {
    let st = letters(store);
    if !known_store(store) {
        return false;
    }
    let mk = t.get("merchant_key").cloned().unwrap_or(Value::Null);
    if let Some(have) = learned_map.get(&st).filter(|v| truthy(Some(v))) {
        let hit = match have {
            Value::Array(a) => a.iter().any(|x| py_eq(x, &mk)),
            Value::Object(m) => mk.as_str().is_some_and(|k| m.contains_key(k)),
            Value::String(h) => mk.as_str().is_some_and(|k| h.contains(k)),
            _ => false,
        };
        if hit {
            return true;
        }
    }
    for key in ["merchant_key", "merchant", "merchant_name"] {
        let w = words(ts(t, key).unwrap_or(""));
        for i in 0..w.len() {
            let mut acc = String::new();
            for wj in &w[i..] {
                acc.push_str(wj);
                if acc == st {
                    return true;
                }
                if acc.len() >= st.len() {
                    break;
                }
            }
        }
    }
    false
}

pub fn learn(conn: &Connection, store: Option<&str>, merchant_key: &str) -> R<bool> {
    let st = letters(store);
    if !known_store(store) {
        return Ok(false);
    }
    let mut m = learned(conn)?;
    let mut have: Vec<Value> = match m.get(&st) {
        Some(Value::Array(a)) => a.clone(),
        Some(Value::Object(o)) => o.keys().map(|k| Value::String(k.clone())).collect(),
        Some(Value::String(x)) => x.chars().map(|c| Value::String(c.into())).collect(),
        _ => vec![],
    };
    if have.iter().any(|x| x.as_str() == Some(merchant_key)) {
        return Ok(false);
    }
    have.push(Value::String(merchant_key.into()));
    if have.iter().any(|x| !x.is_string()) {
        return Err(Fail::Py("TypeError"));
    }
    have.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
    m.insert(st, Value::Array(have));
    set_setting(conn, STORE_MAP, &dumps_sorted(&Value::Object(m)))?;
    Ok(true)
}

pub fn receipt_counts(r: &Obj) -> bool {
    let st = s(r, "status");
    !matches!(st, Some("deleted" | "duplicate"))
        && !(st == Some("asked") && truthy(r.get("duplicate_of")))
}

pub fn match_info(r: &Obj) -> Option<Obj> {
    match loads_obj(s(r, "checks")).shift_remove("match") {
        Some(Value::Object(m)) => Some(m),
        _ => None,
    }
}

pub fn lines_total(conn: &Connection, rid: i64) -> R<Cents> {
    one_i64(
        conn,
        "SELECT coalesce(sum(coalesce(line_cents,0) - discount_cents + tax_cents), 0) FROM receipt_items WHERE receipt_id=?",
        [rid],
    )
    .map(Cents)
}

fn by_value_then_key(cur: &IndexMap<String, Cents>, max: bool) -> String {
    let it = cur.iter().map(|(k, v)| (*v, k.clone()));
    if max { it.max() } else { it.min() }
        .map(|(_, k)| k)
        .unwrap_or_default()
}

pub fn fold(parts: &IndexMap<String, Cents>, tax: &Tax) -> Vec<(String, Cents)> {
    let mut cur = parts.clone();
    let mut guard = 0;
    while cur.len() > MAX_PARTS {
        guard += 1;
        let small = by_value_then_key(&cur, false);
        let v = cur.shift_remove(&small).unwrap_or(Cents::ZERO);
        let parent = tax.parent(&small).filter(|p| !p.is_empty() && guard < 1000);
        let target = match parent {
            Some(p) => tax.normalise(Some(p)),
            None => by_value_then_key(&cur, true),
        };
        *cur.entry(target).or_insert(Cents::ZERO) += v;
    }
    let mut out: Vec<(String, Cents)> = cur.into_iter().collect();
    out.sort_by(|a, b| (-a.1, &a.0).cmp(&(-b.1, &b.0)));
    out
}

pub fn parts(
    conn: &Connection,
    rid: i64,
    base_cat: Option<&str>,
    tax: &Tax,
    net: bool,
) -> R<Option<Vec<(String, Cents)>>> {
    let mut sums: IndexMap<String, Cents> = IndexMap::new();
    for it in rows(
        conn,
        "SELECT category, line_cents, discount_cents, tax_cents FROM receipt_items WHERE receipt_id=? ORDER BY line",
        [rid],
    )? {
        let cat = match s(&it, "category").filter(|c| !c.is_empty()) {
            Some(c) => tax.normalise(Some(c)),
            None => tax.normalise(base_cat),
        };
        let c = |k: &str| cents(&it, k).unwrap_or(Cents::ZERO);
        let v = c("line_cents") - c("discount_cents") + c("tax_cents");
        *sums.entry(cat).or_insert(Cents::ZERO) += v;
    }
    if sums.values().any(|v| *v < Cents::ZERO) {
        if !net || sums.values().copied().sum::<Cents>() <= Cents::ZERO {
            return Ok(None);
        }
        while sums.values().any(|v| *v < Cents::ZERO) {
            let neg = by_value_then_key(&sums, false);
            let big = by_value_then_key(&sums, true);
            let v = sums.shift_remove(&neg).unwrap_or(Cents::ZERO);
            *sums.get_mut(&big).expect("biggest part") += v;
        }
    }
    let pos: IndexMap<String, Cents> = sums.into_iter().filter(|(_, v)| *v > Cents::ZERO).collect();
    Ok(Some(fold(&pos, tax)))
}

pub fn user_edit(conn: &Connection, tid: &str) -> R<(Option<&'static str>, Option<String>)> {
    if crate::pyv::exists(
        conn,
        "SELECT 1 FROM txn_splits WHERE transaction_id=? AND source != 'receipt' LIMIT 1",
        [tid],
    )? {
        return Ok((Some("split"), None));
    }
    if let Some(r) = rows(
        conn,
        "SELECT category FROM txn_overrides WHERE transaction_id=?",
        [tid],
    )?
    .pop()
        && let Some(c) = s(&r, "category").filter(|c| !c.is_empty())
    {
        return Ok((Some("category"), Some(c.to_string())));
    }
    Ok((None, None))
}

fn tids(conn: &Connection, sql: &str, rid: i64) -> R<HashSet<String>> {
    Ok(rows(conn, sql, [rid])?
        .iter()
        .filter_map(|r| s(r, "transaction_id").map(String::from))
        .collect())
}

fn all_tids(conn: &Connection, sql: &str) -> R<HashSet<String>> {
    Ok(rows(conn, sql, [])?
        .iter()
        .filter_map(|r| s(r, "transaction_id").map(String::from))
        .collect())
}

pub fn claimed(conn: &Connection, rid: i64) -> R<HashSet<String>> {
    tids(
        conn,
        "SELECT l.transaction_id FROM receipt_links l JOIN receipts r ON r.id=l.receipt_id WHERE l.state IN ('linked','pending_hint') \
         AND l.receipt_id != ? AND r.status NOT IN ('deleted','duplicate') AND NOT (r.status='asked' AND r.duplicate_of IS NOT NULL)",
        rid,
    )
}

pub fn rejected(conn: &Connection, rid: i64) -> R<HashSet<String>> {
    tids(
        conn,
        "SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='rejected'",
        rid,
    )
}

pub fn candidates(
    r: &Obj,
    bank: &Bank,
    skip: &HashSet<String>,
    learned_map: &Obj,
) -> Vec<(Value, bool)> {
    let total = cents(r, "total_cents").unwrap_or(Cents::ZERO);
    let Some(pa) = s(r, "purchased_at").filter(|p| !p.is_empty()) else {
        return vec![];
    };
    if total <= Cents::ZERO {
        return vec![];
    }
    let Ok(rd) = Day::parse_iso(head(pa, 10)) else {
        return vec![];
    };
    let known = known_store(s(r, "store"));
    let checks=loads_obj(s(r,"checks"));
    let currency=checks.get("intake").and_then(|v|v.get("currency")).and_then(Value::as_str).filter(|s|!s.is_empty());
    let mut out = vec![];
    for (tid, t) in bank {
        if currency.is_some_and(|currency|!ts(t,"currency").filter(|s|!s.is_empty()).unwrap_or("USD").eq_ignore_ascii_case(currency)){continue;}
        if tc(t, "amount_cents") != Some(-total) || skip.contains(tid) {
            continue;
        }
        let Ok(d) = Day::parse_iso(&day(t)) else {
            continue;
        };
        let diff = d.days_since(rd);
        if !(WINDOW.0..=WINDOW.1).contains(&diff) {
            continue;
        }
        let strong = store_match(s(r, "store"), t, learned_map);
        if known && !strong {
            continue;
        }
        out.push((t.clone(), strong, diff.abs()));
    }
    out.sort_by(|a, b| {
        let key = |c: &(Value, bool, i64)| {
            (
                truthy(c.0.get("pending")),
                !c.1,
                c.2,
                day(&c.0),
                ts(&c.0, "transaction_id").unwrap_or("").to_string(),
            )
        };
        key(a).cmp(&key(b))
    });
    out.into_iter().map(|(t, s, _)| (t, s)).collect()
}

fn tid_of(t: &Value) -> String {
    ts(t, "transaction_id").unwrap_or("").to_string()
}

pub fn want_linked(
    conn: &Connection,
    r: &Obj,
    t: &Value,
    tax: &Tax,
    m: Option<&Obj>,
) -> R<Option<Want>> {
    let net = m.is_some_and(|m| truthy(m.get("netted")));
    let rid = i(r, "id").unwrap_or(0);
    let Some(p) = parts(conn, rid, ts(t, "category"), tax, net)? else {
        return Ok(None);
    };
    let amount = tc(t, "amount_cents").unwrap_or(Cents::ZERO);
    if p.iter().map(|(_, v)| *v).sum::<Cents>() != amount.checked_abs()? || p.is_empty() {
        return Ok(None);
    }
    let tid = tid_of(t);
    let mut rws = IndexMap::new();
    if p.len() == 1 {
        rws.insert(tid, ("linked".into(), Some(p[0].0.clone()), t.clone()));
        return Ok(Some(Want {
            status: "linked".into(),
            rows: rws,
            parts: vec![],
            m: m.cloned(),
        }));
    }
    rws.insert(tid.clone(), ("linked".into(), None, t.clone()));
    let parts = p
        .into_iter()
        .enumerate()
        .map(|(k, (cat, cents))| (tid.clone(), k as i64 + 1, cat, cents))
        .collect();
    Ok(Some(Want {
        status: "linked".into(),
        rows: rws,
        parts,
        m: m.cloned(),
    }))
}

pub fn want_asked(cands: &[Value], m: Obj) -> Want {
    let take: Vec<&Value> = cands.iter().take(MAX_ASK).collect();
    let mut rws = IndexMap::new();
    for t in &take {
        rws.insert(tid_of(t), ("asked".into(), None, (*t).clone()));
    }
    let mut m = m;
    m.insert(
        "candidates".into(),
        Value::Array(take.iter().map(|t| Value::String(tid_of(t))).collect()),
    );
    Want {
        status: "asked".into(),
        rows: rws,
        parts: vec![],
        m: Some(m),
    }
}

fn with(m: Option<&Obj>, k: &str, v: Value) -> Obj {
    let mut out = m.cloned().unwrap_or_default();
    out.insert(k.into(), v);
    out
}

pub fn want_single(
    conn: &Connection,
    r: &Obj,
    t: &Value,
    tax: &Tax,
    extra: Option<&Obj>,
) -> R<Option<Want>> {
    let Some(mut w) = want_linked(conn, r, t, tax, extra)? else {
        return Ok(None);
    };
    let (mut kind, cat) = user_edit(conn, &tid_of(t))?;
    let one = w.rows.values().next().and_then(|v| v.1.clone());
    if kind == Some("category") && one.is_some() && Some(tax.normalise(cat.as_deref())) == one {
        kind = None;
    }
    if let Some(kind) = kind {
        return Ok(Some(want_asked(
            std::slice::from_ref(t),
            with(extra, "reason", json!(format!("user_{kind}"))),
        )));
    }
    if let Some(e) = extra.filter(|e| !e.is_empty()) {
        w.m = Some(e.clone());
    }
    Ok(Some(w))
}

struct Current {
    r: Obj,
    rows: IndexMap<String, Obj>,
    parts: Vec<(Value, Value, Value, Value)>,
}

fn current(conn: &Connection, rid: i64) -> R<Current> {
    let r = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?
        .pop()
        .ok_or(Fail::Py("TypeError"))?;
    let rws = rows(
        conn,
        "SELECT * FROM receipt_links WHERE receipt_id=? AND state != 'rejected'",
        [rid],
    )?
    .into_iter()
    .map(|x| (s(&x, "transaction_id").unwrap_or("").to_string(), x))
    .collect();
    let parts = rows(
        conn,
        "SELECT transaction_id, part, category, amount_cents FROM txn_splits WHERE receipt_id=? AND source='receipt' ORDER BY transaction_id, part",
        [rid],
    )?
    .into_iter()
    .map(|x| {
        let g = |k: &str| x.get(k).cloned().unwrap_or(Value::Null);
        (g("transaction_id"), g("part"), g("category"), g("amount_cents"))
    })
    .collect();
    Ok(Current {
        r,
        rows: rws,
        parts,
    })
}

fn same_parts(cur: &[(Value, Value, Value, Value)], want: &[(String, i64, String, Cents)]) -> bool {
    cur.len() == want.len()
        && cur.iter().zip(want).all(|(a, b)| {
            py_eq(&a.0, &json!(b.0))
                && py_eq(&a.1, &json!(b.1))
                && py_eq(&a.2, &json!(b.2))
                && py_eq(&a.3, &json!(b.3))
        })
}

fn opt(v: Option<&Value>) -> Value {
    v.cloned().unwrap_or(Value::Null)
}

fn reason(m: Option<&Value>) -> Value {
    match m {
        Some(Value::Object(o)) => opt(o.get("reason")),
        Some(v) if truthy(Some(v)) => Value::Null,
        _ => Value::Null,
    }
}

pub fn settle(conn: &Connection, rid: i64, want: &Want, stamp: Option<&str>) -> R<bool> {
    let cur = current(conn, rid)?;
    let mut chk = loads_obj(s(&cur.r, "checks"));
    let want_m = want.m.clone().map_or(Value::Null, Value::Object);
    let link_key = |state: &Value, cat: &Value| (state.clone(), cat.clone());
    let same_rows = cur.rows.len() == want.rows.len()
        && cur.rows.iter().all(|(k, v)| {
            want.rows.get(k).is_some_and(|w| {
                let (a, b) = link_key(&opt(v.get("state")), &opt(v.get("category")));
                py_eq(&a, &json!(w.0)) && py_eq(&b, &json!(w.1))
            })
        });
    let same = same_rows
        && same_parts(&cur.parts, &want.parts)
        && s(&cur.r, "status") == Some(want.status.as_str())
        && py_eq(&opt(chk.get("match")), &want_m);
    if same {
        return Ok(false);
    }
    let stamp = stamp.map_or_else(now, String::from);
    for tid in cur.rows.keys() {
        if !want.rows.contains_key(tid) {
            conn.execute(
                "DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?",
                rusqlite::params![rid, tid],
            )?;
        }
    }
    for (tid, (state, cat, t)) in &want.rows {
        let old = cur.rows.get(tid);
        if let Some(old) = old {
            if py_eq(&opt(old.get("state")), &json!(state))
                && py_eq(&opt(old.get("category")), &json!(cat))
            {
                continue;
            }
            conn.execute(
                "UPDATE receipt_links SET state=?, category=?, updated_at=? WHERE receipt_id=? AND transaction_id=?",
                rusqlite::params![state, cat, stamp, rid, tid],
            )?;
        } else {
            let sn = snapshot(t);
            let g = |k: &str| crate::pyv::sql_value(&sn[k]);
            conn.execute(
                "DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?",
                rusqlite::params![rid, tid],
            )?;
            conn.execute(
                "INSERT INTO receipt_links(receipt_id, transaction_id, state, category, created_at, updated_at, snap_account_id, \
                 snap_amount_cents, snap_date, snap_merchant_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
                rusqlite::params![rid, tid, state, cat, stamp, stamp, g("account_id"), g("amount_cents"), g("date"), g("merchant_key")],
            )?;
        }
    }
    if !same_parts(&cur.parts, &want.parts) {
        conn.execute(
            "DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt'",
            [rid],
        )?;
        for (tid, part, cat, cents) in &want.parts {
            conn.execute(
                "INSERT INTO txn_splits(transaction_id, part, category, amount_cents, created_at, source, receipt_id) VALUES(?,?,?,?,?,?,?)",
                rusqlite::params![tid, part, cat, cents.0, stamp, "receipt", rid],
            )?;
        }
    }
    let old_reason = reason(chk.get("match"));
    let new_reason = reason(want.m.as_ref().map(|m| Value::Object(m.clone())).as_ref());
    if !py_eq(&old_reason, &new_reason) {
        conn.execute(
            "DELETE FROM check_marks WHERE key=? AND action='later'",
            [format!("match:{rid}")],
        )?;
    }
    match &want.m {
        None => {
            chk.shift_remove("match");
        }
        Some(m) => {
            chk.insert("match".into(), Value::Object(m.clone()));
        }
    }
    conn.execute(
        "UPDATE receipts SET status=?, checks=?, updated_at=? WHERE id=?",
        rusqlite::params![want.status, dumps_obj(&chk), stamp, rid],
    )?;
    Ok(true)
}

fn pick(m: &Obj, keys: &[&str]) -> Obj {
    m.iter()
        .filter(|(k, _)| keys.contains(&k.as_str()))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect()
}

fn m_get<'a>(m: Option<&'a Obj>, k: &str) -> Option<&'a Value> {
    m.and_then(|m| m.get(k))
}

pub fn match_one(
    conn: &Connection,
    r: &Obj,
    bank: &Bank,
    tax: &Tax,
    learned_map: &Obj,
) -> R<String> {
    let rid = i(r, "id").unwrap_or(0);
    let links = rows(
        conn,
        "SELECT * FROM receipt_links WHERE receipt_id=?",
        [rid],
    )?;
    let tid = |ln: &Obj| s(ln, "transaction_id").unwrap_or("").to_string();
    if links.iter().any(|ln| !bank.contains_key(&tid(ln))) {
        return Ok("twin".into());
    }
    let m = match_info(r);
    let m = m.as_ref();
    let total = cents(r, "total_cents").unwrap_or(Cents::ZERO);
    if let Some(live) = links.iter().find(|ln| s(ln, "state") == Some("linked")) {
        if truthy(m_get(m, "kept")) {
            return Ok("linked".into());
        }
        let t = &bank[&tid(live)];
        if let Some(w) = want_linked(conn, r, t, tax, m)? {
            settle(conn, rid, &w, None)?;
        }
        return Ok("linked".into());
    }
    let hint = links
        .iter()
        .find(|ln| s(ln, "state") == Some("pending_hint"));
    let by_user = m_get(m, "by").and_then(Value::as_str) == Some("user");
    if let Some(hint) = hint
        && by_user
    {
        let t = &bank[&tid(hint)];
        if truthy(t.get("pending")) {
            return Ok("pending_hint".into());
        }
        if tc(t, "amount_cents") != Some(-total) {
            let mut a = Obj::new();
            a.insert("by".into(), json!("user"));
            a.insert("reason".into(), json!("amount"));
            settle(conn, rid, &want_asked(std::slice::from_ref(t), a), None)?;
            return Ok("asked".into());
        }
        let extra = pick(m.expect("user choice"), &["by", "netted"]);
        let want = want_single(conn, r, t, tax, Some(&extra))?;
        let linked = want.as_ref().is_some_and(|w| w.status == "linked");
        let w = want.unwrap_or_else(|| want_asked(std::slice::from_ref(t), user_reason("lines")));
        settle(conn, rid, &w, None)?;
        return Ok(if linked { "linked" } else { "asked" }.into());
    }
    if by_user && m_get(m, "reason").and_then(Value::as_str) == Some("amount") {
        let asked = links.iter().find(|ln| s(ln, "state") == Some("asked"));
        let t = asked.and_then(|a| bank.get(&tid(a)));
        if let Some(t) = t
            && !truthy(t.get("pending"))
            && tc(t, "amount_cents") == Some(-total)
        {
            let mut extra = Obj::new();
            extra.insert("by".into(), json!("user"));
            let want = want_single(conn, r, t, tax, Some(&extra))?;
            let status = want
                .as_ref()
                .map_or("asked".to_string(), |w| w.status.clone());
            let w =
                want.unwrap_or_else(|| want_asked(std::slice::from_ref(t), user_reason("lines")));
            settle(conn, rid, &w, None)?;
            return Ok(status);
        }
        if t.is_some() {
            return Ok("asked".into());
        }
    }
    if json!(lines_total(conn, rid)?) != r.get("total_cents").cloned().unwrap_or(Value::Null) {
        return Ok("unbalanced".into());
    }
    let reason = m_get(m, "reason").and_then(Value::as_str);
    let skip: HashSet<String> = rejected(conn, rid)?
        .union(&claimed(conn, rid)?)
        .cloned()
        .collect();
    if let Some(m) = m.filter(|_| reason == Some("twin_lost") && by_user) {
        let cs: Vec<Value> = candidates(r, bank, &skip, learned_map)
            .into_iter()
            .map(|(t, _)| t)
            .collect();
        let keep: Obj = m
            .iter()
            .filter(|(k, _)| k.as_str() != "candidates")
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        settle(conn, rid, &want_asked(&cs, keep), None)?;
        return Ok("asked".into());
    }
    let cands = candidates(r, bank, &skip, learned_map);
    let posted: Vec<&Value> = cands
        .iter()
        .filter(|(t, _)| !truthy(t.get("pending")))
        .map(|(t, _)| t)
        .collect();
    let carry: Option<Obj> = m
        .and_then(|m| m.get("pending"))
        .filter(|p| truthy(Some(p)))
        .map(|p| {
            let mut c = Obj::new();
            c.insert("pending".into(), p.clone());
            c
        });
    let carry_or_empty = || carry.clone().unwrap_or_default();
    let want = if cands.len() == 1 && cands[0].1 && !posted.is_empty() {
        match want_single(conn, r, &cands[0].0, tax, carry.as_ref())? {
            Some(w) => w,
            None => want_asked(
                std::slice::from_ref(&cands[0].0),
                with(Some(&carry_or_empty()), "reason", json!("lines")),
            ),
        }
    } else if posted.is_empty() && cands.len() == 1 && cands[0].1 {
        let t = &cands[0].0;
        let mut rws = IndexMap::new();
        rws.insert(tid_of(t), ("pending_hint".into(), None, t.clone()));
        Want {
            status: "pending_hint".into(),
            rows: rws,
            parts: vec![],
            m: None,
        }
    } else if !cands.is_empty() {
        let why = if cands.iter().any(|(_, s)| *s) {
            "several"
        } else {
            "store_unknown"
        };
        let ts: Vec<Value> = cands.iter().map(|(t, _)| t.clone()).collect();
        want_asked(&ts, with(Some(&carry_or_empty()), "reason", json!(why)))
    } else if let Some(m) = m.filter(|_| reason == Some("twin_lost")) {
        Want {
            status: "asked".into(),
            rows: IndexMap::new(),
            parts: vec![],
            m: Some(with(Some(m), "candidates", json!([]))),
        }
    } else if s(r, "status") == Some("unmatched") {
        Want {
            status: "unmatched".into(),
            ..nothing()
        }
    } else {
        nothing()
    };
    settle(conn, rid, &want, None)?;
    Ok(want.status)
}

fn user_reason(why: &str) -> Obj {
    let mut a = Obj::new();
    a.insert("by".into(), json!("user"));
    a.insert("reason".into(), json!(why));
    a
}

fn pend_of(ln: &Obj) -> Obj {
    let mut p = Obj::new();
    for (k, c) in [
        ("account_id", "snap_account_id"),
        ("amount_cents", "snap_amount_cents"),
        ("date", "snap_date"),
        ("merchant_key", "snap_merchant_key"),
    ] {
        p.insert(k.into(), opt(ln.get(c)));
    }
    p
}

pub fn twins(
    conn: &Connection,
    bank: &Bank,
    tax: &Tax,
    counts: &mut BTreeMap<String, i64>,
) -> R<()> {
    let mut bump = |k: &str| *counts.entry(k.into()).or_insert(0) += 1;
    for ln in rows(
        conn,
        "SELECT * FROM receipt_links ORDER BY receipt_id, transaction_id",
        [],
    )? {
        let tid = s(&ln, "transaction_id").unwrap_or("").to_string();
        let rid = i(&ln, "receipt_id").unwrap_or(0);
        if bank.contains_key(&tid) {
            continue;
        }
        let r = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?
            .pop()
            .unwrap_or_default();
        let mut hits: Vec<&Value> = bank
            .values()
            .filter(|t| {
                ts(t, "pending_transaction_id") == Some(tid.as_str()) && !truthy(t.get("pending"))
            })
            .collect();
        if hits.is_empty() && truthy(ln.get("snap_date")) {
            let sd = s(&ln, "snap_date").and_then(|d| Day::parse_iso(d).ok());
            if let Some(sd) = sd {
                let mut out = vec![];
                for t in bank.values() {
                    if truthy(t.get("pending"))
                        || !py_eq(&opt(t.get("account_id")), &opt(ln.get("snap_account_id")))
                        || !py_eq(
                            &opt(t.get("amount_cents")),
                            &opt(ln.get("snap_amount_cents")),
                        )
                        || !py_eq(
                            &opt(t.get("merchant_key")),
                            &opt(ln.get("snap_merchant_key")),
                        )
                    {
                        continue;
                    }
                    let d = Day::parse_iso(&day(t)).map_err(|_| Fail::Py("ValueError"))?;
                    if d.days_since(sd).abs() <= TWIN_DAYS {
                        out.push(t);
                    }
                }
                hits = out;
            }
        }
        hits.sort_by(|a, b| ts(a, "transaction_id").cmp(&ts(b, "transaction_id")));
        if s(&ln, "state") == Some("rejected") {
            let have = if hits.len() == 1 {
                crate::pyv::exists(
                    conn,
                    "SELECT 1 FROM receipt_links WHERE receipt_id=? AND transaction_id=?",
                    rusqlite::params![rid, tid_of(hits[0])],
                )?
            } else {
                true
            };
            if !have {
                conn.execute(
                    "UPDATE receipt_links SET transaction_id=?, updated_at=? WHERE receipt_id=? AND transaction_id=?",
                    rusqlite::params![tid_of(hits[0]), now(), rid, tid],
                )?;
                bump("rejection_moved");
            } else {
                conn.execute(
                    "DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?",
                    rusqlite::params![rid, tid],
                )?;
                bump("rejection_dropped");
            }
            continue;
        }
        if s(&ln, "state") == Some("pending_hint") && !r.is_empty() && receipt_counts(&r) {
            let skip: HashSet<String> = rejected(conn, rid)?
                .union(&claimed(conn, rid)?)
                .cloned()
                .collect();
            let hits: Vec<Value> = hits
                .into_iter()
                .filter(|t| !skip.contains(&tid_of(t)))
                .cloned()
                .collect();
            let pend = pend_of(&ln);
            conn.execute(
                "DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?",
                rusqlite::params![rid, tid],
            )?;
            let mine = match_info(&r)
                .map(|m| pick(&m, &["by", "netted"]))
                .unwrap_or_default();
            let want = if hits.len() == 1 {
                want_single(
                    conn,
                    &r,
                    &hits[0],
                    tax,
                    Some(&mine).filter(|m| !m.is_empty()),
                )?
            } else {
                None
            };
            let want = match want {
                Some(w) => {
                    bump("twin_moved");
                    w
                }
                None => {
                    let mut a = Obj::new();
                    if mine.get("by").and_then(Value::as_str) == Some("user") {
                        a.insert("by".into(), json!("user"));
                    }
                    a.insert("reason".into(), json!("twin_lost"));
                    a.insert("pending".into(), Value::Object(pend));
                    bump("twin_asked");
                    want_asked(&hits, a)
                }
            };
            settle(conn, rid, &want, None)?;
            continue;
        }
        conn.execute(
            "DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?",
            rusqlite::params![rid, tid],
        )?;
        conn.execute(
            "DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt' AND transaction_id=?",
            rusqlite::params![rid, tid],
        )?;
        if !r.is_empty()
            && matches!(s(&r, "status"), Some("linked" | "pending_hint" | "asked"))
            && receipt_counts(&r)
        {
            let m = match_info(&r);
            let left = one_i64(
                conn,
                "SELECT count(*) FROM receipt_links WHERE receipt_id=? AND state != 'rejected'",
                [rid],
            )?;
            let reason = m_get(m.as_ref(), "reason").and_then(Value::as_str);
            if left == 0
                && m_get(m.as_ref(), "by").and_then(Value::as_str) == Some("user")
                && reason != Some("twin_lost")
            {
                let mut a = user_reason("twin_lost");
                a.insert("pending".into(), Value::Object(pend_of(&ln)));
                settle(conn, rid, &want_asked(&[], a), None)?;
            } else if left == 0 && !(m.is_some() && reason == Some("twin_lost")) {
                settle(conn, rid, &nothing(), None)?;
            }
        }
        bump("vanished_dropped");
    }
    Ok(())
}

pub fn run(
    conn: &Connection,
    bank: &Bank,
    tax: &Tax,
    receipt_ids: Option<&HashSet<i64>>,
    find_twins: bool,
) -> R<Value> {
    let mut counts: BTreeMap<String, i64> = BTreeMap::new();
    if find_twins {
        twins(conn, bank, tax, &mut counts)?;
    }
    let learned_map = learned(conn)?;
    for r in rows(
        conn,
        "SELECT * FROM receipts WHERE status IN (?,?,?,?,?) ORDER BY id",
        rusqlite::params_from_iter(COUNTING),
    )? {
        if receipt_ids.is_some_and(|ids| !ids.contains(&i(&r, "id").unwrap_or(0))) {
            continue;
        }
        let k = if receipt_counts(&r) {
            match_one(conn, &r, bank, tax, &learned_map)?
        } else {
            "same_as_question".into()
        };
        *counts.entry(k).or_insert(0) += 1;
    }
    Ok(Value::Object(
        counts.into_iter().map(|(k, v)| (k, json!(v))).collect(),
    ))
}

pub trait BankSource {
    fn view(&mut self, conn: &Connection, tax: &Tax) -> R<Bank>;
    fn ids(&mut self) -> R<HashSet<String>>;
}

pub fn verified_pass(
    conn: &Connection,
    src: &mut dyn BankSource,
    tax: &Tax,
    receipt_ids: Option<&HashSet<i64>>,
    find_twins: bool,
) -> R<Value> {
    let mut counts = Value::Object(Obj::new());
    for attempt in [1, 2] {
        let bank = src.view(conn, tax)?;
        conn.execute_batch("SAVEPOINT match_pass")?;
        let got = run(conn, &bank, tax, receipt_ids, find_twins).and_then(|c| Ok((c, src.ids()?)));
        let (c, ids) = match got {
            Ok(v) => v,
            Err(e) => {
                conn.execute_batch("ROLLBACK TO match_pass; RELEASE match_pass")?;
                return Err(e);
            }
        };
        counts = c;
        let gone: HashSet<&String> = bank.keys().filter(|k| !ids.contains(*k)).collect();
        let mut named = all_tids(conn, "SELECT transaction_id FROM receipt_links")?;
        named.extend(all_tids(
            conn,
            "SELECT transaction_id FROM txn_splits WHERE source='receipt'",
        )?);
        let hit = gone.iter().any(|g| named.contains(*g));
        if !hit || attempt == 2 {
            conn.execute_batch("RELEASE match_pass")?;
            if hit && let Value::Object(o) = &mut counts {
                o.insert("stale_view".into(), json!(1));
            }
            return Ok(counts);
        }
        conn.execute_batch("ROLLBACK TO match_pass; RELEASE match_pass")?;
    }
    Ok(counts)
}

pub fn after_decode(
    conn: &Connection,
    rid: i64,
    src: Option<&mut dyn BankSource>,
    tax: &Tax,
) -> R<()> {
    let status: String = conn.query_row("SELECT status FROM receipts WHERE id=?", [rid], |r| {
        r.get(0)
    })?;
    let Some(src) = src.filter(|_| COUNTING.contains(&status.as_str())) else {
        return Ok(());
    };
    match verified_pass(conn, src, tax, Some(&HashSet::from([rid])), false) {
        Err(Fail::Sql(_)) | Err(Fail::Py("OSError")) => Ok(()),
        other => other.map(|_| ()),
    }
}

pub fn run_job(conn: &Connection, src: &mut dyn BankSource, tax: &Tax) -> R<Value> {
    in_tx(conn, || verified_pass(conn, src, tax, None, true))
}
