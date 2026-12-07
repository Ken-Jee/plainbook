use super::args::Ns;
use super::py::{dollars, dumps};
use super::{Run, Stop, on, s};
use hub_store::config::Config;
use money_core::Day;
use rusqlite::Connection;
use serde_json::{Value, json};
use views::py::{Get, fstr};
use views::tax::Taxonomy;

fn add(conn: &Connection, text: &str, today: Day, tax: &Taxonomy, source: &str, reference: Option<&str>) -> Result<Result<Value, String>, Stop> {
    Ok(crate::writes::plan::entries_add(conn, text, today, tax, source, reference, &hub_store::hubdb::now())?)
}

pub fn entry_add(cfg: &Config, a: &Ns) -> Run {
    let json_out = on(a, "json");
    let say = |v: Value, text: String| println!("{}", if json_out { dumps(&v) } else { text });
    let day = match s(a, "today").filter(|t| !t.is_empty()) {
        Some(t) => Day::parse_iso(t).ok(),
        None => match std::env::var("MONEYHUB_TODAY").ok().filter(|t| !t.is_empty()) {
            Some(t) => Day::parse_iso(&t).ok(),
            None => Some(super::today()?),
        },
    };
    let Some(today) = day else {
        say(json!({"ok": false, "error": "bad --today"}), "STOP: bad --today".into());
        return Ok(1);
    };
    let conn = match super::receipts::open_store(&cfg.hub_db())? {
        Ok(c) => c,
        Err(msg) => {
            say(json!({"ok": false, "error": msg}), format!("STOP: {msg}"));
            return Ok(1);
        }
    };
    let tax = Taxonomy::load(&conn)?;
    let row = match add(&conn, s(a, "text").unwrap_or(""), today, &tax, s(a, "source").unwrap_or("cli"), s(a, "ref"))? {
        Ok(r) => r,
        Err(why) => {
            say(json!({"ok": false, "not_an_entry": why}), format!("not an entry: {why}"));
            return Ok(2);
        }
    };
    let cat = fstr(row.at("category"));
    let out = json!({"ok": true, "id": row.at("id"), "date": row.at("date"), "amount_cents": row.at("amount_cents"), "note": row.at("note"),
        "category": row.at("category"), "category_label": tax.label(&cat), "suggested": row.at("cat_state").as_str() != Some("user"),
        "duplicate": row.at("duplicate")});
    let text = format!("entry {}: {} {} {}", fstr(out.at("id")), fstr(out.at("date")), dollars(out.i("amount_cents")), tax.label(&cat));
    say(out, text);
    Ok(0)
}
