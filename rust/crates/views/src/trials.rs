use crate::db::{self, Row};
use crate::py::{truthy, Get};
use crate::{Ctx, Res};
use money_core::{Cents, Day};
use serde_json::{json, Value};

const BANNER_DAYS: i64 = 7;
const KEYED_CADENCES: &[&str] = &["weekly", "biweekly", "monthly", "quarterly", "yearly"];
const DAYS: [&str; 7] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

pub fn cadence_of<G: Get + ?Sized>(b: &G) -> &str {
    let c = b.s("cadence");
    if KEYED_CADENCES.contains(&c) { c } else { "monthly" }
}

fn day(v: &Value) -> Option<Day> {
    if !truthy(v) {
        return None;
    }
    let s = match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    };
    let head: String = s.chars().take(10).collect();
    Day::parse_iso(&head).ok()
}

pub fn fmt_day(d: Day) -> String {
    let (_, m, dd) = d.ymd();
    format!("{}, {} {}", DAYS[d.weekday() as usize], MONTHS[m as usize - 1], dd)
}

pub fn money(cents: i64) -> String {
    let (q, r) = Cents(cents).div_floor(100).expect("cents");
    let neg = q < 0;
    format!("${}{}.{:02}", if neg { "-" } else { "" }, crate::engine::group(q.unsigned_abs()), r)
}

pub fn phase(row: &Row, today: Day) -> Option<&'static str> {
    let ends = day(row.at("trial_ends_on"));
    let active = row.get("active").is_none_or(truthy);
    if row.s("trial_state") != "confirmed" || row.s("state") != "confirmed" || !active {
        return None;
    }
    let left = ends?.days_since(today);
    if left <= 0 {
        Some("converted")
    } else if left <= BANNER_DAYS {
        Some("upcoming")
    } else {
        None
    }
}

pub fn view(row: &Row, today: Day) -> Value {
    let label = row.at("label");
    let Some(ends) = day(row.at("trial_ends_on")) else {
        return json!({"id": row.at("id"), "label": label, "trial_state": row.at("trial_state"), "trial_ends_on": null, "phase": null});
    };
    let ph = phase(row, today);
    let amt = row.at("amount_cents");
    let label_s = label.as_str().unwrap_or("");
    let left = ends.days_since(today);
    let (eyebrow, line, hint) = if ph == Some("converted") {
        (
            format!("FREE TRIAL ENDED {}", fmt_day(ends).to_uppercase()),
            if truthy(amt) { format!("{label_s} now charges {}", money(amt.as_i64().unwrap_or(0))) } else { format!("{label_s} is now paid") },
            "Cancelled it? Tell the app. Keeping it makes it a normal subscription.",
        )
    } else {
        (
            format!("FREE TRIAL ENDS {}", fmt_day(ends).to_uppercase()),
            if truthy(amt) { format!("{label_s} will charge {}", money(amt.as_i64().unwrap_or(0))) } else { format!("{label_s} starts charging") },
            "Cancel before then if you don't want it.",
        )
    };
    let note = if left > 0 { format!("Free trial ends {}", fmt_day(ends)) } else { format!("Free trial ended {}", fmt_day(ends)) };
    let actions = if row.s("trial_state") == "confirmed" { json!(["cancelled", "keep"]) } else { json!([]) };
    json!({"id": row.at("id"), "label": label, "trial_state": row.at("trial_state"), "trial_ends_on": ends.iso(), "days_left": left,
           "amount_cents": amt, "cadence": cadence_of(row), "phase": ph, "eyebrow": eyebrow, "line": line, "hint": hint,
           "note": note, "actions": actions, "basis": row.at("basis")})
}

pub fn banner(rows: &[Row], today: Day) -> Vec<Value> {
    let mut items: Vec<Value> = rows.iter().filter(|r| phase(r, today).is_some()).map(|r| view(r, today)).collect();
    items.sort_by(|a, b| {
        let k = |v: &Value| (v.s("phase") != "converted", v.s("trial_ends_on").to_string(), v.i("id"));
        k(a).cmp(&k(b))
    });
    items
}

pub fn trial_rows(ctx: &Ctx) -> Result<Vec<Row>, crate::Fail> {
    Ok(db::rows(ctx.hub, "SELECT * FROM bills WHERE trial_state IS NOT NULL AND active=1 ORDER BY trial_ends_on, id", [])?)
}

pub fn trials(ctx: &Ctx) -> Res {
    let today = ctx.today;
    let rows = trial_rows(ctx)?;
    let known: Vec<Value> = rows
        .iter()
        .filter(|r| r.s("state") == "confirmed" && r.at("trial_state").as_str() != Some("suggested"))
        .map(|r| view(r, today))
        .collect();
    Ok(json!({"banner": banner(&rows, today), "trials": known,
              "suggested_count": rows.iter().filter(|r| r.s("state") == "suggested" && r.s("trial_state") == "suggested").count(),
              "undo": rows.iter().filter(|r| r.is("trial_undo")).map(|r| r.at("id").clone()).collect::<Vec<_>>(),
              "today": today.iso(),
              "basis": "only trials you confirmed; the banner shows from 7 days before one converts until you answer"}))
}
