mod folder;
pub(crate) mod rx;

use super::{Body, R, api, crash, int_field, now, rb, s200, str_field};
use crate::hub::Hub;
use crate::permission::{Access, FeedbackOperation, FeedbackTarget, Operation};
use indexmap::IndexMap;
use money_core::Cents;
use rebuild::py::{arr, head};
use rusqlite::{Connection, OptionalExtension, params, params_from_iter};
use serde_json::{Map, Value, json};
use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap, HashSet};
use views::db::{rows, sql_value};
use views::py::{Get, fstr, truthy};
use views::tax::{OUTFLOW_ROLES, Taxonomy};
use views::{Fail, View};

pub(super) type Key = (String, Value);
type Apply = Box<dyn FnOnce(&mut Hub) -> R<Vec<Key>>>;

const FOLDER_KEYS: [&str; 6] = ["kind", "mode", "name", "ref", "slug", "slugs"];
const BASE_KEYS: [&str; 13] = [
    "reviewed",
    "tags",
    "target",
    "id",
    "action",
    "scope",
    "category",
    "parts",
    "check_key",
    "bill_id",
    "note",
    "pattern",
    "field",
];

const SNAP_KEYS: [(&str, &str); 15] = [
    ("rules", "id"),
    ("merchants", "merchant_key"),
    ("txn_overrides", "transaction_id"),
    ("txn_splits", "transaction_id"),
    ("recurring_marks", "series_key"),
    ("bills", "id"),
    ("check_marks", "key"),
    ("item_rules", "id"),
    ("receipt_items", "receipt_id"),
    ("receipts", "id"),
    ("receipt_links", "receipt_id"),
    ("receipt_aliases", "receipt_id"),
    ("settings", "key"),
    ("folders", "id"),
    ("folder_members", "folder_id"),
];

fn snap_col(table: &str) -> Option<&'static str> {
    SNAP_KEYS.iter().find(|(t, _)| *t == table).map(|(_, c)| *c)
}

fn fb_actions(target: &str) -> Option<&'static [&'static str]> {
    Some(match target {
        "txn" => &[
            "confirm", "category", "transfer", "ignore", "refund", "split", "unsplit", "note", "tags", "reviewed",
        ],
        "rule" => &["create"],
        "merchant" => &["confirm", "category", "transfer", "ignore"],
        "series" => &["bill", "not_bill", "subscription", "cancelled", "keep"],
        "bill" => &["card", "elsewhere", "remove"],
        "item" => &["category"],
        "receipt" => &["link", "keep_mine", "none", "unlink", "keep_photo"],
        "statement" => &["map", "not_tracked", "new"],
        "folder" => &folder::ACTIONS,
        _ => return None,
    })
}

fn operation(target: &str, action: &str) -> Option<FeedbackOperation> {
    let target_kind = match target {
        "txn" => FeedbackTarget::Transaction,
        "rule" => FeedbackTarget::Rule,
        "merchant" => FeedbackTarget::Merchant,
        "series" => FeedbackTarget::Series,
        "bill" => FeedbackTarget::Bill,
        "item" => FeedbackTarget::Item,
        "receipt" => FeedbackTarget::Receipt,
        "statement" => FeedbackTarget::Statement,
        "folder" => FeedbackTarget::Folder,
        _ => return None,
    };
    let action = fb_actions(target)?.iter().copied().find(|known| *known == action)?;
    Some(FeedbackOperation { target: target_kind, action })
}

fn key(table: &str, k: impl Into<Value>) -> Key {
    (table.to_string(), k.into())
}

fn obj<const N: usize>(pairs: [(&str, Value); N]) -> Body {
    pairs.into_iter().map(|(k, v)| (k.to_string(), v)).collect()
}

fn overflow(_: money_core::CentsOverflow) -> Fail {
    Fail::Crash("OverflowError")
}

fn str_of(v: &Value) -> Cow<'_, str> {
    match v {
        Value::String(s) => Cow::Borrowed(s),
        other => Cow::Owned(fstr(other)),
    }
}

fn bank_id(t: &Value) -> Cow<'_, str> {
    str_of(views::py::or(t.at("split_of"), t.at("transaction_id")))
}

fn digits_int(s: &str) -> Option<i128> {
    if s.is_empty() || !s.chars().all(|c| views::unicode::digit(c).is_some()) {
        return None;
    }
    super::py_int(s)
}

fn bind_id(n: i128) -> R<i64> {
    i64::try_from(n).map_err(|_| Fail::Crash("OverflowError"))
}

fn upsert_mark(conn: &Connection, k: &str, action: Option<&str>) -> R<()> {
    conn.execute(
        "INSERT INTO check_marks(key, action, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET action=excluded.action, updated_at=excluded.updated_at",
        params![k, action, now()],
    )?;
    Ok(())
}

fn checks(hub: &mut Hub) -> R<Value> {
    super::view_json(hub, "/api/checks", &[])
}

fn open_items(hub: &mut Hub) -> R<IndexMap<String, Value>> {
    let items = match checks(hub)? {
        Value::Object(mut c) => c.shift_remove("items"),
        _ => None,
    };
    let Some(Value::Array(items)) = items else {
        return Ok(IndexMap::new());
    };
    Ok(items.into_iter().map(|i| (fstr(i.at("key")), i)).collect())
}

pub(super) fn snap(conn: &Connection, keys: &[Key]) -> R<Vec<Value>> {
    let mut out = Vec::with_capacity(keys.len());
    for (table, k) in keys {
        let Some(col) = snap_col(table) else {
            return crash("KeyError");
        };
        let got = rows(
            conn,
            &format!("SELECT * FROM {table} WHERE {col}=? ORDER BY rowid"),
            [sql_value(k)],
        )?;
        out.push(json!({"table": table, "key": k, "rows": got}));
    }
    Ok(out)
}

fn keys_of(entries: &[Value]) -> Vec<Key> {
    entries
        .iter()
        .map(|e| (fstr(e.at("table")), e.at("key").clone()))
        .collect()
}

fn restore(conn: &Connection, entries: &[Value]) -> R<()> {
    let mut seen = HashSet::new();
    let mut first = Vec::new();
    for e in entries {
        let (Some(t), Some(k)) = (e.get("table"), e.get("key")) else {
            return crash("KeyError");
        };
        if seen.insert((fstr(t), fstr(k))) {
            first.push(e);
        }
    }
    for e in &first {
        let table = fstr(&e["table"]);
        let Some(col) = snap_col(&table) else {
            return crash("KeyError");
        };
        conn.execute(
            &format!("DELETE FROM {table} WHERE {col}=?"),
            [sql_value(&e["key"])],
        )?;
    }
    for e in &first {
        let table = fstr(&e["table"]);
        let Some(list) = e.get("rows") else {
            return crash("KeyError");
        };
        for row in arr(list) {
            let Some(row) = row.as_object() else {
                return crash("TypeError");
            };
            let cols: Vec<&str> = row.keys().map(String::as_str).collect();
            let sql = format!(
                "INSERT INTO {table}({}) VALUES({})",
                cols.join(", "),
                vec!["?"; cols.len()].join(", ")
            );
            conn.execute(&sql, params_from_iter(row.values().map(sql_value)))?;
        }
        if table == "bills" && arr(list).is_empty() && let Some(id) = e["key"].as_i64() {
            super::bills::forget_bill(conn, id)?;
        }
    }
    Ok(())
}

fn in_tx<T>(hub: &mut Hub, f: impl FnOnce(&mut Hub) -> R<T>) -> R<T> {
    let res = if hub.hub.is_autocommit() {
        hub.hub.execute_batch("BEGIN IMMEDIATE")?;
        after_begin(hub, f)
    } else {
        f(hub)
    };
    if res.is_err() {
        hub.bump();
    }
    res
}

fn insert_feedback(
    hub: &Hub,
    access: &Access,
    row: (
        &str,
        &str,
        &str,
        &str,
        Body,
        Option<&str>,
        Vec<Value>,
        i64,
        i64,
        &str,
    ),
) -> R<i64> {
    let (stamp, target, target_id, action, payload, check_key, entries, n, cents, summary) = row;
    let conn = &hub.hub;
    conn.execute(
        "INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) \
         VALUES(?,?,?,?,?,?,?,?,?,?)",
        params![
            stamp,
            target,
            target_id,
            action,
            views::json::dumps_spaced(&Value::Object(payload)),
            check_key,
            views::json::dumps_spaced(&Value::Object(obj([("entries", Value::Array(entries))]))),
            n,
            cents,
            summary
        ],
    )?;
    let id = conn.last_insert_rowid();
    attribute(conn, id, access)?;
    Ok(id)
}


pub(super) fn attribute(conn: &Connection, id: i64, access: &Access) -> R<()> {
    conn.execute("UPDATE feedback SET actor_id=?,household_id=?,authority=? WHERE id=?",
        params![access.actor.actor_id,access.actor.household_id,access.authority(),id])?;
    Ok(())
}


pub(super) struct Impact {
    transactions: i64,
    cents: i64,
    months: Vec<String>,
    safe_delta: Option<i64>,
    spend_delta: i64,
}

impl Impact {
    fn obj(&self) -> Map<String, Value> {
        obj([
            ("transactions", json!(self.transactions)),
            ("cents", json!(self.cents)),
            ("months", json!(self.months)),
            ("safe_delta_cents", json!(self.safe_delta)),
            ("spend_delta_cents", json!(self.spend_delta)),
        ])
    }
}

type Sig<'d> = HashMap<Cow<'d, str>, Vec<(&'d Value, &'d Value, bool)>>;

fn txn_sig(d: &View) -> Sig<'_> {
    let mut out: Sig = HashMap::new();
    for t in arr(d.d.at("txns")) {
        out.entry(bank_id(t)).or_default().push((
            t.at("category"),
            t.at("amount_cents"),
            t.is("confirmed"),
        ));
    }
    out
}

fn series_sig(d: &View) -> HashMap<Cow<'_, str>, (&Value, &Value, &Value)> {
    arr(d.d.at("recurring"))
        .iter()
        .map(|r| {
            (
                str_of(r.at("series_key")),
                (r.at("kind"), r.at("status"), r.at("counted")),
            )
        })
        .collect()
}

fn spend_all(d: &View) -> R<Cents> {
    let mut total = Cents::ZERO;
    if let Some(bm) = d.d.at("ts").at("by_month").as_object() {
        for m in bm.values() {
            for (n, v) in m.as_object().into_iter().flatten() {
                if d.tax.depth(n) == 0 && OUTFLOW_ROLES.contains(&d.tax.role(n)) {
                    total = total
                        .checked_add(Cents(views::py::int(v)))
                        .map_err(overflow)?;
                }
            }
        }
    }
    Ok(total)
}

fn safe(d: &View) -> Option<i64> {
    let safe = d.d.at("safe");
    if safe.at("complete") == &json!(true) { safe.at("safe_cents").as_i64() } else { None }
}

fn safe_delta(d0: &View, d1: &View) -> Option<i64> {
    Some(safe(d1)? - safe(d0)?)
}

pub(super) fn impact(d0: &View, d1: &View, series_key: Option<&str>) -> R<Impact> {
    let (s0, s1) = (txn_sig(d0), txn_sig(d1));
    let mut changed: HashSet<Cow<str>> = s0
        .keys()
        .chain(s1.keys())
        .filter(|k| s0.get(*k) != s1.get(*k))
        .cloned()
        .collect();
    let (r0, r1) = (series_sig(d0), series_sig(d1));
    let mut moved: HashSet<Cow<str>> = r0
        .keys()
        .chain(r1.keys())
        .filter(|k| r0.get(*k) != r1.get(*k))
        .cloned()
        .collect();
    if let Some(sk) = series_key.filter(|s| !s.is_empty()) {
        moved.insert(Cow::Borrowed(sk));
    }
    let mut dates: HashMap<Cow<str>, Cow<str>> = HashMap::new();
    for t in arr(d1.d.at("txns")) {
        let k = bank_id(t);
        dates.insert(k.clone(), str_of(t.at("date")));
        if !moved.is_empty()
            && moved.contains(
                format!(
                    "{}|{}",
                    str_of(t.at("merchant_key")),
                    if t.i("amount_cents") > 0 { "in" } else { "out" }
                )
                .as_str(),
            )
        {
            changed.insert(k);
        }
    }
    let amounts = d1.d.at("bank_amounts");
    let mut cents = Cents::ZERO;
    for k in &changed {
        let a = Cents(amounts.get(&**k).map_or(0, views::py::int))
            .checked_abs()
            .map_err(overflow)?;
        cents = cents.checked_add(a).map_err(overflow)?;
    }
    let months: BTreeSet<String> = changed
        .iter()
        .filter_map(|k| dates.get(k))
        .map(|d| head(d, 7).to_string())
        .collect();
    Ok(Impact {
        transactions: changed.len() as i64,
        cents: cents.0,
        months: months.into_iter().collect(),
        safe_delta: safe_delta(d0, d1),
        spend_delta: spend_all(d1)?
            .checked_sub(spend_all(d0)?)
            .map_err(overflow)?
            .0,
    })
}

fn plural(n: i64) -> &'static str {
    if n != 1 { "s" } else { "" }
}

fn summary(
    target: &str,
    action: &str,
    scope: &str,
    imp: &Impact,
    cat_label: Option<&str>,
    n_parts: usize,
) -> String {
    let n = imp.transactions;
    let charges = format!(
        "{n} past charge{} ({})",
        plural(n),
        views::engine::fmt(imp.cents)
    );
    let label = cat_label.filter(|l| !l.is_empty());
    let mut text = if action == "split" {
        format!("Split into {n_parts} parts")
    } else if action == "unsplit" {
        "Back to one charge".into()
    } else if target == "series" {
        match action {
            "bill" => "Tracked as a bill on your list",
            "not_bill" => "Stops counting it in bills and safe to spend",
            "cancelled" => "Marked cancelled; stops counting it in bills and safe to spend",
            "subscription" => "Counted as a subscription",
            _ => "Kept; it stays in bills",
        }
        .into()
    } else if target == "bill" {
        match action {
            "card" => "Marked paid from a card",
            "elsewhere" => "Marked paid elsewhere",
            _ => "Removed from your list",
        }
        .into()
    } else if target == "statement" {
        match action {
            "map" => format!("Its statements now show on {}", cat_label.unwrap_or("None")),
            "not_tracked" => "Won't ask about it again".into(),
            _ => "Added to your list; its statements show there".into(),
        }
    } else if target == "txn" && scope == "this" {
        "Applied to this charge only".into()
    } else if n == 0 {
        "Saved for future charges; no past charges changed".into()
    } else if action == "confirm" {
        format!("Confirmed {charges}") + &label.map(|l| format!(" as {l}")).unwrap_or_default()
    } else {
        format!("Applied to {charges}")
    };
    if matches!(target, "txn" | "merchant") {
        match action {
            "ignore" => text += "; not counted as spending",
            "transfer" => text += "; counted as a transfer",
            "refund" => {
                text += &label
                    .map(|l| format!("; nets against {l}"))
                    .unwrap_or_default()
            }
            "category" => text += &label.map(|l| format!("; now {l}")).unwrap_or_default(),
            _ => {}
        }
    }
    let d = imp.safe_delta;
    if let Some(d) = d.filter(|d| *d != 0) {
        text += &format!(
            "; safe to spend {}{}",
            if d > 0 { "+" } else { "\u{2212}" },
            views::engine::fmt(d.abs())
        );
    }
    text
}


pub fn check_action(hub: &mut Hub, key: &str, body: &Body, access: &Access) -> R<Value> {
    let action = s200(body, "action")?;
    let act = action.as_deref();
    let (kind, ident) = key.split_once(':').unwrap_or((key, ""));
    use crate::permission::CheckOperation;
    let operation = match (kind, act) {
        ("merchant", Some("confirm" | "refile" | "later")) => CheckOperation::Merchant,
        ("series", Some("bill" | "keep" | "dismiss" | "later")) => CheckOperation::Series,
        ("bill", Some("card" | "elsewhere" | "match" | "remove" | "later")) => CheckOperation::Bill,
        ("receipt" | "match", Some("later")) if hub.vcfg.receipts => CheckOperation::Receipt,
        ("merchant" | "series" | "bill", _) => return api(400, "bad action"),
        ("receipt" | "match", _) if hub.vcfg.receipts => return api(400, "bad action"),
        _ => return api(404, "no such check"),
    };
    access.require(hub, Operation::Check(operation))?;
    let tax = super::taxonomy(hub)?;
    match kind {
        "merchant" => match act {
            Some("confirm") => {
                super::txn::patch_merchant(hub, ident, &obj([("confirm", json!(true))]))?;
            }
            Some("refile") => {
                let cat = s200(body, "category")?;
                if !cat.as_deref().is_some_and(|c| tax.has(c)) {
                    return api(400, "unknown category");
                }
                super::txn::patch_merchant(hub, ident, &obj([("category", json!(cat))]))?;
            }
            Some("later") => {}
            _ => return api(400, "bad action"),
        },
        "series" => {
            let d = hub.data()?;
            let Some(s) = arr(d.d.at("recurring"))
                .iter()
                .find(|r| r.at("series_key").as_str() == Some(ident))
            else {
                return api(404, "no such series");
            };
            match act {
                Some("bill") => {
                    let b = obj([
                        ("label", s.at("merchant").clone()),
                        ("due_day", s.at("due_day").clone()),
                        ("amount_cents", s.at("typical_cents").clone()),
                        ("variable", s.at("variable").clone()),
                        ("series_key", json!(ident)),
                        ("category", s.at("category").clone()),
                        ("paid_from", json!("checking")),
                        ("source", json!("detected")),
                    ]);
                    super::bills::add_bill(hub, &b)?;
                }
                Some(st @ ("keep" | "dismiss")) => {
                    super::plan::mark_recurring(hub, ident, &obj([("status", json!(st))]))?;
                }
                Some("later") => {}
                _ => return api(400, "bad action"),
            }
        }
        "bill" => {
            let bid = digits_int(ident).unwrap_or(-1);
            match act {
                Some(a @ ("card" | "elsewhere")) => {
                    super::bills::patch_bill(hub, bind_id(bid)?, &obj([("paid_from", json!(a))]))?;
                }
                Some("match") => {
                    let b = obj([("series_key", json!(s200(body, "series_key")?))]);
                    super::bills::patch_bill(hub, bind_id(bid)?, &b)?;
                }
                Some("remove") => {
                    super::bills::patch_bill(hub, bind_id(bid)?, &obj([("active", json!(false))]))?;
                }
                Some("later") => {}
                _ => return api(400, "bad action"),
            }
        }
        "receipt" | "match" if hub.vcfg.receipts => {
            if act != Some("later") {
                return api(400, "bad action");
            }
        }
        _ => return api(404, "no such check"),
    }
    upsert_mark(&hub.hub, key, act)?;
    hub.bump();
    let c = checks(hub)?;
    Ok(json!({"key": key, "action": action, "remaining": c.at("count")}))
}


struct Prep {
    touch: Vec<Key>,
    candidate: Option<String>,
    cat_label: Option<String>,
    apply: Apply,
}

fn noop() -> Apply {
    Box::new(|_| Ok(vec![]))
}

fn fb_category(tax: &Taxonomy, body: &Body) -> R<String> {
    let Some(cat) = s200(body, "category")? else {
        return api(400, "category required");
    };
    if !tax.has(&cat) || !tax.active(&cat) {
        return api(400, "unknown category");
    }
    Ok(cat)
}

fn fb_parts(tax: &Taxonomy, body: &Body, total: i64) -> R<Vec<(String, i64)>> {
    let parts = match body.get("parts") {
        Some(Value::Array(p)) if (2..=12).contains(&p.len()) => p,
        _ => return api(400, "parts must be a list of 2 to 12"),
    };
    let mut out = Vec::new();
    let mut sum = Cents::ZERO;
    for p in parts {
        let Some(p) = p
            .as_object()
            .filter(|p| p.keys().all(|k| k == "category" || k == "amount_cents"))
        else {
            return api(400, "each part is {category, amount_cents}");
        };
        let cat = fb_category(tax, p)?;
        let amt = int_field(p, "amount_cents", true)?.unwrap_or(0);
        if amt == 0 {
            return api(400, "a part can't be zero");
        }
        sum = sum.checked_add(Cents(amt)).map_err(overflow)?;
        out.push((cat, amt));
    }
    if Cents(total).checked_abs().map_err(overflow)? != sum {
        return api(400, "the parts must add up to the charge");
    }
    Ok(out)
}

fn fb_txn<'d>(d: &'d View, ident: &str) -> R<(&'d Value, String)> {
    let txns = arr(d.d.at("txns"));
    if let Some(part) = txns
        .iter()
        .find(|x| x.at("split_of").as_str() == Some(ident))
    {
        return Ok((part, ident.to_string()));
    }
    let Some(t) = txns
        .iter()
        .find(|x| x.at("transaction_id").as_str() == Some(ident))
    else {
        return api(404, "no such transaction");
    };
    let orig = if t.is("split_of") {
        fstr(t.at("split_of"))
    } else {
        ident.to_string()
    };
    Ok((t, orig))
}

/// The hold a posted charge came from. Its split and folder places count for the charge, so a change clears both.
fn hold_of(d: &View, id: &str) -> Option<String> {
    let t = arr(d.d.at("txns")).iter().find(|t| bank_id(t) == id)?;
    t.at("pending_transaction_id").as_str().filter(|h| !h.is_empty()).map(str::to_owned)
}

fn shown(d: &View, mkey: &str, inflow: bool) -> Option<Value> {
    let mut best: Option<&Value> = None;
    for t in arr(d.d.at("txns")) {
        if t.at("merchant_key").as_str() != Some(mkey)
            || (t.i("amount_cents") > 0) != inflow
            || matches!(t.s("category_source"), "edit" | "split" | "receipt")
        {
            continue;
        }
        if best.is_none_or(|b| t.s("date") > b.s("date")) {
            best = Some(t);
        }
    }
    best.map(|b| b.at("category").clone())
}

fn or_value(a: Option<Value>, b: impl FnOnce() -> Value) -> Value {
    a.filter(truthy).unwrap_or_else(b)
}

struct Ask<'a> {
    d0: &'a View,
    body: &'a Body,
    ident: &'a str,
    action: &'a str,
    scope: &'a str,
}

fn prep_txn(q: &Ask, payload: &mut Body) -> R<(Prep, String)> {
    let (d0, tax, action) = (q.d0, &q.d0.tax, q.action);
    let (t, orig) = fb_txn(d0, q.ident)?;
    let amount =
        d0.d.at("bank_amounts")
            .get(orig.as_str())
            .map_or_else(|| t.i("amount_cents"), views::py::int);
    let inflow = amount > 0;
    let mkey = fstr(t.at("merchant_key"));
    payload.insert("label".into(), t.at("merchant").clone());
    if matches!(action, "split" | "unsplit") {
        let parts = if action == "split" {
            let parts = fb_parts(tax, q.body, amount)?;
            let list: Vec<Value> = parts
                .iter()
                .map(|(c, a)| json!({"category": c, "amount_cents": a}))
                .collect();
            payload.insert("parts".into(), Value::Array(list));
            Some(parts)
        } else if d0.d.at("splits").get(orig.as_str()).is_none() && !t.is("split_of") {
            return api(409, "not split");
        } else {
            None
        };
        let o = orig.clone();
        let ids: Vec<String> = std::iter::once(orig.clone()).chain(hold_of(d0, &orig)).collect();
        let touch = ids.iter().map(|id| key("txn_splits", id.as_str())).collect();
        let apply: Apply = Box::new(move |hub| {
            for id in &ids {
                hub.hub
                    .execute("DELETE FROM txn_splits WHERE transaction_id=?", [id])?;
            }
            if let Some(parts) = parts {
                let stamp = now();
                for (k, (cat, amt)) in parts.iter().enumerate() {
                    hub.hub.execute(
                        "INSERT INTO txn_splits(transaction_id, part, category, amount_cents, created_at) VALUES(?,?,?,?,?)",
                        params![o, k as i64 + 1, cat, amt, stamp],
                    )?;
                }
            }
            Ok(vec![])
        });
        let prep = Prep {
            touch,
            candidate: None,
            cat_label: None,
            apply,
        };
        return Ok((prep, orig));
    }
    if q.scope == "this" && t.is("split_of") {
        return api(400, "edit the split instead");
    }
    let cat: Value = match action {
        "confirm" if q.scope == "this" => t.at("category").clone(),
        "confirm" => or_value(shown(d0, &mkey, inflow), || t.at("category").clone()),
        "category" => json!(fb_category(tax, q.body)?),
        "transfer" => json!("transfer.own"),
        "ignore" => json!("transfer.ignored"),
        _ => {
            if !inflow {
                return api(400, "only money coming in can be a refund");
            }
            let cat = match q.body.get("category") {
                Some(v) if !v.is_null() => Some(json!(fb_category(tax, q.body)?)),
                _ => shown(d0, &mkey, false),
            };
            let Some(cat) = cat.filter(|c| !c.is_null()) else {
                return api(400, "pick the category this refunds");
            };
            if !OUTFLOW_ROLES.contains(&cat.as_str().map_or("unsorted", |c| tax.role(c))) {
                return api(400, "a refund nets against a spending category");
            }
            cat
        }
    };
    let Some(cat) = cat
        .as_str()
        .filter(|c| tax.has(c) && tax.active(c))
        .map(str::to_string)
    else {
        return api(400, "unknown category");
    };
    let cat_label = Some(tax.label(&cat).to_string());
    payload.insert("category".into(), json!(cat));
    let prep = if q.scope == "this" {
        let o = orig.clone();
        let apply: Apply = Box::new(move |hub| {
            super::txn::override_transaction(hub, &o, &obj([("category", json!(cat))]))?;
            Ok(vec![])
        });
        Prep {
            touch: vec![key("txn_overrides", orig.as_str())],
            candidate: None,
            cat_label,
            apply,
        }
    } else {
        let rk = if inflow {
            format!("{mkey}|in")
        } else {
            mkey.clone()
        };
        let r = rk.clone();
        let apply: Apply = Box::new(move |hub| {
            super::txn::patch_merchant(hub, &r, &obj([("category", json!(cat))]))?;
            Ok(vec![])
        });
        let candidate = (!inflow).then(|| format!("merchant:{mkey}"));
        Prep {
            touch: vec![key("merchants", rk)],
            candidate,
            cat_label,
            apply,
        }
    };
    Ok((prep, orig))
}

fn prep_merchant(q: &Ask, payload: &mut Body) -> R<Prep> {
    let (d0, tax, ident) = (q.d0, &q.d0.tax, q.ident);
    let txns = arr(d0.d.at("txns"));
    let Some(first) = txns
        .iter()
        .find(|x| x.at("merchant_key").as_str() == Some(ident))
    else {
        return api(404, "no such merchant");
    };
    payload.insert("label".into(), first.at("merchant").clone());
    let confirm = q.action == "confirm";
    let cat: Value = match q.action {
        "confirm" => or_value(shown(d0, ident, false), || {
            or_value(shown(d0, ident, true), || first.at("category").clone())
        }),
        "transfer" => json!("transfer.own"),
        "ignore" => json!("transfer.ignored"),
        _ => json!(fb_category(tax, q.body)?),
    };
    let cat_label = cat.as_str().map(|c| tax.label(c).to_string());
    payload.insert("category".into(), cat.clone());
    let id = ident.to_string();
    let apply: Apply = Box::new(move |hub| {
        let mut b = obj([("category", cat)]);
        if confirm {
            b.insert("confirm".into(), json!(true));
        }
        super::txn::patch_merchant(hub, &id, &b)?;
        Ok(vec![])
    });
    Ok(Prep {
        touch: vec![key("merchants", ident)],
        candidate: Some(format!("merchant:{ident}")),
        cat_label,
        apply,
    })
}

fn label_head(v: &Value, n: usize) -> R<Value> {
    match v {
        Value::String(s) => Ok(json!(head(s, n))),
        _ => crash("TypeError"),
    }
}

fn has_cancelled_on(conn: &Connection) -> R<bool> {
    let mut st = conn.prepare("PRAGMA table_info(recurring_marks)")?;
    let names: Vec<Value> = st
        .query_map([], |r| Ok(views::db::value(r.get_ref(1)?)))?
        .collect::<Result<_, _>>()?;
    Ok(names.iter().any(|n| n.as_str() == Some("cancelled_on")))
}

fn prep_series(hub: &Hub, q: &Ask, payload: &mut Body) -> R<Prep> {
    let ident = q.ident;
    let Some(s) = arr(q.d0.d.at("recurring"))
        .iter()
        .find(|r| r.at("series_key").as_str() == Some(ident))
    else {
        return api(404, "no such series");
    };
    payload.insert("label".into(), s.at("merchant").clone());
    let candidate = Some(format!("series:{ident}"));
    if q.action == "bill" {
        if hub
            .hub
            .query_row(
                "SELECT 1 FROM bills WHERE series_key=? AND active=1",
                [ident],
                |_| Ok(()),
            )
            .optional()?
            .is_some()
        {
            return api(409, "already on your list");
        }
        let (s, id) = (s.clone(), ident.to_string());
        let apply: Apply = Box::new(move |hub| {
            let b = obj([
                ("label", label_head(s.at("merchant"), 60)?),
                ("due_day", s.at("due_day").clone()),
                ("amount_cents", s.at("typical_cents").clone()),
                ("variable", s.at("variable").clone()),
                ("series_key", json!(id)),
                ("category", s.at("category").clone()),
                ("paid_from", json!("checking")),
                ("source", json!("detected")),
            ]);
            let b = super::bills::add_bill(hub, &b)?;
            Ok(vec![key("bills", b.at("id").clone())])
        });
        return Ok(Prep {
            touch: vec![],
            candidate,
            cat_label: None,
            apply,
        });
    }
    let cur = rows(
        &hub.hub,
        "SELECT * FROM recurring_marks WHERE series_key=?",
        [ident],
    )?
    .into_iter()
    .next();
    let mut row = cur.clone().unwrap_or_else(|| {
        obj([
            ("status", json!("")),
            ("note", Value::Null),
            ("kind", Value::Null),
        ])
    });
    if q.action == "subscription" {
        row.insert("kind".into(), json!("subscription"));
    } else {
        let st = match q.action {
            "not_bill" => "notbill",
            "cancelled" => "cancelled",
            _ => "keep",
        };
        row.insert("status".into(), json!(st));
    }
    let cancelled_on = if has_cancelled_on(&hub.hub)? {
        let was = cur.unwrap_or_default();
        let cancelled = row.at("status").as_str() == Some("cancelled");
        let today = || -> R<Value> { Ok(json!(super::today()?.to_string())) };
        Some(
            if cancelled && was.at("status").as_str() == Some("cancelled") {
                if was.is("cancelled_on") {
                    was.at("cancelled_on").clone()
                } else {
                    today()?
                }
            } else if cancelled {
                today()?
            } else {
                Value::Null
            },
        )
    } else {
        None
    };
    let id = ident.to_string();
    let status = if row.is("status") {
        row.at("status").clone()
    } else {
        json!("")
    };
    let (note, kind) = (row.at("note").clone(), row.at("kind").clone());
    let apply: Apply = Box::new(move |hub| {
        hub.hub.execute(
            "INSERT INTO recurring_marks(series_key, status, note, updated_at, kind) VALUES(?,?,?,?,?) \
             ON CONFLICT(series_key) DO UPDATE SET status=excluded.status, note=excluded.note, updated_at=excluded.updated_at, kind=excluded.kind",
            params![id, sql_value(&status), sql_value(&note), now(), sql_value(&kind)],
        )?;
        if let Some(c) = cancelled_on {
            hub.hub.execute(
                "UPDATE recurring_marks SET cancelled_on=? WHERE series_key=?",
                params![sql_value(&c), id],
            )?;
        }
        Ok(vec![])
    });
    Ok(Prep {
        touch: vec![key("recurring_marks", ident)],
        candidate,
        cat_label: None,
        apply,
    })
}

fn prep_statement(
    hub: &Hub,
    q: &Ask,
    open: &IndexMap<String, Value>,
    payload: &mut Body,
) -> R<Prep> {
    let ident = q.ident;
    let st_rows: Vec<Value> = rebuild::statements::load(&hub.hub)
        .map_err(rb)?
        .into_iter()
        .filter(|s| s.at("biller_key").as_str() == Some(ident))
        .collect();
    if st_rows.is_empty() {
        return api(404, "no such biller");
    }
    let periods = rebuild::statements::periods(&st_rows);
    let Some(cur_p) = periods.get(ident).and_then(|p| p.last()).cloned() else {
        return crash("KeyError");
    };
    payload.insert("label".into(), cur_p.at("label").clone());
    let candidate = format!("{}{ident}", rebuild::statements::CHECK_PREFIX);
    let id = ident.to_string();
    match q.action {
        "map" => {
            let bid = int_field(q.body, "bill_id", true)?.unwrap_or(0);
            let Some(b) = rows(
                &hub.hub,
                "SELECT * FROM bills WHERE id=? AND active=1",
                [bid],
            )?
            .into_iter()
            .next() else {
                return api(404, "no such bill");
            };
            let mut touch = vec![key("bills", bid)];
            for r in rows(
                &hub.hub,
                "SELECT id FROM bills WHERE statement_key=? AND id!=?",
                params![ident, bid],
            )? {
                touch.push(key("bills", r.at("id").clone()));
            }
            let apply: Apply = Box::new(move |hub| {
                let stamp = now();
                hub.hub.execute("UPDATE bills SET statement_key=NULL, updated_at=? WHERE statement_key=? AND id!=?", params![stamp, id, bid])?;
                hub.hub.execute(
                    "UPDATE bills SET statement_key=?, updated_at=? WHERE id=?",
                    params![id, stamp, bid],
                )?;
                Ok(vec![])
            });
            Ok(Prep {
                touch,
                candidate: Some(candidate),
                cat_label: Some(fstr(b.at("label"))),
                apply,
            })
        }
        "new" => {
            let apply: Apply = Box::new(move |hub| {
                let due = cur_p.at("due_date");
                let due_day = if truthy(due) {
                    let s: String = fstr(due).chars().skip(8).take(2).collect();
                    match super::py_int(&s) {
                        Some(n) => json!(n as i64),
                        None => return crash("ValueError"),
                    }
                } else {
                    Value::Null
                };
                let b = obj([
                    ("label", label_head(cur_p.at("label"), 60)?),
                    ("due_day", due_day),
                    ("source", json!("statement")),
                ]);
                let nb = super::bills::add_bill(hub, &b)?;
                hub.hub.execute(
                    "UPDATE bills SET statement_key=? WHERE id=?",
                    params![id, sql_value(nb.at("id"))],
                )?;
                Ok(vec![key("bills", nb.at("id").clone())])
            });
            Ok(Prep {
                touch: vec![],
                candidate: Some(candidate),
                cat_label: None,
                apply,
            })
        }
        _ => {
            if !open.contains_key(&candidate) {
                return api(409, "that check is already answered");
            }
            Ok(Prep {
                touch: vec![],
                candidate: Some(candidate),
                cat_label: None,
                apply: noop(),
            })
        }
    }
}

fn prep_bill(hub: &Hub, q: &Ask, payload: &mut Body) -> R<Prep> {
    let bid = super::digits(q.ident, 11).transpose()?.unwrap_or(-1);
    let Some(b) = rows(&hub.hub, "SELECT * FROM bills WHERE id=?", [bid])?
        .into_iter()
        .next()
    else {
        return api(404, "no such bill");
    };
    payload.insert("label".into(), b.at("label").clone());
    let body = if q.action == "remove" {
        obj([("active", json!(false))])
    } else {
        obj([("paid_from", json!(q.action))])
    };
    let apply: Apply = Box::new(move |hub| {
        super::bills::patch_bill(hub, bid, &body)?;
        Ok(vec![])
    });
    Ok(Prep {
        touch: vec![key("bills", bid)],
        candidate: Some(format!("bill:{bid}")),
        cat_label: None,
        apply,
    })
}

pub fn feedback(hub: &mut Hub, body: &Body, access: &Access) -> R<Value> {
    let mut unknown: Vec<&String> = body
        .keys()
        .filter(|k| !BASE_KEYS.contains(&k.as_str()) && !FOLDER_KEYS.contains(&k.as_str()))
        .collect();
    unknown.sort();
    if let Some(k) = unknown.first() {
        return api(400, format!("unknown field {}", head(k, 40)));
    }
    let target = str_field(body, "target", 20)?;
    let ident = str_field(body, "id", 300)?;
    let action = str_field(body, "action", 20)?;
    let Some((target, acts)) = target.as_deref().and_then(|t| Some((t, fb_actions(t)?))) else {
        return api(400, "bad target");
    };
    if ident.as_deref().is_none_or(str::is_empty) && !matches!(target, "folder" | "rule") {
        return api(400, "id required");
    }
    let Some(action) = action.as_deref().filter(|a| acts.contains(a)) else {
        return api(400, "that action does not fit that target");
    };
    let Some(operation) = operation(target, action) else { return api(403, "operation is not permitted"); };
    access.require(hub, Operation::Feedback(operation))?;
    if target == "folder" {
        return folder::feedback_folder(hub, body, views::folders::VIEWER, access);
    }
    if target == "rule" {
        return feedback_rule(hub, body, access);
    }
    if target == "txn" && matches!(action, "note" | "tags" | "reviewed") {
        return feedback_note(hub, body, access);
    }
    let ident = ident.unwrap_or_default();
    if let Some(k) = FOLDER_KEYS.iter().find(|k| body.contains_key(**k)) {
        return api(400, format!("{k} is only for folders"));
    }
    if body.get("bill_id").is_some_and(|v| !v.is_null()) && (target, action) != ("statement", "map")
    {
        return api(400, "bill_id is only for mapping a statement");
    }
    if target == "item" {
        return rx::feedback_item(hub, body, access);
    }
    if target == "receipt" {
        return rx::feedback_receipt(hub, body, access);
    }
    let scope = str_field(body, "scope", 10)?;
    if target != "txn" && !matches!(scope.as_deref(), None | Some("merchant")) {
        return api(400, "scope is for transactions");
    }
    let scope = scope
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "merchant".into());
    if scope != "merchant" && scope != "this" {
        return api(400, "bad scope");
    }
    let mut check_key = str_field(body, "check_key", 400)?;
    let d0 = hub.data()?;
    let open = open_items(hub)?;
    if check_key.as_ref().is_some_and(|c| !open.contains_key(c)) {
        return api(409, "that check is already answered");
    }
    let mut payload = Body::new();
    let split = matches!(action, "split" | "unsplit");
    payload.insert(
        "scope".into(),
        if target == "txn" && !split {
            json!(scope)
        } else {
            Value::Null
        },
    );
    let q = Ask {
        d0: &d0,
        body,
        ident: &ident,
        action,
        scope: &scope,
    };
    let mut prep = match target {
        "txn" => {
            let (mut prep, orig) = prep_txn(&q, &mut payload)?;
            if split {
                let rl = rows(
                    &hub.hub,
                    "SELECT receipt_id FROM receipt_links WHERE transaction_id=? AND state='linked'",
                    [&orig],
                )?;
                if let Some(rl) = rl.into_iter().next() {
                    let rid = rl.at("receipt_id").clone();
                    prep.touch.push(key("receipt_links", rid.clone()));
                    prep.touch.push(key("receipts", rid.clone()));
                    let inner = prep.apply;
                    prep.apply = Box::new(move |hub| {
                        inner(hub)?;
                        receipts::feedback::keep_user(&hub.hub, views::py::int(&rid), &orig)
                            .map_err(rx::from_rx)?;
                        Ok(vec![])
                    });
                }
            }
            prep
        }
        "merchant" => prep_merchant(&q, &mut payload)?,
        "series" => prep_series(hub, &q, &mut payload)?,
        "statement" => prep_statement(hub, &q, &open, &mut payload)?,
        _ => prep_bill(hub, &q, &mut payload)?,
    };
    if check_key.is_none()
        && prep
            .candidate
            .as_ref()
            .is_some_and(|c| open.contains_key(c))
    {
        check_key = prep.candidate.clone();
    }
    let settles = check_key.as_ref().is_some_and(|c| !c.is_empty());
    if let Some(c) = check_key.as_ref().filter(|_| settles) {
        prep.touch.push(key("check_marks", c.as_str()));
        payload.insert(
            "check_impact_cents".into(),
            open.get(c)
                .map_or(Value::Null, |i| i.at("impact_cents").clone()),
        );
    }
    let series_key = (target == "series").then_some(ident.as_str());
    let Prep {
        touch,
        cat_label,
        apply,
        ..
    } = prep;
    let (fid, summary, imp) = in_tx(hub, |hub| {
        let mut entries = snap(&hub.hub, &touch)?;
        let inserted = apply(hub)?;
        entries.extend(
            inserted
                .into_iter()
                .map(|(t, k)| json!({"table": t, "key": k, "rows": []})),
        );
        if settles && let Some(c) = &check_key {
            upsert_mark(&hub.hub, c, Some(action))?;
        }
        hub.bump();
        let d1 = hub.data()?;
        let imp = impact(&d0, &d1, series_key)?;
        payload.insert("safe_delta_cents".into(), json!(imp.safe_delta));
        payload.insert("spend_delta_cents".into(), json!(imp.spend_delta));
        payload.insert("months".into(), json!(imp.months));
        payload.insert(
            "after".into(),
            Value::Array(snap(&hub.hub, &keys_of(&entries))?),
        );
        let n_parts = payload.get("parts").map_or(0, |p| arr(p).len());
        let summary = summary(target, action, &scope, &imp, cat_label.as_deref(), n_parts);
        let fid = insert_feedback(
            hub, access,
            (
                &now(),
                target,
                &ident,
                action,
                payload,
                check_key.as_deref(),
                entries,
                imp.transactions,
                imp.cents,
                &summary,
            ),
        )?;
        hub.record_agent_audit(imp.transactions, &fid.to_string())?;
        Ok((fid, summary, imp))
    })?;
    let c = checks(hub)?;
    Ok(
        json!({"id": fid, "target": target, "action": action, "summary": summary, "check_key": check_key,
        "applied": {"transactions": imp.transactions, "cents": imp.cents, "months": imp.months},
        "safe_delta_cents": imp.safe_delta, "spend_delta_cents": imp.spend_delta, "undo": true,
        "remaining_checks": c.at("count"), "progress": c.at("progress")}),
    )
}

fn feedback_note(hub: &mut Hub, body: &Body, access: &Access) -> R<Value> {
    let action = body.get("action").and_then(Value::as_str).unwrap_or("note");
    let ident = str_field(body, "id", 300)?.unwrap_or_default();
    let note = str_field(body, "note", 500)?.unwrap_or_default();
    let value = if action != "note" { body.get(action).cloned().ok_or_else(|| views::err(400, "value required"))? } else { json!(note) };
    let d = hub.data()?;
    let (t, orig) = fb_txn(&d, &ident)?;
    let summary = format!("{} saved on {}", match action { "tags" => "Tags", "reviewed" => "Review", _ => "Note" }, t.s("merchant"));
    let fid = in_tx(hub, |hub| {
        let touch = [key("txn_overrides", orig.as_str())];
        let entries = snap(&hub.hub, &touch)?;
        super::txn::override_transaction(hub, &orig, &obj([(action, value.clone())]))?;
        let payload = obj([
            (action, value),
            ("label", t.at("merchant").clone()),
            ("after", json!(snap(&hub.hub, &touch)?)),
        ]);
        let fid = insert_feedback(
            hub, access,
            (
                &now(),
                "txn",
                &ident,
                action,
                payload,
                None,
                entries,
                0,
                0,
                &summary,
            ),
        )?;
        hub.record_agent_audit(1, &fid.to_string())?;
        Ok(fid)
    })?;
    let c = checks(hub)?;
    Ok(
        json!({"id":fid,"target":"txn","action":action,"summary":summary,"check_key":null,"applied":{"transactions":0,"cents":0,"months":[]},"safe_delta_cents":0,"spend_delta_cents":0,"undo":true,"remaining_checks":c.at("count"),"progress":c.at("progress")}),
    )
}
fn feedback_rule(hub: &mut Hub, body: &Body, access: &Access) -> R<Value> {
    let pattern = str_field(body, "pattern", 200)?
        .unwrap_or_default()
        .trim()
        .to_string();
    if pattern.chars().count() < 2 {
        return api(400, "pattern too short");
    }
    let category = s200(body, "category")?.filter(|s| !s.is_empty());
    let tax = super::taxonomy(hub)?;
    if category
        .as_ref()
        .is_some_and(|c| !tax.has(c) || !tax.active(c))
    {
        return api(400, "unknown category");
    }
    let field = s200(body, "field")?
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "any".into());
    if !["any", "name", "merchant"].contains(&field.as_str()) {
        return api(400, "bad field");
    }
    let label = category
        .as_deref()
        .map_or_else(|| "no category".into(), |c| tax.label(c));
    let summary = format!("Rule added: {pattern} -> {label}");
    let (fid, rid) = in_tx(hub, |hub| {
        let rule = super::txn::add_rule(
            hub,
            &obj([
                ("pattern", json!(pattern)),
                ("category", json!(category)),
                ("field", json!(field)),
            ]),
        )?;
        let rid = rule.i("id");
        let entries = vec![json!({"table":"rules","key":rid,"rows":[]})];
        let payload = obj([
            ("pattern", json!(pattern)),
            ("category", json!(category)),
            ("field", json!(field)),
            ("rule_id", json!(rid)),
            ("after", json!(snap(&hub.hub, &[key("rules", rid)])?)),
        ]);
        let fid = insert_feedback(
            hub, access,
            (
                &now(),
                "rule",
                &rid.to_string(),
                "create",
                payload,
                None,
                entries,
                0,
                0,
                &summary,
            ),
        )?;
        hub.record_agent_audit(1, &fid.to_string())?;
        Ok((fid, rid))
    })?;
    let c = checks(hub)?;
    Ok(
        json!({"id":fid,"target":"rule","action":"create","summary":summary,"rule_id":rid,"check_key":null,"applied":{"transactions":0,"cents":0,"months":[]},"safe_delta_cents":0,"spend_delta_cents":0,"undo":true,"remaining_checks":c.at("count"),"progress":c.at("progress")}),
    )
}


fn entries_of(raw: &Value) -> R<Vec<Value>> {
    let Some(s) = raw.as_str() else {
        return crash("TypeError");
    };
    let v: Value = serde_json::from_str(s).map_err(|_| Fail::Crash("JSONDecodeError"))?;
    match v.get("entries") {
        Some(Value::Array(a)) => Ok(a.clone()),
        Some(_) => crash("TypeError"),
        None => crash("KeyError"),
    }
}

fn rule_hits(conn: &Connection, ents: &[Value], rules: &[Map<String, Value>]) -> R<Vec<String>> {
    let mut out = Vec::new();
    for e in ents {
        if e.at("table").as_str() != Some("receipt_items") || !e.is("rows") {
            continue;
        }
        let store = rows(
            conn,
            "SELECT store FROM receipts WHERE id=?",
            [sql_value(e.at("key"))],
        )?
        .into_iter()
        .next();
        let store = store.as_ref().and_then(|r| r.at("store").as_str());
        let hit = arr(e.at("rows"))
            .iter()
            .filter_map(Value::as_object)
            .any(|it| {
                rules.iter().any(|r| {
                    it.at("cat_source") == r.at("scope")
                        && receipts::categorize::rule_matches(r, it, store, false)
                })
            });
        if hit {
            out.push(fstr(e.at("key")));
        }
    }
    Ok(out)
}

pub fn undo_feedback(hub: &mut Hub, fid: i64, access: &Access) -> R<Value> {
    let Some(row) = rows(&hub.hub, "SELECT * FROM feedback WHERE id=?", [fid])?
        .into_iter()
        .next()
    else {
        return api(404, "no such change");
    };
    let Some(operation) = operation(row.s("target"), row.s("action")) else { return api(403, "operation is not permitted"); };
    access.require(hub, Operation::Undo(operation))?;
    if row.at("household_id").as_str().is_some_and(|id| id != access.actor.household_id) {
        return api(403, "operation is not permitted");
    }
    if row.is("undone_at") {
        return api(409, "already undone");
    }
    let entries = entries_of(row.at("before"))?;
    for e in &entries {
        let Some(t) = e.get("table") else {
            return crash("KeyError");
        };
        if t.as_str().and_then(snap_col).is_none() {
            return api(
                409,
                "this change was made by a newer version of the app and can't be undone by this one",
            );
        }
    }
    let keys: HashSet<(String, String)> = entries
        .iter()
        .map(|e| (fstr(e.at("table")), fstr(e.at("key"))))
        .collect();
    let mut rules: Vec<Map<String, Value>> = Vec::new();
    for e in entries
        .iter()
        .filter(|e| e.at("table").as_str() == Some("item_rules"))
    {
        if let Some(r) = rows(
            &hub.hub,
            "SELECT * FROM item_rules WHERE id=?",
            [sql_value(e.at("key"))],
        )?
        .into_iter()
        .next()
        {
            rules.push(r);
        }
    }
    let mut later_receipts: HashSet<String> = HashSet::new();
    let mut snap_filed: BTreeSet<String> = BTreeSet::new();
    for later in rows(
        &hub.hub,
        "SELECT before FROM feedback WHERE id>? AND undone_at IS NULL",
        [fid],
    )? {
        let ents = entries_of(later.at("before"))?;
        if ents
            .iter()
            .any(|e| keys.contains(&(fstr(e.at("table")), fstr(e.at("key")))))
        {
            return api(409, "undo the later change first");
        }
        later_receipts.extend(
            ents.iter()
                .filter(|e| e.at("table").as_str() == Some("receipt_items"))
                .map(|e| fstr(e.at("key"))),
        );
        if !rules.is_empty() {
            snap_filed.extend(rule_hits(&hub.hub, &ents, &rules)?);
        }
    }
    let payload = views::db::loads(row.at("payload").as_str());
    let after = payload
        .as_ref()
        .filter(|p| truthy(p))
        .map_or(&Value::Null, |p| p.at("after"));
    if !after.is_null() {
        let Some(list) = after.as_array() else {
            return crash("TypeError");
        };
        if !receipts::routes::same_rows(list, &snap(&hub.hub, &keys_of(list))?) {
            return api(
                409,
                "it was changed again since; undo the later change first",
            );
        }
    }
    let d0 = hub.data()?;
    let res = in_tx(hub, |hub| {
        restore(&hub.hub, &entries)?;
        if !rules.is_empty() {
            let conn = &hub.hub;
            let tax = rx::tax(conn)?;
            let txns = arr(d0.d.at("txns"));
            let exclude: Vec<i64> = entries
                .iter()
                .filter(|e| e.at("table").as_str() == Some("receipt_items"))
                .map(|e| views::py::int(e.at("key")))
                .collect();
            let defaults = receipts::categorize::defaults_from_txns(txns);
            let plan = receipts::categorize::plan(conn, &tax, &defaults, None, &exclude)
                .map_err(rx::from_rx)?;
            let refile =
                receipts::categorize::filed_by(conn, &plan, &rules).map_err(rx::from_rx)?;
            let mut held: BTreeSet<String> = refile
                .keys()
                .map(|k| k.to_string())
                .filter(|k| later_receipts.contains(k))
                .collect();
            held.extend(snap_filed.iter().cloned());
            if !held.is_empty() {
                let n = held.len() as i64;
                return api(
                    409,
                    format!(
                        "a later change on {n} receipt{} this rule filed is still in place; undo that change first",
                        plural(n)
                    ),
                );
            }
            receipts::categorize::write(conn, &refile).map_err(rx::from_rx)?;
        }
        hub.hub.execute(
            "UPDATE feedback SET undone_at=?,undone_by=? WHERE id=?",
            params![now(), access.actor.actor_id, fid],
        )?;
        Ok(())
    });
    hub.bump();
    res?;
    let d1 = hub.data()?;
    let c = checks(hub)?;
    Ok(
        json!({"id": fid, "undone": true, "summary": format!("Undone: {}", fstr(row.at("summary"))),
        "safe_delta_cents": safe_delta(&d0, &d1), "remaining_checks": c.at("count"), "progress": c.at("progress")}),
    )
}

fn after_begin<T>(hub: &mut Hub, f: impl FnOnce(&mut Hub) -> R<T>) -> R<T> {
    let res = f(hub).and_then(|v| {
        hub.hub.execute_batch("COMMIT")?;
        Ok(v)
    });
    if res.is_err() && !hub.hub.is_autocommit() {
        hub.hub.execute_batch("ROLLBACK")?;
    }
    res
}
