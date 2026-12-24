use super::txn::{fetch, sql_json, sql_truthy, text, Row, Sql};
use super::{api, crash, int_field, iso_ok, iso_shape, s200, str_field, Body, R};
use crate::hub::Hub;
use super::now;
use money_core::Day;
use rebuild::entries::{MAX_BACK_DAYS, MAX_CENTS};
use rusqlite::{OptionalExtension, params};
use serde_json::{json, Map, Value};
use views::py::Get;
use views::tax::Taxonomy;

fn plan_role(tax: &Taxonomy, nid: &str) -> &'static str {
    match tax.role(nid) {
        "essential" | "discretionary" | "unsorted" => "flex",
        "fixed" | "subscription" | "debt" => "fixed",
        "income" => "income",
        "transfer" => "excluded",
        _ => "other",
    }
}

pub fn set_budget(hub: &mut Hub, body: &Body) -> R<Value> {
    let tax = super::taxonomy(hub)?;
    put_budget(hub, &tax, body, || Ok(super::today()?.month()))
}

fn put_budget(hub: &Hub, tax: &Taxonomy, body: &Body, default_month: impl FnOnce() -> R<String>) -> R<Value> {
    let cat = s200(body, "category")?;
    let Some(cat) = cat.filter(|c| tax.has(c) && !["excluded", "income"].contains(&plan_role(tax, c))) else {
        return api(400, "not a spending category");
    };
    let month_from = super::month(s200(body, "month_from")?.as_deref(), &default_month()?)?;
    // What is left out stays as it is in that month's plan.
    let planned = hub.hub.query_row("SELECT amount_cents, rollover, removed FROM budget_versions WHERE category=? AND month_from<=? ORDER BY month_from DESC LIMIT 1",
        params![cat, month_from], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?, r.get::<_, i64>(2)?))).optional()?.filter(|p| p.2 == 0);
    let amount = match planned {
        Some(p) if !body.contains_key("amount_cents") => p.0,
        _ => int_field(body, "amount_cents", true)?.unwrap_or(-1),
    };
    if amount < 0 {
        return api(400, "amount must be >= 0");
    }
    let rollover = body.get("rollover").map_or(planned.map_or(1, |p| p.1), |v| views::py::truthy(v) as i64);
    hub.hub.execute(
        "INSERT INTO budgets(category, month_from, amount_cents, rollover) VALUES(?,?,?,?) \
         ON CONFLICT(category, month_from) DO UPDATE SET amount_cents=excluded.amount_cents, rollover=excluded.rollover",
        params![cat, month_from, amount, rollover],
    )?;
    hub.bump();
    Ok(json!({"category": cat, "month_from": month_from, "amount_cents": amount, "rollover": rollover != 0}))
}

pub fn delete_budget(hub: &mut Hub, cat: &str, month: Option<&str>) -> R<Value> {
    let month = super::month(month, &super::today()?.month())?;
    if !iso_ok(&format!("{month}-01")) {
        return api(400, "bad month");
    }
    let n = hub.hub.execute(
        "INSERT INTO budget_stops(category, month_from) SELECT ?, ? WHERE \
         (SELECT removed FROM budget_versions WHERE category=? AND month_from<=? ORDER BY month_from DESC LIMIT 1)=0",
        params![cat, month, cat, month],
    )?;
    if n > 0 { hub.bump(); }
    Ok(json!({"deleted": n, "month_from": month}))
}

pub fn adopt_suggestions(hub: &mut Hub) -> R<Value> {
    let view = hub.data()?;
    let month = view.as_of.month();
    let txns = rebuild::py::arr(&view.d["txns"]);
    let suggestions = views::suggest_budgets(txns, view.as_of, &view.tax);
    if suggestions.is_empty() {
        return Ok(json!({"created": 0}));
    }
    let tax = super::taxonomy(hub)?;
    let today = super::today()?.month();
    super::transaction::tx(hub, true, || {
        let n = suggestions.len();
        for (category, amount, rollover) in suggestions {
            let mut b = Map::new();
            b.insert("category".into(), category.into());
            b.insert("amount_cents".into(), amount.into());
            b.insert("rollover".into(), rollover.into());
            b.insert("month_from".into(), month.clone().into());
            put_budget(hub, &tax, &b, || Ok(today.clone()))?;
        }
        Ok(json!({"created": n}))
    })
}

const KEYWORDS: &[(&str, &str)] = &[
    ("lunch", "dining"), ("dinner", "dining"), ("breakfast", "dining"), ("food", "dining"), ("restaurant", "dining.restaurants"),
    ("coffee", "dining.coffee"), ("beanbrew", "dining.coffee"), ("pizza", "dining.fast_food"), ("burger", "dining.fast_food"),
    ("tacos", "dining.fast_food"), ("taco", "dining.fast_food"), ("mealrunner", "dining.delivery"), ("quickplate", "dining.delivery"),
    ("groceries", "groceries"), ("grocery", "groceries"), ("samplemart", "groceries"), ("samplegrocer", "groceries"), ("walmart", "groceries"),
    ("gas", "transport.gas"), ("fuel", "transport.gas"), ("uber", "transport.rideshare"), ("lyft", "transport.rideshare"),
    ("parking", "transport.car"), ("toll", "transport.car"), ("tolls", "transport.car"), ("carwash", "transport.car"),
    ("haircut", "personal.hair"), ("barber", "personal.hair"), ("gift", "personal.gifts"), ("gifts", "personal.gifts"),
    ("medicine", "health.pharmacy"), ("pharmacy", "health.pharmacy"), ("doctor", "health.care"), ("dentist", "health.care"),
    ("rent", "rent"), ("laundry", "household"), ("diapers", "household"), ("baby", "household"), ("movie", "fun.events"),
    ("movies", "fun.events"), ("game", "fun.games"), ("games", "fun.games"), ("clothes", "shopping.clothing"),
    ("shoes", "shopping.clothing"), ("amazon", "shopping.online"),
];

fn ascii_words(s: &str, digits: bool) -> Vec<&str> {
    let ok = |c: char| c.is_ascii_lowercase() || (digits && c.is_ascii_digit());
    s.split(|c: char| !ok(c)).filter(|w| !w.is_empty()).collect()
}

fn guess_category(note: &str, amount_cents: i64, tax: &Taxonomy, merchants: &[Row]) -> String {
    if amount_cents > 0 {
        return if tax.has("income.other") { "income.other".into() } else { tax.normalise(Some("income")) };
    }
    let low = note.to_lowercase();
    let mut toks: Vec<&str> = Vec::new();
    for w in ascii_words(&low, true) {
        if w.len() >= 3 && !toks.contains(&w) {
            toks.push(w);
        }
    }
    for m in merchants {
        let Sql::Text(cat) = m.get("category") else { continue };
        if cat.is_empty() || !tax.has(cat) {
            continue;
        }
        let key = views::py::fstr(&sql_json(m.get("merchant_key")));
        let label = if sql_truthy(m.get("label")) { views::py::fstr(&sql_json(m.get("label"))) } else { String::new() };
        let hay = format!("{key} {label}").to_lowercase();
        let words = ascii_words(&hay, true);
        let hit = words.iter().any(|w| !["the", "inc", "llc"].contains(w) && toks.contains(w));
        if hit && !["income", "transfer"].contains(&tax.role(cat)) {
            return tax.normalise(Some(cat));
        }
    }
    for w in &toks {
        if let Some((_, cat)) = KEYWORDS.iter().find(|(k, _)| k == w)
            && tax.has(cat) {
                return tax.normalise(Some(cat));
            }
    }
    for nid in tax.walk(None) {
        if ["income", "transfer"].contains(&tax.role(&nid)) {
            continue;
        }
        let label = tax.label(&nid).to_lowercase();
        if ascii_words(&label, false).iter().any(|w| w.len() >= 4 && toks.contains(w)) {
            return tax.normalise(Some(&nid));
        }
    }
    if tax.has("other") { "other".into() } else { tax.normalise(Some("other")) }
}

pub(crate) fn not_entry_reason(line: &str, today: Day) -> &'static str {
    use rebuild::py;
    let raw = line.split(py::isspace).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ");
    if raw.is_empty() || raw.chars().count() > 300 {
        return "empty or too long";
    }
    let verb = py::re(r"^(?i:money|m|spent|spend|paid|pay|bought|buy|cash|got|received)\b")
        .captures(&raw)
        .ok()
        .flatten()
        .and_then(|c| c.get(0).map(|m| m.end()));
    let mut body = match verb {
        Some(end) => py::strip(&raw[end..]).to_string(),
        None => raw.clone(),
    };
    let mut day = today;
    let md_re = py::re(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?\b");
    if let Some(md) = md_re.captures(&body).ok().flatten() {
        let num = |i: usize| md.get(i).and_then(|g| py::int_str(g.as_str()).ok()).unwrap_or(0);
        let y = md.get(3).map(|g| g.as_str());
        let year = match y {
            Some(y) if y.chars().count() == 2 => 2000 + num(3),
            Some(_) => num(3),
            None => today.ymd().0 as i64,
        };
        let Ok(d) = py::date(year, num(1), num(2)) else { return "bad date" };
        day = d;
        if day > today && y.is_none() {
            day = py::date(year - 1, num(1), num(2)).unwrap_or(day);
        }
        if let Some(whole) = md.get(0) {
            body = py::strip(&format!("{} {}", &body[..whole.start()], &body[whole.end()..])).to_string();
        }
    }
    let low = body.to_lowercase();
    if py::re(r"\byesterday\b").is_match(&low).unwrap_or(false) {
        day = py::add_days(today, -1).unwrap_or(day);
    } else {
        for (i, w) in ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"].iter().enumerate() {
            if let Some(m) = py::re(&format!(r"\b(last )?(?:on )?{w}\b")).captures(&low).ok().flatten() {
                let mut back = (today.weekday() as i64 - i as i64).rem_euclid(7);
                if back == 0 && m.get(1).is_some() {
                    back = 7;
                }
                day = py::add_days(today, -back).unwrap_or(day);
                break;
            }
        }
    }
    if day > today || today.days_since(day) > MAX_BACK_DAYS {
        return "date out of range";
    }
    if rebuild::entries::foreign_money(&body) {
        return "only US dollars can be added, like $12.50";
    }
    let hits: Vec<(bool, bool)> = rebuild::entries::AMOUNT
        .captures_iter(&body)
        .filter_map(Result::ok)
        .map(|c| {
            let g = |i: usize| c.get(i).is_some_and(|g| !g.as_str().is_empty());
            (g(2), g(3))
        })
        .collect();
    let dollar = hits.iter().any(|h| h.0);
    if !dollar && hits.len() != 1 {
        return "no single amount";
    }
    if !dollar && verb.is_none() && !hits[0].1 {
        return "a bare number needs $, a sign or a money word";
    }
    "amount out of range"
}

fn load_merchants(conn: &rusqlite::Connection) -> R<Vec<Row>> {
    let mut st = conn.prepare("SELECT * FROM merchants")?;
    let cols: Vec<String> = st.column_names().map(|s| s.to_string()).collect();
    let rows = st.query_map([], |r| {
        (0..cols.len()).map(|i| Ok((cols[i].clone(), r.get::<_, Sql>(i)?))).collect::<rusqlite::Result<Vec<_>>>()
    })?;
    Ok(rows.map(|r| r.map(Row)).collect::<rusqlite::Result<Vec<Row>>>()?)
}

pub(crate) fn entries_add(
    conn: &rusqlite::Connection,
    line: &str,
    today: Day,
    tax: &Taxonomy,
    source: &str,
    reference: Option<&str>,
    stamp: &str,
) -> R<Result<Value, String>> {
    let merchants = load_merchants(conn)?;
    let with_dup = |row: Row, dup: bool| -> R<Value> {
        let Value::Object(mut out) = row.to_json() else { return crash("TypeError") };
        out.insert("duplicate".into(), dup.into());
        Ok(Value::Object(out))
    };
    if let Some(r) = reference.filter(|r| !r.is_empty())
        && let Some(row) = fetch(conn, "SELECT * FROM entries WHERE source_ref=?", [r])? {
            return Ok(Ok(with_dup(row, true)?));
        }
    let e = match rebuild::entries::parse(line, today) {
        Ok(e) => e,
        Err(rebuild::Error::Py(rebuild::entries::UNCLEAR)) => return Ok(Err("write the amount in digits, like $0.50 or $1200".into())),
        Err(rebuild::Error::Py("NotAnEntry")) => return Ok(Err(not_entry_reason(line, today).to_string())),
        Err(e) => return Err(super::rb(e)),
    };
    let amount = e.i("amount_cents");
    let note = e.s("note").to_string();
    let cat = guess_category(&note, amount, tax, &merchants);
    conn.execute(
        "INSERT INTO entries(created_at, updated_at, date, amount_cents, note, category, cat_state, source, source_ref, state) \
         VALUES(?,?,?,?,?,?,?,?,?,?)",
        params![stamp, stamp, e.s("date"), amount, note, cat, "suggested", source, reference, "open"],
    )?;
    let id = conn.last_insert_rowid();
    let Some(row) = fetch(conn, "SELECT * FROM entries WHERE id=?", [id])? else { return crash("TypeError") };
    Ok(Ok(with_dup(row, false)?))
}

pub fn add_entry(hub: &mut Hub, body: &Body) -> R<Value> {
    let line = str_field(body, "text", 300)?.unwrap_or_default();
    if line.is_empty() {
        return api(400, "text required");
    }
    let tax = super::taxonomy(hub)?;
    let mut out = match entries_add(&hub.hub, &line, super::today()?, &tax, "app", None, &now())? {
        Ok(Value::Object(row)) => row,
        Ok(_) => return crash("TypeError"),
        Err(msg) => return api(400, format!("not an entry: {msg}")),
    };
    hub.bump();
    let label = match out.get("category") {
        Some(Value::String(c)) => tax.label(c).to_string(),
        _ => return crash("TypeError"),
    };
    out.insert("category_label".into(), label.into());
    Ok(Value::Object(out))
}

pub fn patch_entry(hub: &mut Hub, eid: i64, body: &Body) -> R<Value> {
    let Some(mut e) = fetch(&hub.hub, "SELECT * FROM entries WHERE id=?", [eid])? else { return api(404, "no such entry") };
    if body.contains_key("category") {
        let cat = s200(body, "category")?.unwrap_or_default();
        if cat.is_empty() || !super::taxonomy(hub)?.has(&cat) {
            return api(400, "unknown category");
        }
        e.set("category", Sql::Text(cat));
        e.set("cat_state", Sql::Text("user".into()));
    }
    if body.get("confirm") == Some(&Value::Bool(true)) {
        e.set("cat_state", Sql::Text("user".into()));
    }
    if body.contains_key("amount_cents") {
        match int_field(body, "amount_cents", false)? {
            Some(a) if (1..=MAX_CENTS.0).contains(&a.abs()) => e.set("amount_cents", Sql::Integer(a)),
            _ => return api(400, "amount out of range"),
        }
    }
    if body.contains_key("date") {
        let v = s200(body, "date")?.unwrap_or_default();
        let today = super::today()?;
        let when = (!v.is_empty() && iso_shape(&v) && iso_ok(&v)).then(|| Day::parse_iso(&v).ok()).flatten();
        match when {
            Some(w) if w <= today && today.days_since(w) <= MAX_BACK_DAYS => e.set("date", Sql::Text(v)),
            _ => return api(400, "bad date"),
        }
    }
    if body.contains_key("note") {
        let n = str_field(body, "note", 80)?.unwrap_or_default();
        let n = views::unicode::strip(&n);
        if !n.is_empty() {
            e.set("note", Sql::Text(n.to_string()));
        }
    }
    if let Some(st) = body.get("state") {
        match st.as_str() {
            Some(s @ ("open" | "dismissed")) => e.set("state", Sql::Text(s.into())),
            _ => return api(400, "bad state"),
        }
    }
    hub.hub.execute(
        "UPDATE entries SET date=?, amount_cents=?, note=?, category=?, cat_state=?, state=?, updated_at=? WHERE id=?",
        params![e.get("date"), e.get("amount_cents"), e.get("note"), e.get("category"), e.get("cat_state"), e.get("state"), now(), eid],
    )?;
    hub.bump();
    Ok(e.to_json())
}

/// An Undo puts back old values, so it stops when they were changed after what it undoes.
const CHANGED: &str = "it was changed again since, so this can't be undone";
const CONFIRMS: [&str; 4] = ["state", "amount_cents", "trial_state", "trial_ends_on"];
const TRIAL_STATES: [&str; 4] = ["suggested", "confirmed", "cancelled", "converted"];

fn py_eq(a: &Sql, b: &Sql) -> bool {
    match (a, b) {
        (Sql::Integer(x), Sql::Real(y)) | (Sql::Real(y), Sql::Integer(x)) => (*x as f64) == *y,
        _ => a == b,
    }
}

fn amount_out(a: &Sql) -> R<bool> {
    match a {
        Sql::Integer(i) => Ok(!(1..=10_000_000).contains(i)),
        Sql::Real(f) => Ok(!(1.0..=10_000_000.0).contains(f)),
        _ => crash("TypeError"),
    }
}

fn eq_str(v: &Sql, s: &str) -> bool {
    matches!(v, Sql::Text(t) if t == s)
}

pub fn confirm_subs(hub: &mut Hub, body: &Body) -> R<Value> {
    let items = match body.get("items") {
        Some(Value::Array(a)) if !a.is_empty() && a.len() <= 200 => a,
        _ => return api(400, "items required"),
    };
    let mut plan: Vec<(i64, String, Sql, Sql, Sql, Sql)> = Vec::new();
    let mut before = Vec::new();
    for it in items {
        let Value::Object(it) = it else { return api(400, "bad item") };
        let bid = int_field(it, "id", false)?;
        let row = match bid {
            Some(b) if b != 0 => fetch(&hub.hub, "SELECT * FROM bills WHERE id=?", [b])?,
            _ => None,
        };
        let Some(row) = row.filter(|r| sql_truthy(r.get("kind")) || sql_truthy(r.get("next_date")) || sql_truthy(r.get("cadence")))
        else {
            return api(404, "no such subscription");
        };
        let bid = bid.unwrap_or(0);
        if let Some(Value::Object(after)) = it.get("after")
            && CONFIRMS.iter().any(|k| after.get(*k).is_some_and(|v| *v != sql_json(row.get(k))))
        {
            return api(409, CHANGED);
        }
        let amt = if it.contains_key("amount_cents") {
            int_field(it, "amount_cents", false)?.map_or(Sql::Null, Sql::Integer)
        } else {
            row.get("amount_cents").clone()
        };
        if !matches!(amt, Sql::Null) && amount_out(&amt)? {
            return api(400, "amount out of range");
        }
        let tend = if it.contains_key("trial_ends_on") { text(s200(it, "trial_ends_on")?) } else { row.get("trial_ends_on").clone() };
        match &tend {
            Sql::Text(t) if !t.is_empty() && !(iso_shape(t) && iso_ok(t)) => return api(400, "bad trial_ends_on"),
            Sql::Integer(_) | Sql::Real(_) | Sql::Blob(_) if sql_truthy(&tend) => return crash("TypeError"),
            _ => {}
        }
        let mut tst = row.get("trial_state").clone();
        let st: String;
        if it.contains_key("state") {
            st = match s200(it, "state")? {
                Some(s) if super::bills::KEYED_STATES.contains(&s.as_str()) => s,
                _ => return api(400, "bad state"),
            };
            if it.contains_key("trial_state") {
                let t = s200(it, "trial_state")?;
                if t.as_deref().is_some_and(|t| !t.is_empty() && !TRIAL_STATES.contains(&t)) {
                    return api(400, "bad trial_state");
                }
                tst = text(t.filter(|t| !t.is_empty()));
            }
        } else if it.get("ok") == Some(&Value::Bool(true)) {
            st = "confirmed".into();
            if !sql_truthy(&amt) {
                return api(400, "an amount is needed to confirm");
            }
            if eq_str(&tst, "suggested") {
                tst = Sql::Text("confirmed".into());
            }
        } else if it.get("ok") == Some(&Value::Bool(false)) {
            st = "declined".into();
        } else {
            continue;
        }
        if sql_truthy(&tst) && !sql_truthy(&tend) {
            return api(400, "a free trial needs the day it ends");
        }
        let st_sql = Sql::Text(st.clone());
        if py_eq(&st_sql, row.get("state"))
            && py_eq(&amt, row.get("amount_cents"))
            && py_eq(&tst, row.get("trial_state"))
            && py_eq(&tend, row.get("trial_ends_on"))
        {
            continue;
        }
        let moved = sql_truthy(&tst) && !py_eq(&tend, row.get("trial_ends_on")) && py_eq(row.get("next_date"), row.get("trial_ends_on"));
        let nxt = if moved { tend.clone() } else { row.get("next_date").clone() };
        let mut b = Map::new();
        b.insert("id".into(), bid.into());
        for k in CONFIRMS {
            b.insert(k.into(), sql_json(row.get(k)));
        }
        b.insert("after".into(), json!({"state": st, "amount_cents": sql_json(&amt), "trial_state": sql_json(&tst), "trial_ends_on": sql_json(&tend)}));
        plan.push((bid, st, amt, tst, tend, nxt));
        before.push(Value::Object(b));
    }
    let stamp = now();
    super::transaction::tx(hub, true, || {
        for (bid, st, amt, tst, tend, nxt) in &plan {
            let confirmed_at = (st == "confirmed").then_some(stamp.as_str());
            hub.hub.execute(
                "UPDATE bills SET state=?, amount_cents=?, trial_state=?, trial_ends_on=?, next_date=?, confirmed_at=?, updated_at=? WHERE id=?",
                params![st, amt, tst, tend, nxt, confirmed_at, stamp, bid],
            )?;
        }
        Ok(())
    })?;
    let count = |f: &dyn Fn(&(i64, String, Sql, Sql, Sql, Sql)) -> bool| plan.iter().filter(|p| f(p)).count();
    Ok(json!({"confirmed": count(&|p| p.1 == "confirmed"), "declined": count(&|p| p.1 == "declined"),
        "trials": count(&|p| p.1 == "confirmed" && eq_str(&p.3, "confirmed")), "changed": plan.len(), "before": before}))
}

fn trial_day(v: &Sql) -> Option<Day> {
    if !sql_truthy(v) {
        return None;
    }
    let s = views::py::fstr(&sql_json(v));
    Day::parse_iso(&s.chars().take(10).collect::<String>()).ok()
}

pub fn trial_action(hub: &mut Hub, tid: i64, body: &Body) -> R<Value> {
    let action = s200(body, "action")?;
    let Some(action) = action.filter(|a| a == "cancelled" || a == "keep") else {
        return api(400, "action: cancelled or keep");
    };
    let row = fetch(&hub.hub, "SELECT * FROM bills WHERE id=?", [tid])?;
    let Some(row) = row.filter(|r| sql_truthy(r.get("trial_state"))) else { return api(404, "no such trial") };
    if !eq_str(row.get("state"), "confirmed") || !eq_str(row.get("trial_state"), "confirmed") {
        return api(409, "only a confirmed trial has these buttons");
    }
    let (ts, ends) = if action == "cancelled" {
        let today = super::today()?;
        let end = match trial_day(row.get("trial_ends_on")) {
            Some(d) if d > today => d.add_days(-1).map_err(|_| views::Fail::Crash("OverflowError"))?.iso(),
            _ => today.iso(),
        };
        ("cancelled", Sql::Text(end))
    } else {
        ("converted", row.get("ends_on").clone())
    };
    let snap = json!({"trial_state": sql_json(row.get("trial_state")), "ends_on": sql_json(row.get("ends_on")), "after": {"ends_on": sql_json(&ends)}});
    hub.hub.execute(
        "UPDATE bills SET trial_state=?, ends_on=?, trial_undo=?, updated_at=? WHERE id=?",
        params![ts, ends, views::json::dumps_spaced(&snap), now(), tid],
    )?;
    hub.bump();
    let label = views::py::fstr(&sql_json(row.get("label")));
    let ends_v = sql_json(&ends);
    let summary = if ts == "cancelled" {
        format!("Cancelled: {label} stops after {}", views::py::fstr(&ends_v))
    } else {
        format!("Kept: {label} is a normal subscription now")
    };
    Ok(json!({"id": tid, "trial_state": ts, "ends_on": ends_v, "undo": true, "summary": summary}))
}

fn bind(v: &Value) -> R<Sql> {
    match v {
        Value::Array(_) | Value::Object(_) => crash("ProgrammingError"),
        Value::Number(n) if n.is_u64() && n.as_i64().is_none() => crash("OverflowError"),
        v => Ok(views::db::sql_value(v)),
    }
}

pub fn trial_undo(hub: &mut Hub, tid: i64) -> R<Value> {
    let row = fetch(&hub.hub, "SELECT * FROM bills WHERE id=?", [tid])?;
    let Some(row) = row.filter(|r| sql_truthy(r.get("trial_state"))) else { return api(404, "no such trial") };
    let raw = match row.get("trial_undo") {
        Sql::Text(t) => Some(t.clone()),
        _ => None,
    };
    let snap = views::db::loads(raw.as_deref());
    let Some(Value::Object(snap)) = snap.filter(|_| eq_str(row.get("trial_state"), "cancelled") || eq_str(row.get("trial_state"), "converted"))
    else {
        return api(409, "nothing to undo");
    };
    if snap.get("after").is_some_and(|after| *after.at("ends_on") != sql_json(row.get("ends_on"))) {
        return api(409, CHANGED);
    }
    let ts = snap.get("trial_state").cloned().unwrap_or(Value::Null);
    let ends = snap.get("ends_on").cloned().unwrap_or(Value::Null);
    hub.hub.execute(
        "UPDATE bills SET trial_state=?, ends_on=?, trial_undo=NULL, updated_at=? WHERE id=?",
        params![bind(&ts)?, bind(&ends)?, now(), tid],
    )?;
    hub.bump();
    Ok(json!({"id": tid, "trial_state": ts, "ends_on": ends, "undone": true}))
}

pub fn mark_recurring(hub: &mut Hub, key: &str, body: &Body) -> R<Value> {
    let status = s200(body, "status")?;
    if status.as_deref().is_some_and(|s| !["keep", "cancel", "cancelled", "dismiss", "notbill", ""].contains(&s)) {
        return api(400, "bad status");
    }
    let note = s200(body, "note")?.filter(|n| !n.is_empty());
    let status = status.filter(|s| !s.is_empty());
    match &status {
        None => {
            hub.hub.execute(
                "UPDATE recurring_marks SET status='', note=?, updated_at=? WHERE series_key=? AND kind IS NOT NULL",
                params![note, now(), key],
            )?;
            hub.hub.execute("DELETE FROM recurring_marks WHERE series_key=? AND kind IS NULL", [key])?;
        }
        Some(s) => {
            let cancelled_on = if s == "cancelled" { Some(super::today()?.iso()) } else { None };
            hub.hub.execute(
                "INSERT INTO recurring_marks(series_key, status, note, updated_at, cancelled_on) VALUES(?,?,?,?,?) \
                 ON CONFLICT(series_key) DO UPDATE SET status=excluded.status, note=excluded.note, updated_at=excluded.updated_at, \
                 cancelled_on=CASE WHEN excluded.status='cancelled' THEN COALESCE(recurring_marks.cancelled_on, excluded.cancelled_on) ELSE NULL END",
                params![key, s, note, now(), cancelled_on],
            )?;
        }
    }
    hub.bump();
    Ok(json!({"series_key": key, "status": status}))
}
