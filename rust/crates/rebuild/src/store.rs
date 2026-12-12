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
    let mut template = Obj::with_capacity(names.len() + then.len() + 4);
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
