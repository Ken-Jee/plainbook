use std::collections::BTreeSet;

use indexmap::IndexMap;
use money_core::Cents;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

use crate::categorize::{self as rcat, Changes, in_tx};
use crate::matching::{self as rmatch, Bank, LIVE, Want};
use crate::py::{self, Rx};
use crate::pyv::{
    Fail, Obj, R, api, cents, dumps, dumps_obj, exists, head, i, loads, now, rows, s, sql_value,
    truthy,
};
use crate::routes::{ITEM_SCOPES, line_total, receipt_summary, store_label, str_field, upc_ok};
use crate::tax::Tax;

pub trait Host {
    fn snap(&mut self, conn: &Connection, keys: &[(String, Value)]) -> R<Vec<Value>>;
    fn impact(&mut self, conn: &Connection) -> R<Obj>;
    fn feedback_created(&mut self, _conn: &Connection, _id: i64) -> R<()> { Ok(()) }
}

pub struct Inputs<'a> {
    pub tax: &'a Tax,
    pub open: &'a IndexMap<String, Value>,
    pub txns: &'a [Value],
    pub bank: &'a Bank,
}

static ITEM_ID: std::sync::LazyLock<Rx> =
    std::sync::LazyLock::new(|| Rx::full(r"(\d{1,12}):(\d{1,5})"));
static RECEIPT_ID: std::sync::LazyLock<Rx> =
    std::sync::LazyLock::new(|| Rx::full(r"(\d{1,12})(?::([A-Za-z0-9_\-]{1,250}))?"));

fn int_of(d: &str) -> i64 {
    d.chars()
        .fold(0i64, |acc, c| acc * 10 + py::decimal(c).unwrap_or(0) as i64)
}

fn key(table: &str, k: impl Into<Value>) -> (String, Value) {
    (table.to_string(), k.into())
}

fn keys_of(entries: &[Value]) -> Vec<(String, Value)> {
    entries
        .iter()
        .map(|e| {
            (
                e["table"].as_str().unwrap_or("").to_string(),
                e["key"].clone(),
            )
        })
        .collect()
}

fn upsert_mark(conn: &Connection, k: &str, action: Option<&str>) -> R<()> {
    conn.execute(
        "INSERT INTO check_marks(key, action, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET action=excluded.action, updated_at=excluded.updated_at",
        params![k, action, now()],
    )?;
    Ok(())
}

fn fb_category(tax: &Tax, body: &Obj) -> R<String> {
    let Some(cat) = str_field(body, "category", 200)? else {
        return api(400, "category required");
    };
    if !tax.has(&cat) || !tax.active(&cat) {
        return api(400, "unknown category");
    }
    Ok(cat)
}

pub fn recut(
    conn: &Connection,
    host: &mut dyn Host,
    rids: &BTreeSet<i64>,
    tax: &Tax,
    bank: &Bank,
) -> R<Vec<Value>> {
    let mut entries = vec![];
    for &rid in rids {
        let r = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?.pop();
        let ln = rows(
            conn,
            "SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='linked'",
            [rid],
        )?
        .into_iter()
        .next();
        let (Some(r), Some(ln)) = (r, ln) else {
            continue;
        };
        let info = rmatch::match_info(&r);
        if !rmatch::receipt_counts(&r) || info.as_ref().is_some_and(|m| truthy(m.get("kept"))) {
            continue;
        }
        let tid = ln.get("transaction_id").cloned().unwrap_or(Value::Null);
        let t = tid
            .as_str()
            .and_then(|x| bank.get(x))
            .filter(|t| truthy(Some(t)));
        let Some(w) = (match t {
            Some(t) => rmatch::want_linked(conn, &r, t, tax, info.as_ref())?,
            None => None,
        }) else {
            continue;
        };
        let snap = host.snap(
            conn,
            &[
                key("txn_splits", tid),
                key("receipt_links", rid),
                key("receipts", rid),
            ],
        )?;
        if rmatch::settle(conn, rid, &w, None)? {
            entries.extend(snap);
        }
    }
    Ok(entries)
}

pub fn keep_user(conn: &Connection, rid: i64, tid: &str) -> R<()> {
    conn.execute(
        "DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt'",
        [rid],
    )?;
    conn.execute(
        "UPDATE receipt_links SET category=NULL, updated_at=? WHERE receipt_id=? AND transaction_id=?",
        params![now(), rid, tid],
    )?;
    let raw = rows(conn, "SELECT checks FROM receipts WHERE id=?", [rid])?
        .pop()
        .ok_or(Fail::Py("TypeError"))?;
    let mut chk = match loads(s(&raw, "checks")) {
        Some(Value::Object(o)) => o,
        Some(v) if truthy(Some(&v)) => return Err(Fail::Py("TypeError")),
        _ => Obj::new(),
    };
    let mut m = match chk.get("match") {
        Some(Value::Object(o)) => o.clone(),
        Some(v) if truthy(Some(v)) => return Err(Fail::Py("TypeError")),
        _ => Obj::new(),
    };
    m.insert("kept".into(), json!(true));
    chk.insert("match".into(), Value::Object(m));
    conn.execute(
        "UPDATE receipts SET checks=?, updated_at=? WHERE id=?",
        params![dumps_obj(&chk), now(), rid],
    )?;
    Ok(())
}

fn change_key(c: &rcat::Change) -> (Option<String>, Option<String>, String) {
    (c.category.clone(), c.source.clone(), c.confidence.clone())
}

pub fn feedback_item(conn: &Connection, host: &mut dyn Host, body: &Obj, inp: &Inputs) -> R<Value> {
    let tax = inp.tax;
    let id = str_field(body, "id", 40)?.unwrap_or_default();
    let Some(caps) = ITEM_ID.caps(&id) else {
        return api(404, "no such receipt line");
    };
    let (rid, line) = (int_of(py::group(&caps, 1)), int_of(py::group(&caps, 2)));
    let scope = str_field(body, "scope", 12)?;
    let Some(scope) = scope.filter(|x| ITEM_SCOPES.contains(&x.as_str())) else {
        return api(400, "scope must be this, store or everywhere");
    };
    let cat = fb_category(tax, body)?;
    let r = rows(
        conn,
        "SELECT id, store, status, checks FROM receipts WHERE id=?",
        [rid],
    )?
    .pop();
    let it = match &r {
        Some(_) => rows(
            conn,
            "SELECT * FROM receipt_items WHERE receipt_id=? AND line=?",
            params![rid, line],
        )?
        .pop(),
        None => None,
    };
    let (Some(r), Some(it)) = (r, it) else {
        return api(404, "no such receipt line");
    };
    if !rcat::STATUSES.contains(&s(&r, "status").unwrap_or("")) {
        return api(409, "this receipt's amounts are not proven yet");
    }
    let mut rule: Option<(String, String, String)> = None;
    if scope != "this" {
        let k = rcat::line_key(&it);
        let store = s(&r, "store")
            .filter(|x| !x.is_empty())
            .unwrap_or("generic")
            .to_string();
        let chk = crate::pyv::loads_obj(s(&r, "checks"));
        if scope == "store" && upc_ok(it.get("upc"))? && rcat::upc_confirmed(&chk, line) {
            rule = Some(("upc".into(), store, s(&it, "upc").unwrap_or("").to_string()));
        } else if k.is_empty() {
            return api(
                400,
                "this line has no name to learn from; teach this line only",
            );
        } else {
            rule = Some(if scope == "store" {
                ("store_name".into(), store, k)
            } else {
                ("name".into(), String::new(), k)
            });
        }
    }
    let mut check_key = str_field(body, "check_key", 400)?;
    let own = format!("receipt:{rid}");
    if check_key.as_ref().is_some_and(|c| *c != own) {
        return api(400, "that check is about something else");
    }
    if check_key
        .as_ref()
        .is_some_and(|c| !inp.open.contains_key(c))
    {
        return api(409, "that check is already answered");
    }
    if check_key.is_none() && inp.open.contains_key(&own) {
        check_key = Some(own);
    }
    let defaults = rcat::defaults_from_txns(inp.txns);
    let label = [it.get("description"), it.get("raw_text")]
        .into_iter()
        .flatten()
        .find(|v| truthy(Some(v)))
        .and_then(Value::as_str)
        .unwrap_or("this line")
        .to_string();
    let mut payload = Obj::new();
    payload.insert("scope".into(), json!(scope));
    payload.insert("category".into(), json!(cat));
    payload.insert("label".into(), json!(head(&label, 60)));
    payload.insert("receipt_id".into(), json!(rid));
    payload.insert("line".into(), json!(line));
    payload.insert(
        "rule".into(),
        rule.as_ref()
            .map_or(Value::Null, |r| json!({"scope": r.0, "store": r.1})),
    );
    let (fid, summary, n_lines, cents, receipts) = in_tx(conn, || {
        let mut want_keys = vec![key("receipt_items", rid)];
        if let Some(c) = &check_key {
            want_keys.push(key("check_marks", c.as_str()));
        }
        let mut entries = host.snap(conn, &want_keys)?;
        if check_key.is_some() {
            payload.insert("check_impact_cents".into(), json!(line_total(&it)));
        }
        let mut stale = std::collections::HashMap::new();
        for (k, cs) in rcat::plan(conn, tax, &defaults, None, &[])? {
            for c in cs {
                stale.insert((k, c.line), change_key(&c));
            }
        }
        if let Some((sc, st, ky)) = &rule {
            let old = rows(
                conn,
                "SELECT id FROM item_rules WHERE scope=? AND store=? AND key=?",
                params![sc, st, ky],
            )?
            .pop();
            if let Some(old) = old {
                let oid = i(&old, "id").unwrap_or(0);
                entries.extend(host.snap(conn, &[key("item_rules", oid)])?);
                conn.execute(
                    "UPDATE item_rules SET category=?, source='user' WHERE id=?",
                    params![cat, oid],
                )?;
            } else {
                conn.execute(
                    "INSERT INTO item_rules(scope, store, key, category, created_at, source) VALUES(?,?,?,?,?,?)",
                    params![sc, st, ky, cat, now(), "user"],
                )?;
                entries.push(
                    json!({"table": "item_rules", "key": conn.last_insert_rowid(), "rows": []}),
                );
            }
            if s(&it, "cat_source") == Some("line") {
                conn.execute(
                    "UPDATE receipt_items SET cat_source=NULL WHERE receipt_id=? AND line=?",
                    params![rid, line],
                )?;
            }
        } else {
            conn.execute(
                "UPDATE receipt_items SET category=?, cat_source='line', confidence='rule' WHERE receipt_id=? AND line=?",
                params![cat, rid, line],
            )?;
        }
        let mut changes = Changes::new();
        for (k, cs) in rcat::plan(conn, tax, &defaults, None, &[])? {
            let mine: Vec<_> = cs
                .into_iter()
                .filter(|c| stale.get(&(k, c.line)) != Some(&change_key(c)))
                .collect();
            if !mine.is_empty() {
                changes.insert(k, mine);
            }
        }
        let mut others: Vec<i64> = changes.keys().copied().filter(|k| *k != rid).collect();
        others.sort();
        let snap_keys: Vec<_> = others.iter().map(|k| key("receipt_items", *k)).collect();
        entries.extend(host.snap(conn, &snap_keys)?);
        rcat::write(conn, &changes)?;
        let mut rids: BTreeSet<i64> = changes.keys().copied().collect();
        rids.insert(rid);
        entries.extend(recut(conn, host, &rids, tax, inp.bank)?);
        if let Some(c) = &check_key {
            upsert_mark(conn, c, Some("category"))?;
        }
        let after = host.snap(conn, &keys_of(&entries))?;
        let (n_lines, cents, receipts) = crate::routes::item_changes(&entries, &after);
        payload.insert("lines".into(), json!(n_lines));
        payload.insert("receipts".into(), json!(receipts));
        payload.insert("after".into(), Value::Array(after));
        let where_ = match scope.as_str() {
            "this" => "this line only".to_string(),
            "store" => format!("at {}", store_label(s(&r, "store"))),
            _ => "everywhere".to_string(),
        };
        let lbl = tax.label(&cat);
        let summary = if n_lines != 0 {
            format!(
                "Filed as {lbl} ({where_}): applied to {n_lines} line{} on {receipts} receipt{}",
                if n_lines != 1 { "s" } else { "" },
                if receipts != 1 { "s" } else { "" }
            )
        } else if scope == "this" {
            format!("Already filed as {lbl}")
        } else {
            format!("Saved as {lbl} ({where_}) for future receipts; no lines changed")
        };
        conn.execute(
            "INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) \
             VALUES(?,?,?,?,?,?,?,?,?,?)",
            params![now(), "item", format!("{rid}:{line}"), "category", dumps_obj(&payload), check_key,
                    dumps(&json!({"entries": entries})), n_lines, cents.0, summary],
        )?;
        let id = conn.last_insert_rowid();
        host.feedback_created(conn, id)?;
        Ok((id, summary, n_lines, cents, receipts))
    })?;
    Ok(
        json!({"id": fid, "target": "item", "action": "category", "summary": summary, "check_key": check_key,
              "applied": {"lines": n_lines, "receipts": receipts, "cents": cents}, "undo": true}),
    )
}

enum Plan {
    Link {
        tid: String,
        t: Value,
        want: Want,
    },
    None {
        asked: Vec<String>,
    },
    Unlink {
        tid: String,
        replaced: Obj,
    },
    KeepPhoto {
        prim: Obj,
        others: Vec<i64>,
        plive: Vec<Obj>,
    },
}

fn user_by(extra: &[(&str, Value)]) -> Obj {
    let mut m = Obj::new();
    m.insert("by".into(), json!("user"));
    for (k, v) in extra {
        m.insert((*k).into(), v.clone());
    }
    m
}

pub fn feedback_receipt(
    conn: &Connection,
    host: &mut dyn Host,
    body: &Obj,
    inp: &Inputs,
) -> R<Value> {
    let tax = inp.tax;
    let action = str_field(body, "action", 20)?;
    let act = action.as_deref();
    let id = str_field(body, "id", 300)?.unwrap_or_default();
    let Some(caps) = RECEIPT_ID.caps(&id) else {
        return api(404, "no such receipt");
    };
    let rid = int_of(py::group(&caps, 1));
    let mut tid = caps.get(2).map(|m| m.as_str().to_string());
    if tid.is_none() != matches!(act, Some("none" | "unlink" | "keep_photo")) {
        return api(
            400,
            "link and keep_mine name a charge (receipt:charge); the others name the receipt only",
        );
    }
    if ["scope", "category", "parts"]
        .iter()
        .any(|k| body.get(*k).is_some_and(|v| !v.is_null()))
    {
        return api(400, "scope, category and parts are not for a receipt");
    }
    let Some(r) = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?.pop() else {
        return api(404, "no such receipt");
    };
    let mut check_key = str_field(body, "check_key", 400)?;
    let own = format!("match:{rid}");
    if check_key.as_ref().is_some_and(|c| *c != own) {
        return api(400, "that check is about something else");
    }
    if check_key
        .as_ref()
        .is_some_and(|c| !inp.open.contains_key(c))
    {
        return api(409, "that check is already answered");
    }
    if check_key.is_none()
        && inp.open.contains_key(&own)
        && matches!(act, Some("link" | "keep_mine" | "none"))
    {
        check_key = Some(own.clone());
    }
    let links: IndexMap<String, Obj> = rows(
        conn,
        "SELECT * FROM receipt_links WHERE receipt_id=?",
        [rid],
    )?
    .into_iter()
    .map(|x| (s(&x, "transaction_id").unwrap_or("").to_string(), x))
    .collect();
    let info = rmatch::match_info(&r).unwrap_or_default();
    let mut touch = vec![
        key("receipts", rid),
        key("receipt_links", rid),
        key("receipt_items", rid),
    ];
    let store = store_label(s(&r, "store"));
    let mut payload = Obj::new();
    payload.insert("receipt_id".into(), json!(rid));
    payload.insert("label".into(), json!(store));
    let bank = inp.bank;
    let status = s(&r, "status").unwrap_or("");
    let counting = rmatch::receipt_counts(&r) && rmatch::COUNTING.contains(&status);
    let total = cents(&r, "total_cents").unwrap_or(Cents::ZERO);
    let reason = info.get("reason").and_then(Value::as_str);
    let plan = match act {
        Some("link" | "keep_mine") => {
            let tid = tid.clone().unwrap_or_default();
            if !counting {
                return api(
                    409,
                    "this receipt does not count (a duplicate, deleted, or not read yet)",
                );
            }
            if links.values().any(|x| s(x, "state") == Some("linked")) {
                return api(409, "undo the receipt's match first");
            }
            let Some(t) = bank.get(&tid).filter(|t| truthy(Some(t))).cloned() else {
                return api(404, "no such transaction");
            };
            if t.get("amount_cents").and_then(Value::as_i64).map(Cents) != Some(-total) {
                return api(400, "that charge is not the receipt's total");
            }
            if json!(rmatch::lines_total(conn, rid)?)
                != r.get("total_cents").cloned().unwrap_or(Value::Null)
            {
                return api(409, "this receipt's lines don't add up to its total yet");
            }
            if rmatch::claimed(conn, rid)?.contains(&tid) {
                return api(409, "that charge already has a receipt");
            }
            payload.insert("transaction_id".into(), json!(tid));
            payload.insert(
                "merchant".into(),
                t.get("merchant").cloned().unwrap_or(Value::Null),
            );
            touch.extend([
                key("txn_splits", tid.as_str()),
                key("txn_overrides", tid.as_str()),
                key("settings", rmatch::STORE_MAP),
            ]);
            let mut rws = IndexMap::new();
            let want = if act == Some("keep_mine") {
                if links.get(&tid).and_then(|x| s(x, "state")) != Some("asked")
                    || !matches!(reason, Some("user_split" | "user_category"))
                {
                    return api(409, "nothing of yours to keep on that charge");
                }
                rws.insert(tid.clone(), ("linked".to_string(), None, t.clone()));
                let mut m = Obj::new();
                m.insert("reason".into(), info["reason"].clone());
                m.insert("kept".into(), json!(true));
                Want {
                    status: "linked".into(),
                    rows: rws,
                    parts: vec![],
                    m: Some(m),
                }
            } else if truthy(t.get("pending")) {
                rws.insert(tid.clone(), ("pending_hint".to_string(), None, t.clone()));
                Want {
                    status: "pending_hint".into(),
                    rows: rws,
                    parts: vec![],
                    m: Some(user_by(&[])),
                }
            } else {
                let w = match rmatch::want_linked(conn, &r, &t, tax, Some(&user_by(&[])))? {
                    Some(w) => Some(w),
                    None => rmatch::want_linked(
                        conn,
                        &r,
                        &t,
                        tax,
                        Some(&user_by(&[("netted", json!(true))])),
                    )?,
                };
                match w {
                    Some(w) => w,
                    None => return api(409, "this receipt's lines can't make that charge"),
                }
            };
            Plan::Link { tid, t, want }
        }
        Some("none") => {
            let asked: Vec<String> = links
                .iter()
                .filter(|(_, x)| s(x, "state") == Some("asked"))
                .map(|(k, _)| k.clone())
                .collect();
            if status != "asked"
                || info.is_empty()
                || matches!(reason, Some("user_split" | "user_category"))
            {
                return api(409, "no question about this receipt's charge is open");
            }
            payload.insert("rejected".into(), json!(asked.len()));
            Plan::None { asked }
        }
        Some("unlink") => {
            let Some(live) = links
                .values()
                .find(|x| LIVE.contains(&s(x, "state").unwrap_or("")))
            else {
                return api(409, "this receipt is not matched to a charge");
            };
            let t = s(live, "transaction_id").unwrap_or("").to_string();
            tid = Some(t.clone());
            touch.extend([
                key("txn_splits", t.as_str()),
                key("txn_overrides", t.as_str()),
            ]);
            let replaced = match info.get("replaced") {
                Some(Value::Object(o)) => o.clone(),
                Some(v) if truthy(Some(v)) => return Err(Fail::Py("AttributeError")),
                _ => Obj::new(),
            };
            payload.insert("transaction_id".into(), json!(t));
            payload.insert("restored".into(), json!(!replaced.is_empty()));
            Plan::Unlink { tid: t, replaced }
        }
        _ => {
            let dup = i(&r, "duplicate_of").filter(|d| *d != 0);
            let Some(dup) = dup.filter(|_| status == "duplicate") else {
                return api(409, "this receipt is not a duplicate");
            };
            let prim = rows(conn, "SELECT * FROM receipts WHERE id=?", [dup])?.pop();
            let Some(prim) = prim.filter(rmatch::receipt_counts) else {
                return api(409, "the receipt it duplicates no longer counts");
            };
            if prim.get("total_cents") != r.get("total_cents") {
                return api(409, "the two receipts' totals differ");
            }
            let pid = i(&prim, "id").unwrap_or(0);
            let others: Vec<i64> = rows(
                conn,
                "SELECT id FROM receipts WHERE duplicate_of=? AND id NOT IN (?, ?)",
                params![pid, rid, pid],
            )?
            .iter()
            .filter_map(|x| i(x, "id"))
            .collect();
            let plive: Vec<Obj> = rows(
                conn,
                "SELECT * FROM receipt_links WHERE receipt_id=?",
                [pid],
            )?
            .into_iter()
            .filter(|x| s(x, "state") == Some("linked"))
            .collect();
            touch.extend([
                key("receipts", pid),
                key("receipt_links", pid),
                key("receipt_aliases", pid),
                key("receipt_aliases", rid),
            ]);
            touch.extend(others.iter().map(|o| key("receipts", *o)));
            touch.extend(plive.iter().map(|x| {
                key(
                    "txn_splits",
                    x.get("transaction_id").cloned().unwrap_or(Value::Null),
                )
            }));
            payload.insert("primary_was".into(), json!(pid));
            Plan::KeepPhoto {
                prim,
                others,
                plive,
            }
        }
    };
    match &check_key {
        Some(c) => {
            touch.push(key("check_marks", c.as_str()));
            let imp = inp
                .open
                .get(c)
                .and_then(|x| x.get("impact_cents"))
                .cloned()
                .unwrap_or(Value::Null);
            payload.insert("check_impact_cents".into(), imp);
        }
        None => touch.push(key("check_marks", own.as_str())),
    }
    let (fid, summary, imp) = in_tx(conn, || {
        let entries = host.snap(conn, &touch)?;
        apply(conn, &plan, act, rid, &r, tax, inp)?;
        if let Some(c) = &check_key {
            upsert_mark(conn, c, act)?;
        }
        let imp = host.impact(conn)?;
        let g = |k: &str| imp.get(k).cloned().unwrap_or(Value::Null);
        payload.insert("safe_delta_cents".into(), g("safe_delta_cents"));
        payload.insert("spend_delta_cents".into(), g("spend_delta_cents"));
        payload.insert("months".into(), g("months"));
        payload.insert(
            "after".into(),
            Value::Array(host.snap(conn, &keys_of(&entries))?),
        );
        let summary = receipt_summary(act.unwrap_or(""), &payload, &imp, conn, rid, tax)?;
        let target_id = match &tid {
            Some(t) if !t.is_empty() => format!("{rid}:{t}"),
            _ => rid.to_string(),
        };
        conn.execute(
            "INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) \
             VALUES(?,?,?,?,?,?,?,?,?,?)",
            params![now(), "receipt", target_id, act, dumps_obj(&payload), check_key, dumps(&json!({"entries": entries})),
                    sql_value(&g("transactions")), sql_value(&g("cents")), summary],
        )?;
        let id = conn.last_insert_rowid();
        host.feedback_created(conn, id)?;
        Ok((id, summary, imp))
    })?;
    let g = |k: &str| imp.get(k).cloned().unwrap_or(Value::Null);
    Ok(
        json!({"id": fid, "target": "receipt", "action": act, "summary": summary, "check_key": check_key,
              "applied": {"transactions": g("transactions"), "cents": g("cents"), "months": g("months")},
              "safe_delta_cents": g("safe_delta_cents"), "spend_delta_cents": g("spend_delta_cents"), "undo": true}),
    )
}

fn apply(
    conn: &Connection,
    plan: &Plan,
    act: Option<&str>,
    rid: i64,
    r: &Obj,
    tax: &Tax,
    inp: &Inputs,
) -> R<()> {
    match plan {
        Plan::Link { tid, t, want } => {
            let mut want = want.clone();
            if want.status == "linked" && act == Some("link") {
                let (kind, user_cat) = rmatch::user_edit(conn, tid)?;
                let one = want.rows.values().next().and_then(|v| v.1.clone());
                let mut replaced = Obj::new();
                if kind == Some("split") {
                    let mine = rows(
                        conn,
                        "SELECT * FROM txn_splits WHERE transaction_id=? AND source != 'receipt' ORDER BY rowid",
                        [tid],
                    )?;
                    replaced.insert(
                        "txn_splits".into(),
                        Value::Array(mine.into_iter().map(Value::Object).collect()),
                    );
                    conn.execute(
                        "DELETE FROM txn_splits WHERE transaction_id=? AND source != 'receipt'",
                        [tid],
                    )?;
                }
                if kind == Some("category")
                    && !(one.is_some() && Some(tax.normalise(user_cat.as_deref())) == one)
                {
                    replaced.insert("category".into(), json!(user_cat));
                    conn.execute(
                        "UPDATE txn_overrides SET category=NULL WHERE transaction_id=?",
                        [tid],
                    )?;
                }
                if !replaced.is_empty() {
                    let mut m = want.m.clone().unwrap_or_default();
                    m.insert("replaced".into(), Value::Object(replaced));
                    want.m = Some(m);
                }
            }
            rmatch::settle(conn, rid, &want, None)?;
            if act == Some("link")
                && !rmatch::store_match(s(r, "store"), t, &rmatch::learned(conn)?)
            {
                rmatch::learn(
                    conn,
                    s(r, "store"),
                    t.get("merchant_key").and_then(Value::as_str).unwrap_or(""),
                )?;
            }
        }
        Plan::None { asked } => {
            let stamp = now();
            for k in asked {
                conn.execute(
                    "UPDATE receipt_links SET state='rejected', updated_at=? WHERE receipt_id=? AND transaction_id=?",
                    params![stamp, rid, k],
                )?;
            }
            rmatch::settle(conn, rid, &rmatch::nothing(), Some(&stamp))?;
        }
        Plan::Unlink { tid, replaced } => {
            let stamp = now();
            conn.execute(
                "DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt'",
                [rid],
            )?;
            if let Some(Value::Array(splits)) =
                replaced.get("txn_splits").filter(|v| truthy(Some(v)))
                && !exists(
                    conn,
                    "SELECT 1 FROM txn_splits WHERE transaction_id=?",
                    [tid],
                )?
            {
                for row in splits.iter().filter_map(Value::as_object) {
                    let cols: Vec<&String> = row.keys().collect();
                    let sql = format!(
                        "INSERT INTO txn_splits({}) VALUES({})",
                        cols.iter()
                            .map(|c| c.as_str())
                            .collect::<Vec<_>>()
                            .join(", "),
                        vec!["?"; cols.len()].join(", ")
                    );
                    conn.execute(
                        &sql,
                        rusqlite::params_from_iter(row.values().map(sql_value)),
                    )?;
                }
            }
            if let Some(c) = replaced.get("category").filter(|v| truthy(Some(v))) {
                conn.execute(
                    "UPDATE txn_overrides SET category=? WHERE transaction_id=? AND category IS NULL",
                    params![sql_value(c), tid],
                )?;
            }
            conn.execute(
                "UPDATE receipt_links SET state='rejected', category=NULL, updated_at=? WHERE receipt_id=? AND transaction_id=?",
                params![stamp, rid, tid],
            )?;
            rmatch::settle(conn, rid, &rmatch::nothing(), Some(&stamp))?;
        }
        Plan::KeepPhoto {
            prim,
            others,
            plive,
        } => {
            let stamp = now();
            let pid = i(prim, "id").unwrap_or(0);
            let obj_or_empty = |raw: Option<&str>| match loads(raw) {
                Some(Value::Object(o)) => Ok(o),
                Some(v) if truthy(Some(&v)) => Err(Fail::Py("AttributeError")),
                _ => Ok(Obj::new()),
            };
            let mut pchk = obj_or_empty(s(prim, "checks"))?;
            let mut rchk = obj_or_empty(s(r, "checks"))?;
            let moved = pchk.shift_remove("match");
            if let Some(m) = moved.clone().filter(|m| !m.is_null()) {
                rchk.insert("match".into(), m);
            }
            conn.execute(
                "UPDATE receipts SET status=?, duplicate_of=NULL, checks=?, updated_at=? WHERE id=?",
                params![sql_value(&prim["status"]), dumps_obj(&rchk), stamp, rid],
            )?;
            conn.execute(
                "UPDATE receipts SET status='duplicate', duplicate_of=?, checks=?, updated_at=? WHERE id=?",
                params![rid, dumps_obj(&pchk), stamp, pid],
            )?;
            for o in others {
                conn.execute(
                    "UPDATE receipts SET duplicate_of=?, updated_at=? WHERE id=?",
                    params![rid, stamp, o],
                )?;
            }
            conn.execute("DELETE FROM receipt_links WHERE receipt_id=?", [rid])?;
            conn.execute(
                "UPDATE receipt_links SET receipt_id=? WHERE receipt_id=?",
                params![rid, pid],
            )?;
            conn.execute(
                "UPDATE txn_splits SET receipt_id=? WHERE receipt_id=? AND source='receipt'",
                params![rid, pid],
            )?;
            conn.execute(
                "UPDATE receipt_aliases SET receipt_id=? WHERE receipt_id=?",
                params![rid, pid],
            )?;
            rcat::allocate_receipt(conn, rid)?;
            rcat::recategorize(
                conn,
                tax,
                &rcat::defaults_from_txns(inp.txns),
                Some(&[rid]),
                &[],
            )?;
            let now_r = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?
                .pop()
                .ok_or(Fail::Py("TypeError"))?;
            let kept = match &moved {
                Some(Value::Object(m)) => truthy(m.get("kept")),
                Some(v) if truthy(Some(v)) => return Err(Fail::Py("AttributeError")),
                _ => false,
            };
            for x in plive {
                let t = s(x, "transaction_id")
                    .and_then(|k| inp.bank.get(k))
                    .filter(|t| truthy(Some(t)));
                let w = match t {
                    Some(t) if !kept => rmatch::want_linked(
                        conn,
                        &now_r,
                        t,
                        tax,
                        rmatch::match_info(&now_r).as_ref(),
                    )?,
                    _ => None,
                };
                if let Some(w) = w {
                    rmatch::settle(conn, rid, &w, Some(&stamp))?;
                }
            }
        }
    }
    Ok(())
}
