use std::fmt::Write as _;

use money_core::Cents;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, Params};
use serde_json::{Map, Value};

use crate::py;

pub type Obj = Map<String, Value>;

#[derive(Debug)]
pub enum Fail {
    Api(u16, String),
    Py(&'static str),
    Sql(rusqlite::Error),
}

impl From<rusqlite::Error> for Fail {
    fn from(e: rusqlite::Error) -> Fail {
        Fail::Sql(e)
    }
}

impl From<py::Err> for Fail {
    fn from(e: py::Err) -> Fail {
        Fail::Py(e.name())
    }
}

impl From<money_core::CentsOverflow> for Fail {
    fn from(_: money_core::CentsOverflow) -> Fail {
        Fail::Py("OverflowError")
    }
}

pub fn api<T>(status: u16, message: impl Into<String>) -> Result<T, Fail> {
    Err(Fail::Api(status, message.into()))
}

pub type R<T> = Result<T, Fail>;

pub fn cell(v: ValueRef<'_>) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => Value::from(i),
        ValueRef::Real(f) => serde_json::Number::from_f64(f).map_or(Value::Null, Value::Number),
        ValueRef::Text(t) => Value::String(String::from_utf8_lossy(t).into_owned()),
        ValueRef::Blob(b) => Value::String(String::from_utf8_lossy(b).into_owned()),
    }
}

pub fn rows<P: Params>(conn: &Connection, sql: &str, params: P) -> R<Vec<Obj>> {
    let mut st = conn.prepare_cached(sql)?;
    let names: Vec<String> = st.column_names().map(|s| s.to_string()).collect();
    let mut q = st.query(params)?;
    let mut out = vec![];
    while let Some(r) = q.next()? {
        let mut o = Obj::new();
        for (i, n) in names.iter().enumerate() {
            o.insert(n.clone(), cell(r.get_ref(i)?));
        }
        out.push(o);
    }
    Ok(out)
}

pub fn row<P: Params>(conn: &Connection, sql: &str, params: P) -> R<Option<Obj>> {
    Ok(rows(conn, sql, params)?.into_iter().next())
}

pub fn exists<P: Params>(conn: &Connection, sql: &str, params: P) -> R<bool> {
    let mut st = conn.prepare_cached(sql)?;
    Ok(st.query(params)?.next()?.is_some())
}

pub fn one_i64<P: Params>(conn: &Connection, sql: &str, params: P) -> R<i64> {
    Ok(conn.query_row(sql, params, |r| r.get::<_, i64>(0))?)
}

pub fn sql_value(v: &Value) -> rusqlite::types::Value {
    use rusqlite::types::Value as S;
    match v {
        Value::Null => S::Null,
        Value::Bool(b) => S::Integer(*b as i64),
        Value::Number(n) => n
            .as_i64()
            .map_or_else(|| S::Real(n.as_f64().unwrap_or(0.0)), S::Integer),
        Value::String(s) => S::Text(s.clone()),
        other => S::Text(other.to_string()),
    }
}

pub fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn num(v: &Value) -> Option<f64> {
    match v {
        Value::Bool(b) => Some(*b as i64 as f64),
        Value::Number(n) => n.as_f64(),
        _ => None,
    }
}

pub fn py_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| py_eq(p, q))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| py_eq(v, w)))
        }
        _ => match (num(a), num(b)) {
            (Some(p), Some(q)) => match (
                a.as_i64().or(a.as_bool().map(i64::from)),
                b.as_i64().or(b.as_bool().map(i64::from)),
            ) {
                (Some(i), Some(j)) => i == j,
                _ => p == q,
            },
            (None, None) => a == b,
            _ => false,
        },
    }
}

pub fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(*b as i64),
        Value::Number(n) => n.as_i64(),
        _ => None,
    }
}

pub fn s<'a>(o: &'a Obj, k: &str) -> Option<&'a str> {
    o.get(k).and_then(Value::as_str)
}

pub fn i(o: &Obj, k: &str) -> Option<i64> {
    o.get(k).and_then(Value::as_i64)
}

pub fn cents(o: &Obj, k: &str) -> Option<Cents> {
    i(o, k).map(Cents)
}

pub fn i0(o: &Obj, k: &str) -> i64 {
    i(o, k).unwrap_or(0)
}

pub fn loads(raw: Option<&str>) -> Option<Value> {
    let raw = raw.filter(|r| !r.is_empty())?;
    serde_json::from_str(raw).ok()
}

pub fn loads_obj(raw: Option<&str>) -> Obj {
    match loads(raw) {
        Some(Value::Object(o)) => o,
        _ => Obj::new(),
    }
}

pub fn lower(s: &str) -> String {
    s.to_lowercase()
}

pub fn letters(s: Option<&str>) -> String {
    lower(s.unwrap_or(""))
        .chars()
        .filter(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
        .collect()
}

pub fn now() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs() as i64);
    stamp_of(secs)
}

pub fn stamp_of(secs: i64) -> String {
    let day = money_core::Day::from_ordinal((secs.div_euclid(86400) + 719_163) as i32)
        .expect("clock in range");
    let t = secs.rem_euclid(86400);
    format!(
        "{}T{:02}:{:02}:{:02}+00:00",
        day.iso(),
        t / 3600,
        t / 60 % 60,
        t % 60
    )
}

pub fn epoch_of(s: &str) -> Option<(i64, bool)> {
    let (date, rest) = if s.len() > 10 {
        s.split_at(10)
    } else {
        (s, "")
    };
    let day = money_core::Day::parse_iso(date).ok()?;
    let mut secs = (day.ordinal() as i64 - 719_163) * 86400;
    if rest.is_empty() {
        return Some((secs, false));
    }
    let rest = rest.strip_prefix(['T', ' '])?;
    let (clock, tz) = match rest.find(['+', '-', 'Z']) {
        Some(p) => rest.split_at(p),
        None => (rest, ""),
    };
    let f: Vec<&str> = clock.split(':').collect();
    let n = |x: &str| {
        x.parse::<i64>()
            .ok()
            .filter(|_| x.len() == 2 && x.bytes().all(|b| b.is_ascii_digit()))
    };
    let (h, m, sec) = match f.as_slice() {
        [h, m] => (n(h)?, n(m)?, 0),
        [h, m, sec] => (n(h)?, n(m)?, n(sec)?),
        _ => return None,
    };
    if h > 23 || m > 59 || sec > 59 {
        return None;
    }
    secs += h * 3600 + m * 60 + sec;
    if tz.is_empty() {
        return Some((secs, false));
    }
    if tz == "Z" {
        return Some((secs, true));
    }
    let sign = if tz.starts_with('-') { -1 } else { 1 };
    let z: Vec<&str> = tz[1..].split(':').collect();
    let off = match z.as_slice() {
        [hh, mm] => n(hh)? * 3600 + n(mm)? * 60,
        _ => return None,
    };
    Some((secs - sign * off, true))
}

fn float_repr(f: f64) -> String {
    if f == 0.0 {
        return if f.is_sign_negative() {
            "-0.0".into()
        } else {
            "0.0".into()
        };
    }
    let e = format!("{:e}", f);
    let (mant, exp) = e.split_once('e').unwrap();
    let exp: i32 = exp.parse().unwrap();
    let (neg, mant) = mant.strip_prefix('-').map_or((false, mant), |m| (true, m));
    let digits: String = mant.chars().filter(|c| *c != '.').collect();
    let n = digits.len() as i32;
    let mut out = String::from(if neg { "-" } else { "" });
    if (-4..16).contains(&exp) {
        if exp >= n - 1 {
            out.push_str(&digits);
            out.push_str(&"0".repeat((exp - n + 1) as usize));
            out.push_str(".0");
        } else if exp >= 0 {
            out.push_str(&digits[..(exp + 1) as usize]);
            out.push('.');
            out.push_str(&digits[(exp + 1) as usize..]);
        } else {
            out.push_str("0.");
            out.push_str(&"0".repeat((-exp - 1) as usize));
            out.push_str(&digits);
        }
    } else {
        out.push_str(&digits[..1]);
        if n > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        let _ = write!(out, "e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.abs());
    }
    out
}

fn dump_str(out: &mut String, s: &str) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            _ => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    let _ = write!(out, "\\u{:04x}", u);
                }
            }
        }
    }
    out.push('"');
}

fn dump(out: &mut String, v: &Value, sort: bool) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => {
                let _ = write!(out, "{i}");
            }
            (_, Some(u)) => {
                let _ = write!(out, "{u}");
            }
            _ => out.push_str(&float_repr(n.as_f64().unwrap_or(0.0))),
        },
        Value::String(s) => dump_str(out, s),
        Value::Array(a) => {
            out.push('[');
            for (k, x) in a.iter().enumerate() {
                if k > 0 {
                    out.push_str(", ");
                }
                dump(out, x, sort);
            }
            out.push(']');
        }
        Value::Object(o) => {
            out.push('{');
            let mut keys: Vec<&String> = o.keys().collect();
            if sort {
                keys.sort();
            }
            for (k, key) in keys.into_iter().enumerate() {
                if k > 0 {
                    out.push_str(", ");
                }
                dump_str(out, key);
                out.push_str(": ");
                dump(out, &o[key.as_str()], sort);
            }
            out.push('}');
        }
    }
}

pub fn dumps(v: &Value) -> String {
    let mut out = String::new();
    dump(&mut out, v, false);
    out
}

pub fn dumps_sorted(v: &Value) -> String {
    let mut out = String::new();
    dump(&mut out, v, true);
    out
}

pub fn dumps_obj(o: &Obj) -> String {
    let mut out = String::new();
    dump(&mut out, &Value::Object(o.clone()), false);
    out
}

pub fn int_str(s: &str) -> Option<i128> {
    let t = py::strip(s);
    let (neg, body) = match t.strip_prefix('-') {
        Some(b) => (true, b),
        None => (false, t.strip_prefix('+').unwrap_or(t)),
    };
    if body.is_empty() || body.starts_with('_') || body.ends_with('_') || body.contains("__") {
        return None;
    }
    let mut v: i128 = 0;
    for c in body.chars() {
        if c == '_' {
            continue;
        }
        v = v.checked_mul(10)?.checked_add(py::decimal(c)? as i128)?;
    }
    Some(if neg { -v } else { v })
}

pub fn get_setting(conn: &Connection, key: &str) -> R<Option<String>> {
    Ok(row(conn, "SELECT value FROM settings WHERE key=?", [key])?
        .and_then(|r| s(&r, "value").map(String::from)))
}

pub fn set_setting(conn: &Connection, key: &str, value: &str) -> R<()> {
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [key, value],
    )?;
    Ok(())
}

pub fn head(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((b, _)) => &s[..b],
        None => s,
    }
}
