
pub mod app;
pub mod classify;
pub mod clock;
pub mod fixture;
pub mod hub;
pub mod notify;
pub mod notifier;
pub mod proc;
pub mod pyrandom;
pub mod statements;
pub mod syncer;
pub mod trialpush;
pub mod webpush;

use serde_json::{Map, Value};

pub static TERM: std::sync::atomic::AtomicI32 = std::sync::atomic::AtomicI32::new(0);

#[derive(Debug)]
pub struct PyErr(pub &'static str, pub String);

impl std::fmt::Display for PyErr {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.0 == "SystemExit" { f.write_str(&self.1) } else { write!(f, "{}: {}", self.0, self.1) }
    }
}

impl From<rusqlite::Error> for PyErr {
    fn from(e: rusqlite::Error) -> PyErr {
        let class = match e.sqlite_error_code() {
            Some(rusqlite::ErrorCode::ConstraintViolation) => "IntegrityError",
            _ => "OperationalError",
        };
        PyErr(class, e.to_string())
    }
}

impl From<rebuild::Error> for PyErr {
    fn from(e: rebuild::Error) -> PyErr {
        match e {
            rebuild::Error::Store(e) => e.into(),
            rebuild::Error::Money(_) => PyErr("OverflowError", "cents out of range".into()),
            rebuild::Error::Py(name) => PyErr(name, String::new()),
            rebuild::Error::Contract(e) => PyErr("TypeError", e.to_string()),
        }
    }
}

impl From<String> for PyErr {
    fn from(msg: String) -> PyErr {
        PyErr("SystemExit", msg)
    }
}

pub fn obj(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => unreachable!("an object literal"),
    }
}

pub fn usage(cmd: &str, msg: &str) -> i32 {
    eprintln!("usage: plainbook {cmd} ...\nplainbook {cmd}: error: {msg}");
    2
}
