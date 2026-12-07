use money_core::{Day, DayError};
use serde_json::{Value, json};
use std::io::{BufRead, Write};

fn err(e: DayError) -> Value {
    json!({"err": match e { DayError::Value => "ValueError", DayError::Overflow => "OverflowError" }})
}

fn day(v: &Value) -> Result<Day, DayError> {
    Day::parse_iso(v.as_str().ok_or(DayError::Value)?)
}

fn call(fun: &str, a: &[Value]) -> Value {
    let r = match fun {
        "py.date_fromisoformat" => a[0].as_str().ok_or(DayError::Value).and_then(Day::parse_iso).map(|d| json!(d.iso())),
        "py.date_add_days" => day(&a[0]).and_then(|d| d.add_days(a[1].as_i64().unwrap_or(0))).map(|d| json!(d.iso())),
        "py.date_weekday" => day(&a[0]).map(|d| json!(d.weekday())),
        "py.date_toordinal" => day(&a[0]).map(|d| json!(d.ordinal())),
        _ => return json!({"err": "KeyError"}),
    };
    match r {
        Ok(v) => json!({"ok": v}),
        Err(e) => err(e),
    }
}

fn main() {
    let stdin = std::io::stdin();
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    for line in stdin.lock().lines() {
        let req: Value = serde_json::from_str(&line.expect("stdin")).expect("json request");
        let args = req["args"].as_array().cloned().unwrap_or_default();
        writeln!(out, "{}", call(req["fn"].as_str().unwrap_or(""), &args)).expect("stdout");
        if req.get("flush").and_then(Value::as_bool).unwrap_or(false) {
            out.flush().expect("stdout");
        }
    }
}
