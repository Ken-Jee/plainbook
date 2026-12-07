use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags, Params};
use serde_json::{Map, Number, Value};
use std::path::Path;

pub type Row = Map<String, Value>;

pub fn open_ro(path: &Path) -> rusqlite::Result<Connection> {
    Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX)
}

pub fn open_rw(path: &Path) -> rusqlite::Result<Connection> {
    let c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
    c.busy_timeout(std::time::Duration::from_secs(5))?;
    Ok(c)
}

pub fn value(v: ValueRef) -> Value {
    match v {
        ValueRef::Null | ValueRef::Blob(_) => Value::Null,
        ValueRef::Integer(i) => Value::from(i),
        ValueRef::Real(f) => Number::from_f64(f).map(Value::Number).unwrap_or(Value::Null),
        ValueRef::Text(t) => Value::String(String::from_utf8_lossy(t).into_owned()),
    }
}

pub fn rows<P: Params>(conn: &Connection, sql: &str, args: P) -> rusqlite::Result<Vec<Row>> {
    let mut st = conn.prepare_cached(sql)?;
    let cols: Vec<String> = st.column_names().map(|s| s.to_string()).collect();
    let mut q = st.query(args)?;
    let mut out = Vec::new();
    while let Some(r) = q.next()? {
        let mut m = Map::new();
        for (i, c) in cols.iter().enumerate() {
            m.insert(c.clone(), value(r.get_ref(i)?));
        }
        out.push(m);
    }
    Ok(out)
}

pub fn get_setting(conn: &Connection, key: &str) -> rusqlite::Result<Option<String>> {
    let mut st = conn.prepare_cached("SELECT value FROM settings WHERE key=?")?;
    let mut q = st.query([key])?;
    Ok(match q.next()? {
        Some(r) => match r.get_ref(0)? {
            ValueRef::Text(t) => Some(String::from_utf8_lossy(t).into_owned()),
            ValueRef::Null => None,
            other => Some(match value(other) {
                Value::Number(n) => n.to_string(),
                _ => String::new(),
            }),
        },
        None => None,
    })
}

pub fn loads(raw: Option<&str>) -> Option<Value> {
    raw.filter(|s| !s.is_empty()).and_then(|s| serde_json::from_str(s).ok())
}

pub fn has_view(conn: &Connection, name: &str) -> bool {
    conn.query_row("SELECT 1 FROM sqlite_master WHERE type='view' AND name=?", [name], |_| Ok(())).is_ok()
}

pub fn sql_value(v: &Value) -> rusqlite::types::Value {
    use rusqlite::types::Value as S;
    match v {
        Value::Number(n) => n.as_i64().map(S::Integer).unwrap_or_else(|| S::Real(n.as_f64().unwrap_or(0.0))),
        Value::String(s) => S::Text(s.clone()),
        Value::Bool(b) => S::Integer(*b as i64),
        _ => S::Null,
    }
}

pub fn has_table(conn: &Connection, name: &str) -> rusqlite::Result<bool> {
    conn.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)", [name], |r| r.get(0))
}
