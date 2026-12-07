use super::args::Ns;
use super::py::{bind, dumps, repr_str};
use super::{Run, Stop, on, s};
use crate::hub::Hub;
use hub_store::config::Config;
use hub_store::hubdb::{get_setting, now, set_setting};
use rusqlite::{Connection, params, params_from_iter};
use serde_json::{Map, Value, json};
use std::path::{Component, Path};
use views::db::rows;
use views::py::{Get, fstr, opt_str};

pub(crate) fn py_path(p: &Path) -> String {
    let mut out = String::new();
    for c in p.components() {
        match c {
            Component::RootDir => out.push('/'),
            Component::CurDir => {}
            other => {
                if !out.is_empty() && !out.ends_with('/') {
                    out.push('/');
                }
                out.push_str(&other.as_os_str().to_string_lossy());
            }
        }
    }
    if out.is_empty() { ".".into() } else { out }
}

pub(crate) fn read_text(p: &Path) -> Result<String, Stop> {
    let raw = std::fs::read(p).map_err(|e| Stop(io_error(&e, p)))?;
    let text = String::from_utf8(raw).map_err(|_| Stop("UnicodeDecodeError: 'utf-8' codec can't decode the file".into()))?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

pub(crate) fn io_error(e: &std::io::Error, p: &Path) -> String {
    let name = crate::writes::io_class(e);
    let msg = e.to_string();
    let msg = msg.split(" (os error").next().unwrap_or(&msg).to_string();
    format!("{name}: [Errno {}] {msg}: {}", e.raw_os_error().unwrap_or(0), repr_str(&py_path(p)))
}

fn money_ro(p: &Path) -> Result<Connection, Stop> {
    hub_store::source::connect_ro(p).map_err(|_| Stop("sqlite3.OperationalError: unable to open database file".into()))
}

fn accounts_count(money: &Connection) -> Result<usize, Stop> {
    let mask = if rebuild::store::has_col(money, "accounts", "mask")? { "a.mask" } else { "NULL AS mask" };
    let sql = format!(
        "SELECT a.account_id, a.item_id, i.institution_id, a.name, a.official_name, a.type, a.subtype, a.updated_at, {mask}, \
         b.current_cents, b.available_cents, b.limit_cents, b.currency, b.fetched_at FROM accounts a \
         LEFT JOIN items i ON i.item_id = a.item_id LEFT JOIN balances b ON b.account_id = a.account_id \
         AND b.fetched_at = (SELECT MAX(fetched_at) FROM balances WHERE account_id = a.account_id) ORDER BY a.type, a.subtype, a.name"
    );
    Ok(rows(money, &sql, [])?.len())
}

pub fn check(cfg: &Config) -> Run {
    let money = money_ro(&cfg.money_db)?;
    rows(&money, "SELECT institution_name, last_sync_at, last_sync_ok, last_error_code, item_error_code, bank_last_success \
                  FROM items ORDER BY last_sync_at DESC LIMIT 1", [])?;
    let last_ok = money.query_row("SELECT MAX(finished_at) FROM sync_runs WHERE ok=1", [], |r| Ok(views::db::value(r.get_ref(0)?)))?;
    let n: i64 = money.query_row("SELECT COUNT(*) FROM transactions", [], |r| r.get(0))?;
    let accounts = accounts_count(&money)?;
    println!("money: {} transactions={n} accounts={accounts} last_ok={}", py_path(&cfg.money_db), fstr(&last_ok));
    println!("hub store: {}", py_path(&cfg.hub_db()));
    Ok(0)
}

pub fn bills_import(hub: &mut Hub, a: &Ns) -> Run {
    let text = read_text(Path::new(s(a, "file").unwrap_or("")))?;
    let list = rebuild::bills::parse_list(&text)?;
    let mut n = 0;
    for r in &list {
        if exists(&hub.hub, "SELECT 1 FROM bills WHERE label=? AND source='list'", [r.s("label")])? {
            continue;
        }
        let mut body = r.as_object().cloned().unwrap_or_default();
        body.insert("source".into(), json!("list"));
        crate::writes::bills::add_bill(hub, &body)?;
        n += 1;
    }
    println!("bills imported: {n} new of {} lines", list.len());
    Ok(0)
}

pub fn paydays(hub: &mut Hub, a: &Ns) -> Run {
    let anchor = s(a, "anchor").unwrap_or("");
    if money_core::Day::parse_iso(anchor).is_err() {
        return Err(Stop(format!("ValueError: {}", super::py::iso_error(anchor))));
    }
    let v = json!({"cadence": s(a, "cadence"), "anchor": anchor, "source": "calendar"});
    set_setting(&hub.hub, "paydays", &dumps(&v))?;
    println!("paydays recorded");
    Ok(0)
}

const COST_SETTING: &str = "plaid.cost";
const TRIAL_ITEMS: i64 = 10;

fn recorded_plan(conn: &Connection) -> Result<Option<Map<String, Value>>, Stop> {
    let Some(raw) = get_setting(conn, COST_SETTING)?.filter(|r| !r.is_empty()) else { return Ok(None) };
    let Ok(Value::Object(rec)) = serde_json::from_str::<Value>(&raw) else { return Ok(None) };
    if !matches!(rec.s("plaid_plan"), "trial" | "paid") || !rec.at("recorded_at").is_string() {
        return Ok(None);
    }
    match rec.at("production_items_used").as_i64() {
        Some(u) if (0..=1000).contains(&u) => Ok(Some(rec)),
        _ => Ok(None),
    }
}

fn add_bank(hub: &Hub) -> Result<(bool, bool, String), Stop> {
    let Some(rec) = recorded_plan(&hub.hub)? else {
        return Ok((false, false, "Cost not confirmed yet: your Plaid plan and how many bank connections it has used are not recorded, so Add a \
                                   bank stays off. Adding accounts at a bank you already connected is free.".into()));
    };
    let envs = rows(&hub.money.conn, "SELECT env FROM items ORDER BY institution_name, item_id", [])?;
    let store_items = envs.iter().filter(|r| r.at("env").as_str() == Some("production")).count() as i64;
    let added: i64 = hub.hub.query_row(
        "SELECT count(*) FROM link_requests WHERE mode='add_bank' AND state='done' AND requested_at > ?",
        [rec.s("recorded_at")],
        |r| r.get(0),
    )?;
    let used = (rec.i("production_items_used") + added).max(store_items);
    Ok(match rec.s("plaid_plan") {
        "trial" if used < TRIAL_ITEMS => (true, true, format!(
            "Free on your Plaid Trial plan; uses 1 of {TRIAL_ITEMS} bank connections ({used} used; lifetime, removing one \
             does not free a slot). After that, Plaid's paid plan bills each bank monthly at a price shown only in the Plaid dashboard.")),
        "trial" => (true, false, format!(
            "All {TRIAL_ITEMS} Trial connections are used: a new bank needs Plaid's paid plan, billed monthly per bank \
             at a price shown only in the Plaid dashboard. That is your decision, outside this app.")),
        _ => (true, true, "Plaid bills each bank connection monthly on your paid plan, at the price shown in your Plaid dashboard. \
                           This adds one more.".into()),
    })
}

pub fn plaid_cost(hub: &mut Hub, a: &Ns) -> Run {
    if let Some(plan) = s(a, "plan") {
        let used = a.get("items_used").and_then(|v| v.int());
        let Some(used) = used.filter(|u| (0..=1000).contains(u)) else {
            println!("STOP: --items-used N is required: the lifetime Production Items your Plaid dashboard shows");
            return Ok(1);
        };
        let v = json!({"plaid_plan": plan, "production_items_used": used as i64, "recorded_at": now()});
        set_setting(&hub.hub, COST_SETTING, &dumps(&v))?;
    } else if on(a, "clear") {
        hub.hub.execute("DELETE FROM settings WHERE key=?", [COST_SETTING])?;
    }
    let (confirmed, available, text) = add_bank(hub)?;
    let rec = if confirmed {
        format!("recorded {}", recorded_plan(&hub.hub)?.map_or("null".into(), |r| dumps(&Value::Object(r))))
    } else {
        "not confirmed".into()
    };
    println!("plaid cost: {rec}; Add a bank {}: {text}", if available { "on" } else { "off" });
    Ok(0)
}

fn rows_json(conn: &Connection, sql: &str) -> Result<Value, Stop> {
    Ok(Value::Array(rows(conn, sql, [])?.into_iter().map(Value::Object).collect()))
}

pub fn export_staged(hub: &mut Hub, a: &Ns) -> Run {
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    let out = Path::new(s(a, "dir").unwrap_or(""));
    std::fs::DirBuilder::new().recursive(true).mode(0o700).create(out).map_err(|e| Stop(io_error(&e, out)))?;
    let mut settings = Map::new();
    for k in ["credit.loan_pattern", "credit.filing_month"] {
        if let Some(v) = get_setting(&hub.hub, k)?.filter(|v| !v.is_empty()) {
            settings.insert(k.into(), Value::String(v));
        }
    }
    let payload = json!({
        "taxonomy": rows_json(&hub.hub, "SELECT * FROM taxonomy WHERE source != 'default'")?,
        "merchants": rows_json(&hub.hub, "SELECT * FROM merchants")?,
        "bills": rows_json(&hub.hub, "SELECT * FROM bills")?,
        "paydays": opt_str(get_setting(&hub.hub, "paydays")?.as_deref()),
        "settings": settings,
    });
    let p = out.join("staged.json");
    std::fs::write(&p, dumps(&payload)).map_err(|e| Stop(io_error(&e, &p)))?;
    std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o600))?;
    let n = |k: &str| payload[k].as_array().map_or(0, Vec::len);
    let paydays = payload["paydays"].as_str().is_some_and(|s| !s.is_empty());
    println!("staged: {} taxonomy nodes, {} merchants, {} bills, paydays={}", n("taxonomy"), n("merchants"), n("bills"),
        if paydays { "yes" } else { "no" });
    Ok(0)
}

fn items<'v>(payload: &'v Value, k: &str) -> Result<Vec<&'v Map<String, Value>>, Stop> {
    match payload.get(k) {
        None => Ok(vec![]),
        Some(v) if !views::py::truthy(v) => Ok(vec![]),
        Some(Value::Array(xs)) => xs.iter().map(|x| x.as_object().ok_or_else(|| Stop("TypeError".into()))).collect(),
        Some(_) => Err(Stop("TypeError".into())),
    }
}

fn need<'v>(m: &'v Map<String, Value>, k: &str) -> Result<&'v Value, Stop> {
    m.get(k).ok_or_else(|| Stop(format!("KeyError: {}", repr_str(k))))
}

fn binds(m: &Map<String, Value>, keys: &[&str]) -> Result<Vec<rusqlite::types::Value>, Stop> {
    keys.iter().map(|k| need(m, k).and_then(bind)).collect()
}

fn py_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => match (x.as_i64(), y.as_i64()) {
            (Some(i), Some(j)) => i == j,
            _ => x.as_f64() == y.as_f64(),
        },
        (Value::Number(x), Value::Bool(y)) | (Value::Bool(y), Value::Number(x)) => x.as_f64() == Some(*y as i64 as f64),
        _ => a == b,
    }
}

fn exists(conn: &Connection, sql: &str, p: impl rusqlite::Params) -> Result<bool, Stop> {
    let mut st = conn.prepare(sql)?;
    Ok(st.query(p)?.next()?.is_some())
}

pub fn import_staged(hub: &mut Hub, a: &Ns) -> Run {
    let p = Path::new(s(a, "dir").unwrap_or("")).join("staged.json");
    let payload: Value =
        serde_json::from_str(&read_text(&p)?).map_err(|e| Stop(format!("json.decoder.JSONDecodeError: {e}")))?;
    if !payload.is_object() {
        return Err(Stop("AttributeError: 'list' object has no attribute 'get'".into()));
    }
    let conn = &hub.hub;
    let (mut nt, mut nm, mut nb, mut nu, mut ns) = (0, 0, 0, 0, 0);
    for t in items(&payload, "taxonomy")? {
        if !exists(conn, "SELECT 1 FROM taxonomy WHERE id=?", [bind(need(t, "id")?)?])? {
            let v = binds(t, &["id", "parent_id", "label", "role", "sort", "archived", "merged_into", "source", "created_at", "updated_at"])?;
            conn.execute("INSERT INTO taxonomy(id, parent_id, label, role, sort, archived, merged_into, source, created_at, updated_at) \
                          VALUES(?,?,?,?,?,?,?,?,?,?)", params_from_iter(v))?;
            nt += 1;
        }
    }
    for m in items(&payload, "merchants")? {
        let cur = rows(conn, "SELECT source, category FROM merchants WHERE merchant_key=?", [bind(need(m, "merchant_key")?)?])?;
        if let Some(c) = cur.first()
            && c.is("category") && (c.at("source").is_null() || c.at("source").as_str() == Some("user")) {
                continue;
            }
        let v = binds(m, &["merchant_key", "label", "category", "updated_at", "confidence", "source", "what", "reason", "confirmed", "kind"])?;
        conn.execute(
            "INSERT INTO merchants(merchant_key, label, category, updated_at, confidence, source, what, reason, confirmed, kind) VALUES(?,?,?,?,?,?,?,?,?,?) \
             ON CONFLICT(merchant_key) DO UPDATE SET category=excluded.category, confidence=excluded.confidence, source=excluded.source, what=excluded.what, \
             reason=excluded.reason, confirmed=excluded.confirmed, kind=excluded.kind, updated_at=excluded.updated_at, label=COALESCE(merchants.label, excluded.label)",
            params_from_iter(v),
        )?;
        nm += 1;
    }
    for b in items(&payload, "bills")? {
        let key = [bind(need(b, "label")?)?, bind(need(b, "source")?)?];
        if !exists(conn, "SELECT 1 FROM bills WHERE label=? AND source=?", params_from_iter(key))? {
            let v = binds(b, &["label", "due_day", "amount_cents", "variable", "series_key", "category", "paid_from", "source", "note", "active",
                "created_at", "updated_at"])?;
            conn.execute("INSERT INTO bills(label, due_day, amount_cents, variable, series_key, category, paid_from, source, note, active, created_at, updated_at) \
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", params_from_iter(v))?;
            nb += 1;
        }
    }
    const ALLOWED: [&str; 4] = ["series_key", "category", "paid_from", "note"];
    for u in items(&payload, "bill_updates")? {
        let cur = rows(conn, "SELECT * FROM bills WHERE id=?", [bind(u.at("id"))?])?;
        let sets: Vec<(&String, &Value)> = match u.get("set") {
            Some(Value::Object(m)) => m.iter().filter(|(k, _)| ALLOWED.contains(&k.as_str())).collect(),
            Some(v) if views::py::truthy(v) => return Err(Stop("AttributeError: object has no attribute 'items'".into())),
            _ => vec![],
        };
        let Some(cur) = cur.first() else {
            ns += 1;
            continue;
        };
        if !py_eq(cur.at("label"), u.at("label")) || !py_eq(cur.at("updated_at"), u.at("expect_updated_at")) || sets.is_empty() {
            ns += 1;
            continue;
        }
        if let Some((_, c)) = sets.iter().find(|(k, _)| k.as_str() == "category")
            && !c.as_str().is_some_and(|c| views::tax::Taxonomy::load(conn).is_ok_and(|t| t.has(c))) {
                ns += 1;
                continue;
            }
        let cols: Vec<String> = sets.iter().map(|(k, _)| format!("{k}=?")).collect();
        let mut v: Vec<rusqlite::types::Value> = sets.iter().map(|(_, x)| bind(x)).collect::<Result<_, _>>()?;
        v.push(rusqlite::types::Value::Text(now()));
        v.push(bind(need(u, "id")?)?);
        conn.execute(&format!("UPDATE bills SET {}, updated_at=? WHERE id=?", cols.join(", ")), params_from_iter(v))?;
        nu += 1;
    }
    let setting_unset = |k: &str| -> Result<bool, Stop> { Ok(!get_setting(conn, k)?.is_some_and(|v| !v.is_empty())) };
    let put = |k: &str, v: &Value| -> Result<(), Stop> {
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            params![k, bind(v)?],
        )?;
        Ok(())
    };
    if payload.get("paydays").is_some_and(views::py::truthy) && setting_unset("paydays")? {
        put("paydays", &payload["paydays"])?;
    }
    match payload.get("settings") {
        Some(Value::Object(m)) => {
            for (k, v) in m {
                if k == "plaid.cost" {
                    continue;
                }
                if setting_unset(k)? {
                    put(k, v)?;
                }
            }
        }
        Some(v) if views::py::truthy(v) => return Err(Stop("AttributeError: object has no attribute 'items'".into())),
        _ => {}
    }
    println!("imported: {{'taxonomy': {nt}, 'merchants': {nm}, 'bills': {nb}, 'bill_updates': {nu}, 'bill_updates_skipped': {ns}}}");
    Ok(0)
}
