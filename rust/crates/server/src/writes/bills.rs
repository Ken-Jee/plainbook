use super::{Body, R, api, crash, int_field, iso_ok, iso_shape, s200, str_field};
use crate::hub::Hub;
use rebuild::bills::{KEYED_CADENCES, KEYED_KINDS};
use rusqlite::params_from_iter;
use serde_json::{Map, Value, json};
use views::db::{Row, rows, sql_value};
use views::py::truthy;
use views::unicode::strip;

pub(super) const KEYED_STATES: [&str; 3] = ["confirmed", "suggested", "declined"];
const PAID_FROM: [&str; 3] = ["checking", "card", "elsewhere"];

fn amount_cents(body: &Body) -> R<Option<i64>> {
    if body.get("amount_cents").is_none_or(Value::is_null) { return Ok(None); }
    match body["amount_cents"].as_i64() {
        Some(n) if n.abs_diff(0) <= 10_000_000_000_000 => Ok(Some(n)),
        _ => api(400, "amount_cents must be whole cents, at most 10000000000000 in magnitude"),
    }
}

fn opt(v: Option<String>) -> Value {
    v.filter(|s| !s.is_empty()).map_or(Value::Null, Value::String)
}

pub(super) fn pystr(v: &Value) -> String {
    match v {
        Value::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => i.to_string(),
            (_, Some(u)) => u.to_string(),
            _ => views::json::repr(n.as_f64().unwrap_or(0.0)),
        },
        other => views::py::fstr(other),
    }
}

fn tag_ok(t: &str) -> bool {
    let b = t.as_bytes();
    t.is_ascii()
        && (1..=24).contains(&b.len())
        && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
        && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
}

fn date_in(body: &Body, f: &str, out: &mut Map<String, Value>) -> R<()> {
    if body.contains_key(f) {
        let v = s200(body, f)?;
        if let Some(s) = v.as_deref().filter(|s| !s.is_empty())
            && !(iso_shape(s) && iso_ok(s)) {
                return api(400, format!("bad {f}"));
            }
        out.insert(f.into(), opt(v));
    }
    Ok(())
}

fn either<'a>(out: &'a Map<String, Value>, row: &'a Row, k: &str) -> &'a Value {
    out.get(k).or_else(|| row.get(k)).unwrap_or(&Value::Null)
}

pub(super) fn keyed_fields(body: &Body, row: &Row) -> R<Map<String, Value>> {
    let mut out = Map::new();
    if let Some(value) = body.get("cancel_intent") {
        let Some(on) = value.as_bool() else { return api(400, "cancel_intent: true or false"); };
        out.insert("cancel_intent".into(), json!(if on { 1 } else { 0 }));
    }
    if body.contains_key("kind") {
        let k = s200(body, "kind")?;
        if k.as_deref().is_some_and(|k| !k.is_empty() && !KEYED_KINDS.contains(&k)) {
            return api(400, "bad kind");
        }
        out.insert("kind".into(), opt(k));
    }
    if body.contains_key("cadence") {
        let c = s200(body, "cadence")?;
        if c.as_deref().is_some_and(|c| !c.is_empty() && !KEYED_CADENCES.contains(&c)) {
            return api(400, "bad cadence");
        }
        out.insert("cadence".into(), opt(c));
    }
    date_in(body, "next_date", &mut out)?;
    date_in(body, "ends_on", &mut out)?;
    date_in(body, "trial_ends_on", &mut out)?;
    if let Some(t) = body.get("trial") {
        let Value::Bool(on) = t else {
            return api(400, "trial: true or false");
        };
        if !on {
            out.insert("trial_state".into(), Value::Null);
            out.insert("trial_ends_on".into(), Value::Null);
        } else if !matches!(row.get("trial_state").and_then(Value::as_str), Some("confirmed" | "cancelled" | "converted")) {
            out.insert("trial_state".into(), json!("confirmed"));
        }
    }
    if truthy(either(&out, row, "trial_state")) && !truthy(either(&out, row, "trial_ends_on")) {
        return api(400, "a free trial needs the day it ends");
    }
    if out.get("trial_state").and_then(Value::as_str) == Some("confirmed")
        && out.get("trial_ends_on").is_some_and(truthy)
        && !body.contains_key("next_date")
        && !row.get("next_date").is_some_and(truthy)
    {
        let end = out["trial_ends_on"].clone();
        out.insert("next_date".into(), end);
    }
    if body.contains_key("tags") {
        let raw = &body["tags"];
        let pieces: Vec<String> = match raw {
            Value::Array(a) => a.iter().map(pystr).collect(),
            v if truthy(v) => pystr(v).split(',').map(String::from).collect(),
            _ => vec![String::new()],
        };
        let tags: Vec<String> = pieces.iter().map(|t| strip(t)).filter(|t| !t.is_empty()).map(str::to_lowercase).collect();
        if tags.len() > 8 || tags.iter().any(|t| !tag_ok(t)) {
            return api(400, "bad tags");
        }
        let mut seen: Vec<&str> = Vec::new();
        for t in &tags {
            if !seen.contains(&t.as_str()) {
                seen.push(t);
            }
        }
        let joined = seen.join(",");
        out.insert("tags".into(), opt(Some(joined)));
    }
    Ok(out)
}

fn bill_row(hub: &Hub, bid: i64) -> R<Option<Row>> {
    Ok(rows(&hub.hub, "SELECT * FROM bills WHERE id=?", [bid])?.into_iter().next())
}

fn paid_from(body: &Body) -> R<Option<String>> {
    let pf = s200(body, "paid_from")?;
    if pf.as_deref().is_some_and(|p| !p.is_empty() && !PAID_FROM.contains(&p)) {
        return api(400, "bad paid_from");
    }
    Ok(pf)
}

fn due_day(body: &Body) -> R<Option<i64>> {
    let day = int_field(body, "due_day", false)?;
    if day.is_some_and(|d| !(1..=31).contains(&d)) {
        return api(400, "due_day 1..31");
    }
    Ok(day)
}

fn day_of(v: &Value) -> R<Value> {
    match v.as_str().and_then(|s| s.get(8..10)).and_then(|s| s.parse::<i64>().ok()) {
        Some(d) => Ok(json!(d)),
        None => crash("ValueError"),
    }
}

pub fn add_bill(hub: &mut Hub, body: &Body) -> R<Value> {
    let label = strip(str_field(body, "label", 60)?.as_deref().unwrap_or("")).to_string();
    if label.is_empty() {
        return api(400, "label required");
    }
    let mut day = due_day(body)?.map_or(Value::Null, Value::from);
    let amount = amount_cents(body)?;
    let paid = paid_from(body)?;
    let tax = super::taxonomy(hub)?;
    let cat = s200(body, "category")?;
    if cat.as_deref().is_some_and(|c| !c.is_empty() && !tax.has(c)) {
        return api(400, "unknown category");
    }
    let k = keyed_fields(body, &Row::new())?;
    if k.get("next_date").is_some_and(truthy) && day.is_null() {
        day = day_of(&k["next_date"])?;
    }
    let series_key = opt(s200(body, "series_key")?);
    let source = s200(body, "source")?.filter(|s| !s.is_empty()).unwrap_or_else(|| "manual".into());
    let note = opt(s200(body, "note")?);
    let kv = |f: &str| k.get(f).cloned().unwrap_or(Value::Null);
    let vals = [
        json!(label),
        day,
        json!(amount),
        json!(if super::truthy(body, "variable") { 1 } else { 0 }),
        series_key,
        opt(cat),
        opt(paid),
        json!(source),
        note,
        json!(super::now()),
        json!(super::now()),
        kv("kind"),
        kv("cadence"),
        kv("next_date"),
        kv("ends_on"),
        kv("tags"),
        kv("trial_state"),
        kv("trial_ends_on"),
        k.get("cancel_intent").cloned().unwrap_or(json!(0)),
    ];
    hub.hub.execute(
        "INSERT INTO bills(label, due_day, amount_cents, variable, series_key, category, paid_from, source, note, created_at, updated_at, \
         kind, cadence, next_date, ends_on, tags, trial_state, trial_ends_on, cancel_intent) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        params_from_iter(vals.iter().map(sql_value)),
    )?;
    let id = hub.hub.last_insert_rowid();
    hub.bump();
    match bill_row(hub, id)? {
        Some(r) => Ok(Value::Object(r)),
        None => crash("TypeError"),
    }
}

pub fn patch_bill(hub: &mut Hub, bid: i64, body: &Body) -> R<Value> {
    let Some(mut row) = bill_row(hub, bid)? else {
        return api(404, "no such bill");
    };
    if body.contains_key("label") {
        let label = match str_field(body, "label", 60)?.filter(|s| !s.is_empty()) {
            Some(s) => s,
            None => match row.get("label") {
                Some(Value::String(s)) if !s.is_empty() => s.clone(),
                Some(Value::String(_)) => String::new(),
                _ => return crash("AttributeError"),
            },
        };
        row.insert("label".into(), json!(strip(&label)));
    }
    if body.contains_key("due_day") {
        row.insert("due_day".into(), json!(due_day(body)?));
    }
    if body.contains_key("amount_cents") {
        row.insert("amount_cents".into(), json!(amount_cents(body)?));
    }
    if body.contains_key("paid_from") {
        row.insert("paid_from".into(), opt(paid_from(body)?));
    }
    if body.contains_key("series_key") {
        row.insert("series_key".into(), opt(s200(body, "series_key")?));
    }
    if body.contains_key("note") {
        row.insert("note".into(), opt(s200(body, "note")?));
    }
    for f in ["active", "variable"] {
        if body.contains_key(f) {
            row.insert(f.into(), json!(if super::truthy(body, f) { 1 } else { 0 }));
        }
    }
    if body.contains_key("category") {
        let cat = s200(body, "category")?;
        if let Some(c) = cat.as_deref().filter(|c| !c.is_empty())
            && !super::taxonomy(hub)?.has(c) {
                return api(400, "unknown category");
            }
        row.insert("category".into(), opt(cat));
    }
    for (k, v) in keyed_fields(body, &row)? {
        row.insert(k, v);
    }
    if body.contains_key("next_date") && row.get("next_date").is_some_and(truthy) && !body.contains_key("due_day") {
        let d = day_of(&row["next_date"])?;
        row.insert("due_day".into(), d);
    }
    if body.contains_key("state") {
        let st = s200(body, "state")?;
        match st {
            Some(s) if KEYED_STATES.contains(&s.as_str()) => row.insert("state".into(), json!(s)),
            _ => return api(400, "bad state"),
        };
    }
    let cols = [
        "label", "due_day", "amount_cents", "variable", "series_key", "paid_from", "note", "active", "category", "kind", "cadence",
        "next_date", "ends_on", "tags", "state", "trial_state", "trial_ends_on", "cancel_intent",
    ];
    let mut vals = Vec::with_capacity(cols.len() + 2);
    for c in cols {
        match row.get(c) {
            Some(v) => vals.push(sql_value(v)),
            None => return crash("KeyError"),
        }
    }
    super::transaction::tx(hub, true, || {
        vals.push(rusqlite::types::Value::Text(super::now()));
        vals.push(rusqlite::types::Value::Integer(bid));
        hub.hub.execute(
            "UPDATE bills SET label=?, due_day=?, amount_cents=?, variable=?, series_key=?, paid_from=?, note=?, active=?, category=?, kind=?, \
             cadence=?, next_date=?, ends_on=?, tags=?, state=?, trial_state=?, trial_ends_on=?, cancel_intent=?, updated_at=? WHERE id=?",
            params_from_iter(vals),
        )?;
        Ok(())
    })?;
    Ok(Value::Object(row))
}

/// What was saved about a bill that is gone: its planner changes and answers. Folder links stay for the Undo of the folder.
pub(super) fn forget_bill(conn: &rusqlite::Connection, bid: i64) -> R<()> {
    conn.execute("UPDATE series_rules SET undone_at=? WHERE series_key='bill:'||? AND undone_at IS NULL", rusqlite::params![super::now(), bid])?;
    conn.execute("DELETE FROM check_marks WHERE key='bill:'||?", [bid])?;
    Ok(())
}

pub fn delete_bill(hub: &mut Hub, bid: i64) -> R<Value> {
    super::transaction::tx(hub, true, || {
        if hub.hub.execute("DELETE FROM bills WHERE id=?", [bid])? == 0 {
            return api(404, "no such bill");
        }
        forget_bill(&hub.hub, bid)?;
        Ok(json!({"deleted": bid}))
    })
}
