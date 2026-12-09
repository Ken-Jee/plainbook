use super::{Body, R, api, crash, date_field, int_field, py_int, rb, s200, str_field};
use crate::hub::Hub;
use money_core::Day;
use rebuild::engine::parse_cadence;
use rebuild::planner::{CARRY_SETTING, PAY_CADENCES};
use rebuild::py::{arr, day10};
use rusqlite::params_from_iter;
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashSet};
use views::db::{Row, rows, sql_value};
use views::py::{Get, truthy};
use views::unicode::strip;
use views::Fail;

const FIELDS: [&str; 6] = ["amount", "cadence", "day", "paycheck", "category", "skip"];
const SCOPES: [&str; 2] = ["one", "forward"];
const BILL_CADENCES: [&str; 5] = ["weekly", "biweekly", "monthly", "quarterly", "yearly"];
const ANCHORED: [&str; 3] = ["weekly", "biweekly", "monthly"];

fn is_str(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn known_keys(d: &Value) -> HashSet<String> {
    let mut out = HashSet::new();
    for r in arr(&d["recurring"]) {
        if let Some(k) = r.opt_s("series_key") {
            out.insert(k.to_string());
        }
    }
    for b in arr(&d["bills"]["bills"]) {
        if !b.at("id").is_null() {
            out.insert(format!("bill:{}", super::bills::pystr(b.at("id"))));
        }
    }
    for p in arr(&d["pay"]["series"]) {
        if let Some(k) = p.opt_s("key") {
            out.insert(k.to_string());
        }
    }
    out
}

fn rule_view(hub: &Hub, rid: i64) -> R<Row> {
    match rows(&hub.hub, "SELECT * FROM series_rules WHERE id=?", [rid])?.into_iter().next() {
        Some(r) => Ok(r),
        None => api(404, "no such rule"),
    }
}

fn after(hub: &mut Hub, key: &Value) -> R<Value> {
    let view = hub.data()?;
    let s = key.as_str().and_then(|k| view.d["projection"]["series"].get(k));
    let nxt = match s {
        Some(s) if truthy(s) => s.at("next"),
        _ => &Value::Null,
    };
    if !truthy(nxt) {
        return Ok(Value::Null);
    }
    Ok(json!({"date": nxt.at("date"), "orig_date": nxt.at("orig_date"), "amount_cents": nxt.at("amount_cents"), "column": nxt.at("column")}))
}

fn slot(days: &[i64], frm: Day) -> R<i64> {
    let (y, m, fd) = frm.ymd();
    let last = (28..=31).rev().find(|&d| Day::from_ymd(y, m, d).is_ok()).unwrap_or(28) as i64;
    let fd = fd as i64;
    if let Some(&hit) = days.iter().find(|&&d| d.min(last) == fd) {
        return Ok(hit);
    }
    match days.iter().min_by_key(|&&d| ((d.min(last) - fd).abs(), d)) {
        Some(&d) => Ok(d),
        None => crash("ValueError"),
    }
}

struct Bounds<'a> {
    min: String,
    max: String,
    after: Option<&'a str>,
    before: Option<&'a str>,
    me: &'a Value,
}

fn iso_step(s: &str, days: i64) -> R<String> {
    let d = Day::parse_iso(s).map_err(|_| Fail::Crash("ValueError"))?;
    Ok(rebuild::py::add_days(d, days).map_err(rb)?.iso())
}

fn day_bounds<'a>(d: &'a Value, as_of: Day, key: &str, frm: &str) -> R<Bounds<'a>> {
    let occ: Vec<&Value> = arr(&d["projection"]["occurrences"]).iter().filter(|o| is_str(o.at("key"), key)).collect();
    let Some(me) = occ.iter().find(|o| is_str(o.at("orig_date"), frm)) else {
        return api(400, "no projected date for this bill on from_date");
    };
    let before = occ.iter().filter(|o| o.s("orig_date") < frm).map(|o| o.s("date").max(o.s("orig_date"))).max();
    let after = occ.iter().filter(|o| o.s("orig_date") > frm).map(|o| o.s("date").min(o.s("orig_date"))).min();
    let today = as_of.iso();
    let mut lo = today.as_str().min(frm).to_string();
    if let Some(b) = before {
        lo = lo.max(iso_step(b, 1)?);
    }
    let Some(mut hi) = d["projection"].get("horizon").map(|h| h.as_str().unwrap_or("").to_string()) else {
        return crash("KeyError");
    };
    if let Some(a) = after {
        hi = hi.min(iso_step(a, -1)?);
    }
    Ok(Bounds { min: lo, max: hi, after: before, before: after, me })
}

pub fn forward_day_bounds(hub: &mut Hub, query: &[(String, String)]) -> R<Value> {
    let view = hub.data()?;
    let q = views::Q::new(query);
    let (key, frm) = (q.get("series_key").unwrap_or(""), q.get("from_date").unwrap_or(""));
    if !known_keys(&view.d).contains(key) {
        return api(404, "no such bill or paycheck");
    }
    let b = day_bounds(&view.d, view.as_of, key, frm)?;
    Ok(json!({"series_key": key, "from_date": frm, "min": b.min, "max": b.max}))
}

fn check_forward_day(d: &Value, as_of: Day, key: &str, frm: &str, value: &str) -> R<()> {
    let b = day_bounds(d, as_of, key, frm)?;
    if value < b.min.as_str() {
        let today = as_of.iso();
        return api(
            400,
            match b.after {
                Some(a) if !a.is_empty() && b.min.as_str() > today.as_str().min(frm) => {
                    format!("value: from now on, a date after {a}, or use This one")
                }
                _ => format!("value: from now on, a date on or after {}", b.min),
            },
        );
    }
    if let Some(n) = b.before.filter(|n| !n.is_empty() && value >= *n) {
        return api(400, format!("value: from now on, a date before the next one ({n}), or use This one"));
    }
    if let Some((name, days)) = parse_cadence(b.me.opt_s("cadence_value").unwrap_or(""))
        && name == "semimonthly" {
            let days = days.ints();
            let s = slot(days, day10(frm).map_err(rb)?)?;
            let vd = day10(value).map_err(rb)?.ymd().2 as i64;
            if days.contains(&vd) && vd != s {
                return api(400, "value: that day of the month is already the other payday, or use This one");
            }
        }
    Ok(())
}

fn paycheck_shift_ok(value: &str) -> R<bool> {
    let t = value.trim_start_matches(['+', '-']);
    if t.is_empty() || !t.chars().all(|c| views::unicode::digit(c).is_some()) {
        return Ok(false);
    }
    if value.len() - t.len() > 1 {
        return crash("ValueError");
    }
    Ok(py_int(value).is_some_and(|n| (-6..=6).contains(&n) && n != 0))
}

pub fn add_series_rule(hub: &mut Hub, body: &Body) -> R<Value> {
    let view = hub.data()?;
    let d = &view.d;
    let key = str_field(body, "series_key", 200)?.unwrap_or_default();
    if key.is_empty() || !known_keys(d).contains(&key) {
        return api(404, "no such bill or paycheck");
    }
    let field = s200(body, "field")?;
    let scope = s200(body, "scope")?.filter(|s| !s.is_empty()).unwrap_or_else(|| "one".into());
    let Some(field) = field.filter(|f| FIELDS.contains(&f.as_str())) else {
        return api(400, format!("field must be one of {}", FIELDS.join(", ")));
    };
    if !SCOPES.contains(&scope.as_str()) {
        return api(400, "scope must be one or forward");
    }
    let forward = scope == "forward";
    let Some(mut frm) = date_field(body, "from_date")? else {
        return api(400, "from_date required");
    };
    let until = date_field(body, "until_date")?;
    if until.as_deref().is_some_and(|u| !forward || u < frm.as_str()) {
        return api(400, "until_date only on a forward rule, on or after from_date");
    }
    let is_pay = arr(&d["pay"]["series"]).iter().any(|p| is_str(p.at("key"), &key));
    let occ = arr(&d["projection"]["occurrences"]);
    let mine = || occ.iter().filter(|o| is_str(o.at("key"), &key));
    if !forward && !mine().any(|o| is_str(o.at("orig_date"), &frm)) {
        return api(400, "no projected date for this bill on from_date");
    }
    let raw = body.get("value").unwrap_or(&Value::Null);
    let value = match field.as_str() {
        "amount" => {
            let v = int_field(body, "value", true)?.unwrap_or(0);
            if !(0..=1_000_000_000).contains(&v) {
                return api(400, "value: cents 0..1,000,000,000");
            }
            v.to_string()
        }
        "cadence" => {
            let value = str_field(body, "value", 800)?.unwrap_or_default();
            let parsed = parse_cadence(&value);
            let known: &[&str] = if is_pay { &PAY_CADENCES } else { &BILL_CADENCES };
            let Some((name, _)) = parsed.filter(|(n, _)| forward && known.contains(&n.as_str())) else {
                return api(400, "cadence: a forward rule with a known cadence");
            };
            if is_pay {
                let days: BTreeSet<&str> = mine().flat_map(|o| [o.s("date"), o.s("orig_date")]).collect();
                if !days.contains(frm.as_str()) {
                    let near = days.iter().rfind(|x| **x <= frm.as_str());
                    let tail = near.map_or(String::new(), |n| format!(" (the one on or before it: {n})"));
                    return api(400, format!("from_date: a payday of this paycheck{tail}"));
                }
                let rolled = mine().find(|o| is_str(o.at("orig_date"), &frm)).map(|o| o.at("date"));
                if let Some(r) = rolled.filter(|r| truthy(r)).and_then(Value::as_str)
                    && (name == "weekly" || name == "biweekly") && r < frm.as_str() {
                        frm = r.to_string();
                    }
            }
            value
        }
        "day" => {
            let Some(value) = date_field(body, "value")? else {
                return api(400, "value: the new date, YYYY-MM-DD");
            };
            if forward {
                check_forward_day(d, view.as_of, &key, &frm, &value)?;
            }
            value
        }
        "paycheck" => {
            if is_pay {
                return api(400, "a paycheck has no paycheck");
            }
            let mut value = str_field(body, "value", 12)?.unwrap_or_default();
            if !forward {
                if value != "paid" {
                    value = date_field(body, "value")?.unwrap_or_default();
                    let planner = &d["planner"];
                    let shown = arr(&planner["columns"]).iter().any(|c| is_str(c.at("payday"), &value));
                    let cur_from = planner["current"].at("from");
                    let cur_from = if truthy(cur_from) { cur_from.as_str().unwrap_or("") } else { "" };
                    if !shown && value != cur_from {
                        return api(400, "value: a payday shown in the planner, or paid");
                    }
                }
            } else if !paycheck_shift_ok(&value)? {
                return api(400, "value: paychecks earlier (-1) or later (+1), from now on");
            }
            value
        }
        "category" => {
            let value = str_field(body, "value", 80)?.unwrap_or_default();
            if !view.tax.has(&value) || !view.tax.active(&value) {
                return api(400, "value: a live category");
            }
            value
        }
        _ => {
            let one = match raw {
                Value::Null | Value::Bool(true) => true,
                Value::String(s) => s == "1",
                Value::Number(n) => n.as_f64() == Some(1.0),
                _ => false,
            };
            if !one {
                return api(400, "skip takes no value");
            }
            "1".to_string()
        }
    };
    drop(view);
    let id = super::transaction::tx(hub, false, || {
        hub.hub.execute(
            "INSERT INTO series_rules(series_key, field, value, scope, from_date, until_date, created_at) VALUES(?,?,?,?,?,?,?)",
            rusqlite::params![key, field, value, scope, frm, until, super::now()],
        )?;
        let id = hub.hub.last_insert_rowid();
        Ok(id)
    })?;
    let rule = rule_view(hub, id)?;
    let next = after(hub, &json!(key))?;
    Ok(json!({"rule": rule, "next": next, "undo": format!("/api/series-rules/{id}/undo")}))
}

pub fn undo_redo_series_rule(hub: &mut Hub, rid: i64, redo: bool) -> R<Value> {
    let rule = rule_view(hub, rid)?;
    let undone = rule.is("undone_at");
    if redo && undone {
        rule_flip(hub, &rule, "UPDATE series_rules SET undone_at=NULL WHERE id=?", rusqlite::params![rid])?;
    } else if !redo && !undone {
        rule_flip(hub, &rule, "UPDATE series_rules SET undone_at=? WHERE id=? AND undone_at IS NULL", rusqlite::params![super::now(), rid])?;
    }
    let now = rule_view(hub, rid)?;
    let next = after(hub, rule.at("series_key"))?;
    let link = if redo { "undo" } else { "redo" };
    let mut out = Map::new();
    out.insert("rule".into(), Value::Object(now));
    out.insert("next".into(), next);
    out.insert(link.into(), json!(format!("/api/series-rules/{rid}/{link}")));
    Ok(Value::Object(out))
}

fn rule_flip(hub: &Hub, _rule: &Row, sql: &str, args: impl rusqlite::Params) -> R<()> {
    super::transaction::tx(hub, false, || {
        hub.hub.execute(sql, args)?;
        Ok(())
    })
}

fn day_items(days: &Value) -> Vec<Value> {
    match days {
        Value::Array(a) => a.clone(),
        v if truthy(v) => super::bills::pystr(v).split(',').map(|s| json!(s)).collect(),
        _ => vec![json!("")],
    }
}

fn filled(x: &Value) -> bool {
    match x {
        Value::String(s) => !strip(s).is_empty(),
        _ => true,
    }
}

fn int_of(x: &Value) -> Option<i128> {
    match x {
        Value::Bool(b) => Some(*b as i128),
        Value::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => Some(i as i128),
            (_, Some(u)) => Some(u as i128),
            _ => {
                let f = n.as_f64()?;
                f.is_finite().then(|| if f.abs() >= 1e30 { f.signum() as i128 * 10i128.pow(30) } else { f.trunc() as i128 })
            }
        },
        Value::String(s) => py_int(s),
        _ => None,
    }
}

fn pay_days(cad: &str, days: &Value) -> R<Value> {
    let items: Vec<Value> = day_items(days).into_iter().filter(filled).collect();
    match cad {
        "semimonthly" => {
            let mut ds = BTreeSet::new();
            for x in &items {
                match int_of(x) {
                    Some(n) => ds.insert(n),
                    None => return api(400, "days: two days of the month"),
                };
            }
            let ds: Vec<i128> = ds.into_iter().collect();
            if ds.len() != 2 || !ds.iter().all(|x| (1..=31).contains(x)) {
                return api(400, "days: two days of the month (31 = the last day)");
            }
            Ok(json!(format!("{},{}", ds[0], ds[1])))
        }
        "dates" => {
            let mut ds = BTreeSet::new();
            for x in &items {
                match Day::parse_iso(strip(&super::bills::pystr(x))) {
                    Ok(d) => ds.insert(d.iso()),
                    Err(_) => return api(400, "days: dates YYYY-MM-DD"),
                };
            }
            if !(1..=60).contains(&ds.len()) {
                return api(400, "days: 1 to 60 dates");
            }
            Ok(json!(ds.into_iter().collect::<Vec<_>>().join(",")))
        }
        _ => Ok(Value::Null),
    }
}

fn pay_fields(body: &Body, partial: bool) -> R<Map<String, Value>> {
    let mut out = Map::new();
    let wants = |k: &str| body.contains_key(k) || !partial;
    if wants("label") {
        let label = str_field(body, "label", 60)?.unwrap_or_default();
        let label = strip(&label);
        out.insert("label".into(), json!(if label.is_empty() { "Paycheck" } else { label }));
    }
    if wants("cadence") {
        let Some(cad) = s200(body, "cadence")?.filter(|c| PAY_CADENCES.contains(&c.as_str())) else {
            return api(400, format!("cadence: {}", PAY_CADENCES.join(", ")));
        };
        out.insert("cadence".into(), json!(cad));
        let days = pay_days(&cad, body.get("days").unwrap_or(&Value::Null))?;
        out.insert("days".into(), days);
    }
    if wants("anchor_date") {
        let anchor = date_field(body, "anchor_date")?;
        let cad = out.get("cadence").and_then(Value::as_str).unwrap_or("biweekly");
        if anchor.is_none() && ANCHORED.contains(&cad) {
            return api(400, "anchor_date: one payday, YYYY-MM-DD");
        }
        out.insert("anchor_date".into(), json!(anchor));
    }
    if wants("amount_cents") {
        let amt = int_field(body, "amount_cents", !partial)?;
        if amt.is_some_and(|a| !(1..=1_000_000_000).contains(&a)) {
            return api(400, "amount_cents: more than 0");
        }
        out.insert("amount_cents".into(), json!(amt));
    }
    if body.contains_key("active") {
        out.insert("active".into(), json!(if super::truthy(body, "active") { 1 } else { 0 }));
    }
    Ok(out)
}

fn pay_row(hub: &Hub, sql: &str, arg: rusqlite::types::Value) -> R<Value> {
    match rows(&hub.hub, sql, [arg])?.into_iter().next() {
        Some(r) => Ok(Value::Object(r)),
        None => crash("TypeError"),
    }
}

fn with_needs_pay(hub: &mut Hub, row: Value) -> R<Value> {
    let view = hub.data()?;
    Ok(json!({"pay_series": row, "needs_pay": view.d["planner"].at("needs_pay")}))
}

/// The paycheck from the deposits the user ticked (twin of Hub._save_picks). Like Yes on a suggestion, every deposit from
/// that payer, past and future, counts as pay; when the planner sees no rhythm in them, the picked one is kept by hand.
fn save_picks(hub: &mut Hub, o: &Value, stamp: &str) -> R<Value> {
    let skey = o.s("series_key").to_string();
    let mut pick = Map::new();
    pick.insert("category".into(), json!(rebuild::paysuggest::INCOME_CATEGORY));
    super::txn::patch_merchant(hub, &skey, &pick)?;
    let cad_text = o.s("cadence").to_string();
    let cad = cad_text.split(':').next().unwrap_or("").to_string();
    hub.hub.execute(
        "INSERT INTO pay_series(label, cadence, amount_cents, source, active, series_key, created_at, updated_at) \
         VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_key) WHERE series_key IS NOT NULL DO UPDATE SET active=excluded.active, \
         updated_at=excluded.updated_at",
        params_from_iter([
            sql_value(o.at("label")),
            sql_value(&json!(cad)),
            sql_value(o.at("amount_cents")),
            sql_value(&json!("detected")),
            sql_value(&json!(1)),
            sql_value(&json!(skey)),
            sql_value(&json!(stamp)),
            sql_value(&json!(stamp)),
        ]),
    )?;
    hub.bump();
    let seen = {
        let view = hub.data()?;
        arr(&view.d["pay"]["series"]).iter().any(|p| is_str(p.at("key"), &skey) && truthy(p.at("active")))
    };
    if seen {
        return pay_row(hub, "SELECT * FROM pay_series WHERE series_key=?", rusqlite::types::Value::Text(skey));
    }
    hub.hub.execute("UPDATE pay_series SET active=0 WHERE series_key=?", [&skey])?;
    let days = if cad == "semimonthly" { cad_text.split_once(':').map(|(_, d)| d.to_string()) } else { None };
    let anchor = if days.is_some() { Value::Null } else { o.at("last").clone() };
    hub.hub.execute(
        "INSERT INTO pay_series(label, cadence, anchor_date, amount_cents, source, active, days, created_at, updated_at) \
         VALUES(?,?,?,?,'hand',1,?,?,?)",
        params_from_iter([
            sql_value(o.at("label")),
            sql_value(&json!(cad)),
            sql_value(&anchor),
            sql_value(o.at("amount_cents")),
            sql_value(&json!(days)),
            sql_value(&json!(stamp)),
            sql_value(&json!(stamp)),
        ]),
    )?;
    let id = hub.hub.last_insert_rowid();
    pay_row(hub, "SELECT * FROM pay_series WHERE id=?", rusqlite::types::Value::Integer(id))
}

pub fn add_pay_series(hub: &mut Hub, body: &Body) -> R<Value> {
    let view = hub.data()?;
    let key = str_field(body, "series_key", 200)?.unwrap_or_default();
    let stamp = super::now();
    let matched = str_field(body, "match_key", 200)?.unwrap_or_default();
    let row = if !matched.is_empty() && body.contains_key("picks") {
        let ids: Option<Vec<String>> = match body.get("picks") {
            Some(Value::Array(a)) if !a.is_empty() && a.len() <= 200 => a.iter().map(|x| x.as_str().map(String::from)).collect(),
            _ => None,
        };
        let Some(ids) = ids else {
            return api(400, "picks: the ids of the deposits that are pay");
        };
        let cadence = str_field(body, "cadence", 20)?;
        let pick = views::pick_paychecks(&view.d, &ids, cadence.as_deref())?;
        drop(view);
        let p = &pick["pick"];
        if p.is_null() || p["payers"].as_i64() != Some(1) {
            return api(400, "picks: deposits from one payer");
        }
        let o = &p["offer"];
        if o.is_null() {
            return api(400, format!("cadence: {}", rebuild::paysuggest::PICK_CADENCES.join(", ")));
        }
        if !is_str(o.at("merchant_key"), &matched) {
            return api(400, "match_key: the payer of the picks");
        }
        save_picks(hub, o, &stamp)?
    } else if !matched.is_empty() {
        let sug = views::pay_suggestions(&view.d, &hub.hub, false)?.into_iter().find(|p| is_str(p.at("merchant_key"), &matched));
        drop(view);
        let Some(sug) = sug else {
            return api(404, "no such paycheck to confirm");
        };
        let on = body.get("active").is_none_or(truthy);
        let skey = sug.s("series_key").to_string();
        if on {
            let mut pick = Map::new();
            pick.insert("category".into(), json!(rebuild::paysuggest::INCOME_CATEGORY));
            super::txn::patch_merchant(hub, &skey, &pick)?;
        }
        let cad = sug.s("cadence").split(':').next().unwrap_or("").to_string();
        hub.hub.execute(
            "INSERT INTO pay_series(label, cadence, amount_cents, source, active, series_key, created_at, updated_at) \
             VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_key) WHERE series_key IS NOT NULL DO UPDATE SET active=excluded.active, \
             updated_at=excluded.updated_at",
            params_from_iter([
                sql_value(sug.at("label")),
                sql_value(&json!(cad)),
                sql_value(sug.at("amount_cents")),
                sql_value(&json!("detected")),
                sql_value(&json!(on as i64)),
                sql_value(&json!(skey)),
                sql_value(&json!(stamp)),
                sql_value(&json!(stamp)),
            ]),
        )?;
        pay_row(hub, "SELECT * FROM pay_series WHERE series_key=?", rusqlite::types::Value::Text(skey))?
    } else if !key.is_empty() {
        let det = arr(&view.d["pay"]["series"]).iter().find(|p| is_str(p.at("key"), &key) && is_str(p.at("source"), "detected")).cloned();
        drop(view);
        let Some(det) = det else {
            return api(404, "no such deposit series");
        };
        let on = body.get("active").is_none_or(truthy);
        let Some(cad) = det.opt_s("cadence") else {
            return crash("AttributeError");
        };
        let cad = cad.split(':').next().unwrap_or("").to_string();
        hub.hub.execute(
            "INSERT INTO pay_series(label, cadence, amount_cents, source, active, series_key, created_at, updated_at) \
             VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_key) WHERE series_key IS NOT NULL DO UPDATE SET active=excluded.active, \
             updated_at=excluded.updated_at",
            params_from_iter([
                sql_value(det.at("label")),
                sql_value(&json!(cad)),
                sql_value(det.at("amount_cents")),
                sql_value(&json!("detected")),
                sql_value(&json!(on as i64)),
                sql_value(&json!(key)),
                sql_value(&json!(stamp)),
                sql_value(&json!(stamp)),
            ]),
        )?;
        pay_row(hub, "SELECT * FROM pay_series WHERE series_key=?", rusqlite::types::Value::Text(key))?
    } else {
        drop(view);
        let f = pay_fields(body, false)?;
        hub.hub.execute(
            "INSERT INTO pay_series(label, cadence, anchor_date, amount_cents, source, active, days, created_at, updated_at) \
             VALUES(?,?,?,?,'hand',1,?,?,?)",
            params_from_iter([
                sql_value(&f["label"]),
                sql_value(&f["cadence"]),
                sql_value(&f["anchor_date"]),
                sql_value(&f["amount_cents"]),
                sql_value(&f["days"]),
                sql_value(&json!(stamp)),
                sql_value(&json!(stamp)),
            ]),
        )?;
        let id = hub.hub.last_insert_rowid();
        pay_row(hub, "SELECT * FROM pay_series WHERE id=?", rusqlite::types::Value::Integer(id))?
    };
    hub.bump();
    with_needs_pay(hub, row)
}

pub fn patch_pay_series(hub: &mut Hub, pid: i64, body: &Body) -> R<Value> {
    let Some(row) = rows(&hub.hub, "SELECT * FROM pay_series WHERE id=?", [pid])?.into_iter().next() else {
        return api(404, "no such paycheck");
    };
    let f = pay_fields(body, true)?;
    if !is_str(row.at("source"), "hand") && f.keys().any(|k| k != "active") {
        return api(400, "a detected paycheck takes only active; its dates and amount come from the deposits (or a rule)");
    }
    if let Some(cad) = f.get("cadence").filter(|c| truthy(c)).and_then(Value::as_str)
        && !f.contains_key("anchor_date") && ANCHORED.contains(&cad) && !row.is("anchor_date") {
            return api(400, "anchor_date: one payday, YYYY-MM-DD");
        }
    if !f.is_empty() {
        let sets: Vec<String> = f.keys().map(|k| format!("{k}=?")).collect();
        let mut vals: Vec<rusqlite::types::Value> = f.values().map(sql_value).collect();
        vals.push(rusqlite::types::Value::Text(super::now()));
        vals.push(rusqlite::types::Value::Integer(pid));
        hub.hub.execute(&format!("UPDATE pay_series SET {}, updated_at=? WHERE id=?", sets.join(", ")), params_from_iter(vals))?;
        hub.bump();
    }
    let row = pay_row(hub, "SELECT * FROM pay_series WHERE id=?", rusqlite::types::Value::Integer(pid))?;
    with_needs_pay(hub, row)
}

pub fn set_planner_carry(hub: &mut Hub, body: &Body) -> R<Value> {
    let Some(Value::Bool(on)) = body.get("on") else {
        return api(400, "on must be true or false");
    };
    super::set_setting(hub, CARRY_SETTING, if *on { "1" } else { "0" })?;
    hub.bump();
    Ok(json!({"carry": on}))
}
