use crate::Error;
use crate::py::Obj;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, Params};
use serde_json::Value;

pub fn rows<P: Params>(conn: &Connection, sql: &str, params: P) -> Result<Vec<Value>, Error> {
    rows_then(conn, sql, params, &[])
}

pub fn rows_then<P: Params>(conn: &Connection, sql: &str, params: P, then: &[&str]) -> Result<Vec<Value>, Error> {
    let mut st = conn.prepare_cached(sql)?;
    let names: Vec<String> = st.column_names().into_iter().map(str::to_string).collect();
    // Every row is a copy of this: one more field than fits doubles the size of them all.
    let mut template = Obj::with_capacity(names.len() + then.len());
    for n in &names {
        template.insert(n.clone(), Value::Null);
    }
    let unique = template.len() == names.len() && then.iter().all(|k| !template.contains_key(*k));
    for k in then {
        template.insert(k.to_string(), Value::Null);
    }
    let mut q = st.query(params)?;
    let mut out = Vec::new();
    while let Some(r) = q.next()? {
        let o = if unique {
            let mut o = template.clone();
            for (i, v) in o.values_mut().take(names.len()).enumerate() {
                *v = cell(r.get_ref(i)?);
            }
            o
        } else {
            let mut o = Obj::with_capacity(names.len());
            for (i, n) in names.iter().enumerate() {
                o.insert(n.clone(), cell(r.get_ref(i)?));
            }
            o
        };
        out.push(Value::Object(o));
    }
    Ok(out)
}

fn text(b: &[u8]) -> String {
    match std::str::from_utf8(b) {
        Ok(s) => s.to_owned(),
        Err(_) => String::from_utf8_lossy(b).into_owned(),
    }
}

pub fn cell(v: ValueRef) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => Value::from(i),
        ValueRef::Real(f) => serde_json::Number::from_f64(f).map_or(Value::Null, Value::Number),
        ValueRef::Text(t) => Value::String(text(t)),
        ValueRef::Blob(b) => Value::String(text(b)),
    }
}

/// Before the next sync or file import a read-only bank may still have the old schema.
pub fn balance_order(conn: &Connection) -> rusqlite::Result<&'static str> {
    let columns = conn.prepare("SELECT * FROM balances LIMIT 0")?;
    Ok(if columns.column_names().any(|c| c == "observed_at") {
        "observed_at DESC, fetched_at DESC"
    } else {
        "fetched_at DESC"
    })
}

/// The largest amount or balance shown: $100 billion. Bigger ones are bank or file mistakes, and
/// adding them up would overflow every total.
pub const MAX_CENTS: i64 = 10_000_000_000_000;

/// Transactions with a real date and a believable amount. One bad row must not stop every page, so
/// readers leave the others out and `unusable` counts them.
pub const USABLE: &str = "(amount_cents BETWEEN -10000000000000 AND 10000000000000 AND date>='1900-01-01' AND date(date) IS date)";

pub fn unusable(conn: &Connection) -> rusqlite::Result<i64> {
    conn.query_row(&format!("SELECT count(*) FROM transactions WHERE NOT {USABLE}"), [], |r| r.get(0))
}

/// Blanks a balance too large to add up; the account then shows its balance as unavailable.
pub fn blank_huge(account: &mut Obj) {
    let huge = |v: &Value| v.as_i64().is_some_and(|c| c.unsigned_abs() > MAX_CENTS as u64);
    for key in ["current_cents", "available_cents", "limit_cents"] {
        if account.get(key).is_some_and(huge) {
            account.insert(key.into(), Value::Null);
        }
    }
}

pub fn has_col(conn: &Connection, table: &str, col: &str) -> Result<bool, Error> {
    let st = conn.prepare_cached(&format!("SELECT * FROM {table} LIMIT 0"))?;
    Ok(st.column_names().any(|c| c == col))
}

pub fn setting(conn: &Connection, key: &str) -> Result<Option<String>, Error> {
    let mut st = conn.prepare_cached("SELECT value FROM settings WHERE key=?")?;
    let mut q = st.query([key])?;
    Ok(match q.next()? {
        Some(r) => match r.get_ref(0)? {
            ValueRef::Text(t) => Some(String::from_utf8_lossy(t).into_owned()),
            ValueRef::Null => None,
            other => Some(match cell(other) { Value::String(s) => s, v => v.to_string() }),
        },
        None => None,
    })
}

pub fn setting_json(conn: &Connection, key: &str) -> Result<Value, Error> {
    Ok(match setting(conn, key)? {
        Some(raw) if !raw.is_empty() => serde_json::from_str(&raw).unwrap_or(Value::Null),
        _ => Value::Null,
    })
}
