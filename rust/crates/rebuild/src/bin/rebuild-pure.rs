use money_core::Day;
use rebuild::{Error, Stores, bills, engine, entries, folders, taxonomy, tx};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use std::io::{BufRead, Write};
use std::path::Path;

#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

fn day(v: &Value) -> Result<Day, Error> {
    Day::parse_iso(v.as_str().ok_or(Error::Py("TypeError"))?).map_err(|_| Error::Py("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or(Error::Py("TypeError"))
}

fn cents(v: &Value) -> Result<money_core::Cents, Error> {
    v.as_i64().map(money_core::Cents).ok_or(Error::Py("TypeError"))
}

fn hub_data(store: &str, as_of: Day) -> Result<Value, Error> {
    let root = Path::new(store);
    let money = Connection::open_with_flags(root.join("money.sqlite"), OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let hub = Connection::open(root.join("hub").join("hub.sqlite"))?;
    hub.busy_timeout(std::time::Duration::from_secs(5))?;
    rebuild::rebuild_value(&Stores { money: &money, hub: &hub }, as_of, true)
}

fn hub_typed(store: &str, as_of: Day) -> Result<Value, Error> {
    let root = Path::new(store);
    let money = Connection::open_with_flags(root.join("money.sqlite"), OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let hub = Connection::open_with_flags(root.join("hub").join("hub.sqlite"), OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    match rebuild::rebuild_value(&Stores { money: &money, hub: &hub }, as_of, false) {
        Ok(v) => match serde_json::from_value::<hub_data::HubData>(v.clone()) {
            Ok(t) => Ok(json!(serde_json::to_value(&t).is_ok_and(|b| b == v))),
            Err(_) => Err(Error::Py("Contract")),
        },
        Err(e) => Err(e),
    }
}

fn call(fun: &str, a: &[Value]) -> Result<Value, Error> {
    let arg = |i: usize| a.get(i).unwrap_or(&Value::Null);
    Ok(match fun {
        "hub.data" => hub_data(text(arg(0))?, day(arg(1))?)?,
        "hub.typed" => hub_typed(text(arg(0))?, day(arg(1))?)?,
        "engine.clean_merchant" => json!(engine::clean_merchant(arg(0).as_str(), arg(1).as_str())),
        "engine.merchant_key" => json!(engine::merchant_key(arg(0).as_str(), arg(1).as_str())),
        "engine.builtin_category" => json!(engine::builtin_category(arg(0).as_str(), arg(1).as_str(), arg(2).as_bool().unwrap_or(false), engine::default_tax())),
        "engine.next_due" => json!(engine::next_due(arg(0).as_i64().ok_or(Error::Py("TypeError"))?, day(arg(1))?)?.iso()),
        "engine.step" => json!(engine::step(day(arg(0))?, text(arg(1))?)?.iso()),
        "engine.prior_business_day" => json!(engine::prior_business_day(day(arg(0))?)?.iso()),
        "engine.month_of" => json!(engine::month_of(text(arg(0))?)),
        "engine.prev_month" => json!(engine::prev_month(text(arg(0))?)?),
        "engine.next_month" => json!(engine::next_month(text(arg(0))?)?),
        "engine.days_in_month" => json!(engine::days_in_month(text(arg(0))?)?),
        "engine.parse_cadence" => match engine::parse_cadence(text(arg(0))?) {
            Some((name, days)) => json!([name, days.to_json()]),
            None => Value::Null,
        },
        "engine.detect_recurring" => json!(engine::detect_recurring(rebuild::py::arr(arg(0)), day(arg(1))?)?),
        "bills.parse_list" => json!(bills::parse_list(text(arg(0))?)?),
        "entries.parse" => entries::parse(text(arg(0))?, day(arg(1))?)?,
        "taxonomy.slug" => json!(taxonomy::slug(text(arg(0))?, arg(1).as_str())),
        "folders.slugify" => json!(folders::slugify(text(arg(0))?)),
        "folders.parse_period" => {
            let (a, b) = folders::parse_period(text(arg(0))?, day(arg(1))?)?;
            json!([a.iso(), b.iso()])
        }
        _ => return Err(Error::Py("KeyError")),
    })
}

fn main() {
    let stdin = std::io::stdin();
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    for line in stdin.lock().lines() {
        let req: Value = serde_json::from_str(&line.expect("stdin")).expect("json request");
        let args = req["args"].as_array().cloned().unwrap_or_default();
        let res = match call(req["fn"].as_str().unwrap_or(""), &args) {
            Ok(v) => json!({"ok": v}),
            Err(Error::Py(name)) => json!({"err": name}),
            Err(Error::Money(_)) => json!({"err": "OverflowError"}),
            Err(e) => json!({"err": format!("{e}")}),
        };
        writeln!(out, "{res}").expect("stdout");
        if req.get("flush").and_then(Value::as_bool).unwrap_or(false) {
            out.flush().expect("stdout");
        }
    }
}
