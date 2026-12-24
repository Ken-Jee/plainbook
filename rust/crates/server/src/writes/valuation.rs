use super::{api, transaction::tx, Body, R};
use crate::hub::{today_fail, Hub};
use money_core::{Cents, Day};
use rusqlite::params;
use serde_json::{json, Value};
use views::py::Get;

pub fn classify(hub: &Hub, aid: &str, body: &Body) -> R<Value> {
    let data = hub.data()?;
    if !data.d.at("accounts").as_array().into_iter().flatten().any(|a| a.s("account_id") == aid) {
        return api(404, "account not found");
    }
    let ty = body.get("type").and_then(Value::as_str);
    let subtype = match body.get("subtype") {
        None => "",
        Some(Value::String(s)) => s.as_str(),
        _ => return api(400, "subtype must be text"),
    };
    let valid = match ty {
        Some("depository") => ["checking", "savings", "cash", "other"].contains(&subtype),
        Some("investment") => ["brokerage", "retirement", "other"].contains(&subtype),
        Some("credit") => subtype == "credit card",
        Some("loan") => ["mortgage", "auto", "student", "personal", "other"].contains(&subtype),
        Some("unknown") | None if body.get("type") == Some(&Value::Null) || ty == Some("unknown") => subtype.is_empty(),
        _ => false,
    };
    if !valid { return api(400, "choose a valid account type and subtype"); }
    tx(hub, true, || {
        if let Some(ty) = ty {
            hub.hub.execute("INSERT INTO account_classifications VALUES(?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now')) ON CONFLICT(account_id) DO UPDATE SET type=excluded.type,subtype=excluded.subtype,updated_at=excluded.updated_at", params![aid,ty,subtype])?;
        } else {
            hub.hub.execute("DELETE FROM account_classifications WHERE account_id=?", [aid])?;
        }
        Ok(json!({"ok":true}))
    })
}

pub fn save(hub: &Hub, kind: &str, id: Option<i64>, body: &Body) -> R<Value> {
    let table = if kind == "asset" { "assets" } else { "debts" };
    let text = |key: &str| -> R<String> {
        match body.get(key).and_then(Value::as_str).map(str::trim) {
            Some(s) if !s.is_empty() && s.chars().count() <= 200 => Ok(s.to_owned()),
            _ => api(400, format!("{key} required (1–200 characters)")),
        }
    };
    let name = text("name")?;
    let category = text("category")?;
    let cents = match body.get("balance_cents").and_then(Value::as_i64) {
        Some(n) if (0..=10_000_000_000_000).contains(&n) => Cents(n),
        _ => return api(400, "balance_cents must be nonnegative whole cents, at most 10000000000000"),
    };
    let date = text("balance_as_of")?;
    let today = today_fail()?;
    let day = Day::parse_iso(&date).map_err(|_| views::err(400, "invalid valuation date"))?;
    if day > today || day.to_string() != date { return api(400, "valuation date must be today or earlier"); }
    let linked = match body.get("linked_account_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if !s.is_empty() && kind == "debt" => Some(s.clone()),
        _ => return api(400, "invalid linked account"),
    };
    if let Some(aid) = &linked {
        let data = hub.data()?;
        if !data.d.at("accounts").as_array().into_iter().flatten().any(|a|
            a.s("account_id") == aid && matches!(a.s("type"), "credit" | "loan")) {
            return api(400, "choose an existing credit or loan account");
        }
    }
    tx(hub, true, || {
        if let Some(id) = id {
            let exists: bool = hub.hub.query_row(&format!("SELECT EXISTS(SELECT 1 FROM {table} WHERE id=?)"), [id], |r| r.get(0))?;
            if !exists { return api(404, "manual item not found"); }
        }
        if let Some(aid) = &linked {
            let duplicate: bool = hub.hub.query_row("SELECT EXISTS(SELECT 1 FROM debts WHERE linked_account_id=? AND id != ?)", params![aid, id.unwrap_or(-1)], |r| r.get(0))?;
            if duplicate { return api(409, "that linked account already has a manual debt"); }
        }
        let item_id = if let Some(id) = id {
            hub.hub.execute(&format!("UPDATE {table} SET name=?,category=? WHERE id=?"), params![name, category, id])?;
            id
        } else {
            hub.hub.execute(&format!("INSERT INTO {table}(name,category,balance_cents,balance_as_of) VALUES(?,?,?,?)"), params![name, category, cents.0, date])?;
            hub.hub.last_insert_rowid()
        };
        if kind == "debt" {
            hub.hub.execute("UPDATE debts SET linked_account_id=? WHERE id=?", params![linked, item_id])?;
        }
        hub.hub.execute("INSERT INTO manual_valuations(kind,item_id,date,balance_cents) VALUES(?,?,?,?) ON CONFLICT(kind,item_id,date) DO UPDATE SET balance_cents=excluded.balance_cents", params![kind, item_id, date, cents.0])?;
        hub.hub.execute(&format!("UPDATE {table} SET (balance_as_of,balance_cents)=(SELECT date,balance_cents FROM manual_valuations WHERE kind=? AND item_id=? ORDER BY date DESC LIMIT 1) WHERE id=?"), params![kind, item_id, item_id])?;
        Ok(json!({"id":item_id}))
    })
}

/// Only the fields in `body`; the others stay as they are stored.
pub fn change(hub: &Hub, kind: &str, id: i64, body: &Body) -> R<Value> {
    let sql = if kind == "asset" { "SELECT name,category,balance_cents,balance_as_of FROM assets WHERE id=?" }
        else { "SELECT name,category,balance_cents,balance_as_of,linked_account_id FROM debts WHERE id=?" };
    let Some(mut row) = views::db::rows(&hub.hub, sql, [id])?.into_iter().next() else { return api(404, "manual item not found") };
    row.extend(body.clone());
    save(hub, kind, Some(id), &row)
}

pub fn delete(hub: &Hub, kind: &str, id: i64) -> R<Value> {
    let table = if kind == "asset" { "assets" } else { "debts" };
    tx(hub, true, || {
        if hub.hub.execute(&format!("DELETE FROM {table} WHERE id=?"), [id])? == 0 { return api(404, "manual item not found"); }
        hub.hub.execute("DELETE FROM manual_valuations WHERE kind=? AND item_id=?", params![kind, id])?;
        Ok(json!({"ok":true}))
    })
}

pub fn snapshot(hub: &Hub) -> R<Value> {
    let today = today_fail()?;
    let ctx = hub.ctx(today);
    let valuation = views::valuation::current(&ctx)?;
    hub.hub.execute("INSERT INTO valuation_snapshots(recorded_at,date,valuation) VALUES(strftime('%Y-%m-%dT%H:%M:%fZ','now'),?,?)", params![today.to_string(), valuation.to_string()])?;
    hub.bump();
    Ok(valuation)
}
