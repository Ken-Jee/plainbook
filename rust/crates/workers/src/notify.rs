use crate::PyErr;
use crate::app::{self, Cfg};
use crate::clock::Now;
use crate::hub::Hub;
use crate::webpush::{self, Transport};
use rusqlite::{Connection, params};
use serde_json::{Map, Value, json};
use std::path::Path;
use views::py::Get;

const CAP_PER_DAY: i64 = 3;
const QUIET_FROM: u32 = 22;
const QUIET_UNTIL: u32 = 7;
const BILL_FROM: u32 = 18;
const RECAP_WEEKDAY: u32 = 6;
const RECAP_FROM: u32 = 17;
const UNUSUAL_DAYS: i64 = 2;
const UNUSUAL_TTL_S: i64 = 48 * 3600;
const RETRIES: i64 = 3;
pub(crate) const DROP_AFTER: i64 = 5;
const MARKER: &str = "push-request";
const PUBLIC_FILE: &str = "vapid-public.txt";
const MINUS: &str = "−";
const TEST_TITLE: &str = "Notifications work";
const TEST_BODY: &str = "This is a test from Plainbook. Bill reminders arrive around 7 pm the evening before; your weekly recap arrives Sunday around 6 pm.";

type Res<T> = Result<T, PyErr>;

fn db(e: rusqlite::Error) -> PyErr {
    e.into()
}

pub fn prefs(conn: &Connection) -> Res<Map<String, Value>> {
    views::status::notification_prefs(conn).map_err(db)
}

pub fn validate_prefs(changes: &Map<String, Value>) -> Result<(), String> {
    let cents = |v: &Value| {
        v.as_i64()
            .is_some_and(|n| (0..=1_000_000_000_000).contains(&n))
    };
    for (k, v) in changes {
        let valid = if views::status::NOTIFICATION_KEYS.contains(&k.as_str()) {
            v.is_boolean()
        } else {
            match k.as_str() {
                "large_charge_cents" | "safe_cents" => cents(v),
                "budget_percent" => v.as_i64().is_some_and(|n| (1..=99).contains(&n)),
                "accounts" => v.as_object().is_some_and(|m| {
                    m.len() <= 200
                        && m.iter().all(|(id, thresholds)| {
                            !id.is_empty()
                                && id.len() <= 200
                                && thresholds.as_object().is_some_and(|t| {
                                    t.len() <= 2
                                        && t.iter().all(|(k, v)| {
                                            matches!(
                                                k.as_str(),
                                                "low_balance_cents" | "high_credit_cents"
                                            ) && cents(v)
                                        })
                                })
                        })
                }),
                _ => false,
            }
        };
        if !valid {
            return Err(format!("{k}: invalid alert preference"));
        }
    }
    Ok(())
}

pub fn public_key(data_dir: &Path) -> Option<String> {
    let raw = std::fs::read(data_dir.join(PUBLIC_FILE)).ok()?;
    let s = rebuild::py::strip(std::str::from_utf8(&raw).ok()?).to_string();
    webpush::valid_public_key(&s).then_some(s)
}

pub fn write_public_key(data_dir: &Path, public: &str) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(data_dir.join(PUBLIC_FILE))?;
    f.write_all(format!("{public}\n").as_bytes())
}

fn money(cents: i64) -> String {
    let m = rebuild::py::fmt_dollars(money_core::Cents(cents.unsigned_abs() as i64));
    if cents < 0 { format!("{MINUS}{m}") } else { m }
}

fn names(items: &[&Value]) -> String {
    let n: Vec<&str> = items.iter().map(|i| i.s("merchant")).collect();
    match n.split_last() {
        Some((last, [])) => last.to_string(),
        Some((last, rest)) => format!("{} and {last}", rest.join(", ")),
        None => String::new(),
    }
}

fn quote(s: &str) -> String {
    s.bytes()
        .map(|b| {
            if b.is_ascii_alphanumeric() || b"_.-~".contains(&b) {
                (b as char).to_string()
            } else {
                format!("%{b:02X}")
            }
        })
        .collect()
}

struct Event {
    title: String,
    body: String,
    body_private: String,
    url: String,
}

fn compose_bill(home: &Value) -> Option<Event> {
    let tm = home.at("tomorrow");
    let bills: Vec<&Value> = tm
        .at("bills")
        .as_array()
        .map(|a| a.iter().collect())
        .unwrap_or_default();
    if bills.is_empty() {
        return None;
    }
    let parts: Vec<String> = bills
        .iter()
        .take(3)
        .map(|b| {
            let mut tags = vec![];
            if b.is("variable") {
                tags.push("varies");
            }
            if b.is("estimate") {
                tags.push("estimate, from your list");
            }
            if b.is("statement") {
                tags.push("from the statement");
            }
            if b.is("card") {
                tags.push("on your card");
            }
            let approx = if b.is("variable") || b.is("estimate") {
                "~"
            } else {
                ""
            };
            let tail = if tags.is_empty() {
                String::new()
            } else {
                format!(" ({})", tags.join(", "))
            };
            format!(
                "{} {approx}{}{tail}",
                b.s("merchant"),
                if b.at("amount_cents").is_null() { "amount unavailable".into() } else { money(b.i("amount_cents")) }
            )
        })
        .collect();
    let n = bills.len();
    let more = if n > 3 {
        format!(" and {} more", n - 3)
    } else {
        String::new()
    };
    let cash = format!(
        "Cash after: {}{}.",
        if tm.at("cash_after_cents").is_null() { "unavailable".into() } else { money(tm.i("cash_after_cents")) },
        if tm.is("estimate") { " (estimate)" } else { "" }
    );
    let (one, verb, them) = (
        n == 1,
        if n == 1 { "comes" } else { "come" },
        if n == 1 { "it" } else { "them" },
    );
    Some(Event {
        title: if one {
            "Bill tomorrow".into()
        } else {
            format!("{n} bills tomorrow")
        },
        body: format!("{}{more}. {cash}", parts.join("; ")),
        body_private: format!(
            "{}{more} {verb} out tomorrow. Tap to see the cash after {them}.",
            names(&bills[..n.min(3)])
        ),
        url: "#/home?sheet=how-safe".into(),
    })
}

fn compose_unusual(u: &Value, category_label: &str, needs_confirm: bool) -> Event {
    let pend = if u.is("pending") { " (pending)" } else { "" };
    let why = if u.s("why") == "share" {
        format!(
            "more than half of a typical month of {category_label} ({}).",
            money(u.i("typical_cents"))
        )
    } else {
        format!("{category_label}.")
    };
    let tap = if needs_confirm {
        "Tap to confirm its category."
    } else {
        "Tap to see it."
    };
    let url = if needs_confirm {
        "#/checks".to_string()
    } else {
        format!(
            "#/activity?merchant={}&txn={}",
            quote(u.s("merchant_key")),
            quote(u.s("id"))
        )
    };
    Event {
        title: "Unusual charge".into(),
        body: format!(
            "{} at {}{pend}: {why} {tap}",
            money(-u.i("amount_cents")),
            u.s("merchant")
        ),
        body_private: format!(
            "A larger-than-usual charge at {}{pend}. {tap}",
            u.s("merchant")
        ),
        url,
    }
}

const MONTHS: [&str; 12] = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
];

fn compose_recap(home: &Value) -> Res<Event> {
    let (wk, m, n) = (home.at("week"), home.at("month"), home.i("checks_count"));
    let month = money_core::Day::parse_iso(&format!("{}-01", m.s("month")))
        .map_err(|_| PyErr("ValueError", "month".into()))?;
    let month_name = MONTHS[month.ymd().1 as usize - 1];
    let mut s = format!("This week {} spent.", money(wk.i("spent_cents")));
    if m.is("projection_cents") && m.is("typical_cents") && m.i("day") >= 5 {
        s += &format!(
            " {month_name} on pace for ~{} vs typical {} (estimate).",
            money(m.i("projection_cents")),
            money(m.i("typical_cents"))
        );
    } else if m.is("typical_cents") {
        s += &format!(
            " {month_name} so far {} vs typical {}.",
            money(m.i("spent_cents")),
            money(m.i("typical_cents"))
        );
    } else {
        s += &format!(" {month_name} so far {}.", money(m.i("spent_cents")));
    }
    let mut tail = String::new();
    if n != 0 {
        tail += &format!(" {n} thing{} to confirm.", if n > 1 { "s" } else { "" });
    }
    Ok(Event {
        title: "Your week".into(),
        body: s + &tail,
        body_private: format!("Your week in Plainbook: spending and the month's pace.{tail}"),
        url: format!("#/activity?from={}&to={}", wk.s("from"), wk.s("to")),
    })
}

fn quiet(now: &Now) -> bool {
    now.hour() >= QUIET_FROM || now.hour() < QUIET_UNTIL
}

fn thresholds(hub: &mut Hub, now: &Now, v: &views::View) -> Res<i64> {
    let plan = hub.get("/api/plan")?;
    let tx = rusqlite::Transaction::new_unchecked(&hub.hub, rusqlite::TransactionBehavior::Immediate).map_err(db)?;
    let p = prefs(&tx)?;
    let mut states: Value = app::get_setting(&tx, "push.crossings")
        .map_err(db)?
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(json!({}));
    let mut queued = 0;
    if let Some(states) = states.as_object_mut() {
        for (id, state) in states {
            if state.is("active") {
                let key = format!("threshold::{id}:{}", state.i("n"));
                let retained: bool = tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM push_events WHERE key=? AND state IN ('queued','sent'))",
                    [&key], |row| row.get(0),
                ).map_err(db)?;
                state["active"] = json!(retained);
            }
        }
    }
    let mut valid_prefixes = Vec::new();
    // An alert about one account needs only that account's own fresh balance, not a good last sync of every bank.
    let today = now.date() == v.as_of;
    let fresh = |stamp: &str| {
        views::dt::Dt::parse(stamp).is_some_and(|d| {
            let age = now.unix_us - crate::clock::unix_us(&d.with_utc());
            age >= 0 && age as f64 <= hub.cfg.stale_hours * 3_600_000_000.0
        })
    };
    let accounts = v.d.at("accounts").as_array().cloned().unwrap_or_default();
    let source_ok = now.date() == v.as_of && v.d.at("sync").at("last_sync_ok") == &json!(true);
    // Each alert needs only its own accounts: a closed card or a euro account says nothing about the plan.
    // An account of unknown type could be any of them.
    let typed = source_ok
        && accounts.iter().all(|a| {
            a.is("currency_excluded")
                || matches!(a.s("type"), "depository" | "credit" | "investment" | "loan")
        });
    let spending_known = typed
        && accounts
            .iter()
            .any(|a| matches!(a.s("type"), "depository" | "credit") && fresh(a.s("fetched_at")));
    let mut observe = |id: String,
                       kind: &str,
                       active: Option<bool>,
                       title: &str,
                       body: String,
                       url: &str,
                       once: bool|
     -> Res<()> {
        let enabled = p.get(kind) == Some(&json!(true));
        let old = states
            .get(&id)
            .cloned()
            .unwrap_or(json!({"active":false,"n":0}));
        let on = enabled && active == Some(true);
        if on {
            valid_prefixes.push(format!("threshold::{id}:"));
        }
        if !enabled || active.is_none() {
            return Ok(());
        }
        if on && !old.is("active") {
            let n = old.i("n") + 1;
            queued += put(
                &tx,
                &format!("threshold::{id}:{n}"),
                kind,
                &Event {
                    title: title.into(),
                    body,
                    body_private: "A money alert is ready. Open Plainbook to review it.".into(),
                    url: url.into(),
                },
                now,
                now.secs() + UNUSUAL_TTL_S,
            )?;
            states[&id] = json!({"active":true,"n":n});
        } else if !on && !once {
            states[&id] = json!({"active":false,"n":old.i("n")});
        }
        Ok(())
    };
    if let Some(config) = p["accounts"].as_object() {
        for (id, limits) in config {
            let account = accounts.iter().find(|a| a.s("account_id") == id);
            for (kind, field, account_type, low, title) in [
                (
                    "low_balance",
                    "low_balance_cents",
                    "depository",
                    true,
                    "Low balance",
                ),
                (
                    "high_credit",
                    "high_credit_cents",
                    "credit",
                    false,
                    "High credit balance",
                ),
            ] {
                let limit = limits.at(field).as_i64();
                let value = account
                    .filter(|a| {
                        a.s("type") == account_type && fresh(a.s("fetched_at")) && today
                    })
                    .and_then(|a| {
                        // A bank may leave out the available figure when it is the balance.
                        a.at("available_cents")
                            .as_i64()
                            .filter(|_| low)
                            .or(a.at("current_cents").as_i64())
                    });
                observe(
                    format!("{kind}:{id}"),
                    kind,
                    limit
                        .zip(value)
                        .map(|(l, n)| if low { n <= l } else { n >= l }),
                    title,
                    format!(
                        "{} reached your {} limit of {}.",
                        account.map(|a| a.s("name")).unwrap_or("Account"),
                        if low { "low balance" } else { "credit balance" },
                        money(limit.unwrap_or(0))
                    ),
                    "#/accounts",
                    false,
                )?;
            }
        }
    }
    let month = &v.as_of.iso()[..7];
    if let Some(rows) = plan.at("rows").as_array() {
        for row in rows {
            let total = row.i("planned_cents") + row.i("carried_cents");
            for (stage, percent) in [
                ("near", p["budget_percent"].as_i64().unwrap_or(80)),
                ("over", 100),
            ] {
                let active = (spending_known && total > 0).then_some(
                    i128::from(row.i("spent_cents")) * 100
                        >= i128::from(total) * i128::from(percent),
                );
                observe(
                    format!("budget:{month}:{}:{stage}", row.s("category")),
                    "budget",
                    active,
                    if stage == "near" {
                        "Plan nearing its limit"
                    } else {
                        "Plan limit reached"
                    },
                    format!(
                        "{} has used {} of {} this month.",
                        row.s("label"),
                        money(row.i("spent_cents")),
                        money(total)
                    ),
                    "#/plan",
                    false,
                )?;
            }
        }
    }
    let safe = v.d.at("safe");
    // An old balance of zero is a closed account.
    let safe_valid = typed
        && safe.at("complete") == &json!(true)
        && rebuild::engine::checking_accounts(&accounts)
            .iter()
            .all(|a| fresh(a.s("fetched_at")) || a.at("current_cents") == &json!(0));
    observe(
        "safe".into(),
        "safe",
        safe.at("safe_cents")
            .as_i64()
            .filter(|_| safe_valid)
            .map(|n| n <= p["safe_cents"].as_i64().unwrap_or(10000)),
        "Safe to spend is low",
        format!(
            "Safe to spend is {}. Review upcoming bills before spending.",
            money(safe.i("safe_cents"))
        ),
        "#/home?sheet=how-safe",
        false,
    )?;
    let merged =
        rebuild::engine::merge_splits(v.d.at("txns").as_array().map(Vec::as_slice).unwrap_or(&[]))?;
    for t in merged.iter().map(|t| t.as_ref()) {
        if !views::engine::is_spend(t) || t.is("pending") {
            continue;
        }
        let account = accounts
            .iter()
            .find(|a| a.s("account_id") == t.s("account_id"));
        let valid = today
            && account.is_some_and(|a| {
                matches!(a.s("type"), "credit" | "depository") && fresh(a.s("fetched_at"))
            })
            && money_core::Day::parse_iso(t.s("date"))
                .ok()
                .is_some_and(|day| (0..=UNUSUAL_DAYS).contains(&v.as_of.days_since(day)));
        observe(
            format!("large:{}", t.s("transaction_id")),
            "large_charge",
            valid.then_some(
                -i128::from(t.i("amount_cents"))
                    >= i128::from(p["large_charge_cents"].as_i64().unwrap_or(50000)),
            ),
            "Large charge",
            format!(
                "{} at {}.",
                money(t.i("amount_cents").saturating_neg()),
                t.s("merchant")
            ),
            "#/activity",
            true,
        )?;
    }
    let pending = rebuild::store::rows(
        &tx,
        "SELECT key FROM push_events WHERE state='queued' AND kind IN ('low_balance','high_credit','large_charge','budget','safe')",
        [],
    )?;
    for event in pending {
        if !valid_prefixes
            .iter()
            .any(|prefix| event.s("key").starts_with(prefix))
        {
            exec(
                &tx,
                "UPDATE push_events SET state='off' WHERE key=?",
                [event.s("key")],
            )?;
        }
    }
    tx.execute("INSERT INTO settings(key,value) VALUES('push.crossings',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [states.to_string()]).map_err(db)?;
    tx.commit().map_err(db)?;
    Ok(queued)
}

fn put(conn: &Connection, key: &str, kind: &str, ev: &Event, now: &Now, expires: i64) -> Res<i64> {
    let private = if ev.body_private.is_empty() {
        &ev.body
    } else {
        &ev.body_private
    };
    let n = conn
        .execute(
            "INSERT OR IGNORE INTO push_events(key, kind, title, body, body_private, url, created_at, not_before, expires_at) \
             VALUES(?,?,?,?,?,?,?,?,?)",
            params![key, kind, ev.title, ev.body, private, ev.url, now.utc(), now.utc(), app::utc_iso(expires)],
        )
        .map_err(db)?;
    Ok(n as i64)
}

fn count(conn: &Connection, sql: &str, p: impl rusqlite::Params) -> Res<i64> {
    conn.query_row(sql, p, |r| r.get(0)).map_err(db)
}

pub fn queue(hub: &mut Hub, now: &Now) -> Res<Map<String, Value>> {
    let subs = count(&hub.hub, "SELECT count(*) FROM push_subscriptions", [])?;
    let mut queued = 0;
    let took = std::fs::remove_file(hub.cfg.data_dir.join(MARKER)).is_ok();
    let target = match hub.cfg.notifier.as_str() {
        "webpush" => subs > 0,
        "webhook" => true,
        _ => false,
    };
    if took && target {
        let test = Event {
            title: TEST_TITLE.into(),
            body: TEST_BODY.into(),
            body_private: String::new(),
            url: "#/home".into(),
        };
        queued += put(
            &hub.hub,
            &format!("test:{}", now.utc()),
            "test",
            &test,
            now,
            now.secs() + 1800,
        )?;
    }
    let out = |queued: i64| -> Map<String, Value> {
        let mut m = Map::new();
        m.insert("queued".into(), queued.into());
        m.insert("subscriptions".into(), subs.into());
        m
    };
    if !target {
        return Ok(out(queued));
    }
    let p = prefs(&hub.hub)?;
    let v = hub.view()?;
    if p["unusual"] == Value::Bool(true) {
        let checks = hub.get("/api/checks")?;
        let keys: std::collections::HashSet<&str> = checks
            .at("items")
            .as_array()
            .map(|a| a.iter().map(|i| i.s("key")).collect())
            .unwrap_or_default();
        let since = v
            .as_of
            .add_days(-UNUSUAL_DAYS)
            .map_err(|_| PyErr("OverflowError", "date value out of range".into()))?
            .iso();
        for u in views::unusual(&v, &since) {
            let label = v.tax.label(u.s("category")).to_string();
            let ev = compose_unusual(
                &u,
                &label,
                keys.contains(format!("merchant:{}", u.s("merchant_key")).as_str()),
            );
            let event_id = match u.at("event_id") {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            };
            queued += put(
                &hub.hub,
                &format!("unusual:{event_id}"),
                "unusual",
                &ev,
                now,
                now.secs() + UNUSUAL_TTL_S,
            )?;
        }
    }
    let today = now.date() == v.as_of;
    let evening = today && (BILL_FROM..QUIET_FROM).contains(&now.hour());
    let sunday =
        today && now.weekday() == RECAP_WEEKDAY && (RECAP_FROM..QUIET_FROM).contains(&now.hour());
    let (bill_on, recap_on) = (
        p["bill"] == Value::Bool(true) && evening,
        p["recap"] == Value::Bool(true) && sunday,
    );
    if bill_on || recap_on {
        let home = hub.get("/api/home")?;
        if bill_on && let Some(ev) = compose_bill(&home) {
            queued += put(
                &hub.hub,
                &format!("bill:{}", home.at("tomorrow").s("date")),
                "bill",
                &ev,
                now,
                now.at(QUIET_FROM),
            )?;
        }
        if recap_on {
            let (y, w) = iso_week(now.date());
            queued += put(
                &hub.hub,
                &format!("recap:{y}-W{w:02}"),
                "recap",
                &compose_recap(&home)?,
                now,
                now.at(QUIET_FROM),
            )?;
        }
    }
    let mut result = out(queued);
    match thresholds(hub, now, &v) {
        Ok(n) => { result = out(queued + n); }
        Err(_) => { result.insert("threshold_error".into(), json!(true)); }
    }
    Ok(result)
}

fn iso_week(d: money_core::Day) -> (i32, i64) {
    let thursday = d.add_days(3 - d.weekday() as i64).expect("in range");
    let (y, _, _) = thursday.ymd();
    let jan1 = money_core::Day::from_ymd(y, 1, 1).expect("in range");
    (y, thursday.days_since(jan1) / 7 + 1)
}

struct Due {
    key: String,
    kind: String,
    title: String,
    body: String,
    body_private: String,
    url: String,
    expires_at: String,
    attempts: i64,
}

fn exec(conn: &Connection, sql: &str, p: impl rusqlite::Params) -> Res<i64> {
    conn.execute(sql, p).map(|n| n as i64).map_err(db)
}

pub fn deliver(
    hub: &Hub,
    now: &Now,
    key: Option<&str>,
    transport: &dyn Transport,
    subject: Option<&str>,
) -> Res<Map<String, Value>> {
    deliver_with(hub, now, key, transport, subject, &webhook_post)
}

pub type WebhookPost<'a> = dyn Fn(&str, &[u8]) -> Result<u16, ()> + 'a;
pub fn webhook_url(raw: &str) -> Result<url::Url, String> {
    let url = url::Url::parse(raw).map_err(|_| "the webhook URL must be an https URL")?;
    if url.scheme() != "https" || url.host_str().is_none() {
        return Err("the webhook URL must be an https URL".into());
    }
    Ok(url)
}
pub(crate) fn webhook_post(url: &str, body: &[u8]) -> Result<u16, ()> {
    let cfg = ureq::Agent::config_builder()
        .http_status_as_error(false)
        .max_redirects(0)
        .proxy(None)
        .timeout_global(Some(std::time::Duration::from_secs(10)))
        .build();
    let response = ureq::Agent::new_with_config(cfg)
        .post(url)
        .header("Content-Type", "application/json")
        .send(body)
        .map_err(|_| ())?;
    Ok(response.status().as_u16())
}

pub fn deliver_with(
    hub: &Hub,
    now: &Now,
    key: Option<&str>,
    transport: &dyn Transport,
    subject: Option<&str>,
    post: &WebhookPost<'_>,
) -> Res<Map<String, Value>> {
    let conn = &hub.hub;
    let (mut sent, mut held, mut dropped, mut failed) = (0i64, 0i64, 0i64, 0i64);
    let mut status = "ok".to_string();
    let utc = now.utc();
    let expired = exec(
        conn,
        "UPDATE push_events SET state='expired' WHERE state='queued' AND expires_at <= ?",
        [&utc],
    )?;
    let mut st = conn
        .prepare("SELECT rowid AS n, key, kind, title, body, body_private, url, expires_at, attempts FROM push_events \
                  WHERE state='queued' AND not_before <= ?")
        .map_err(db)?;
    let mut due: Vec<(i64, Due)> = st
        .query_map([&utc], |r| {
            Ok((
                r.get(0)?,
                Due {
                    key: r.get(1)?,
                    kind: r.get(2)?,
                    title: r.get(3)?,
                    body: r.get(4)?,
                    body_private: r.get(5)?,
                    url: r.get(6)?,
                    expires_at: r.get(7)?,
                    attempts: r.get(8)?,
                },
            ))
        })
        .map_err(db)?
        .collect::<Result<_, _>>()
        .map_err(db)?;
    drop(st);
    let prio = |k: &str| match k {
        "test" => 0,
        "bill" => 1,
        _ => 9,
    };
    due.sort_by(|(na, a), (nb, b)| {
        (prio(&a.kind), &a.expires_at, na).cmp(&(prio(&b.kind), &b.expires_at, nb))
    });
    let summary = |sent, held, expired, dropped, failed, status: String| {
        let mut m = Map::new();
        for (k, v) in [
            ("sent", sent),
            ("held", held),
            ("expired", expired),
            ("dropped", dropped),
            ("failed", failed),
        ] {
            m.insert(k.into(), Value::from(v));
        }
        m.insert("status".into(), status.into());
        m
    };
    if due.is_empty() {
        return Ok(summary(0, 0, expired, 0, 0, status));
    }
    let kind = hub.cfg.notifier.trim().to_lowercase();
    let mut hook = None;
    match kind.as_str() {
        "none" => {
            return Ok(summary(
                0,
                due.len() as i64,
                expired,
                0,
                0,
                "no notifier configured (set MONEYHUB_NOTIFIER)".into(),
            ));
        }
        "webhook" => {
            let raw = hub_store::config::secret("MONEYHUB_NOTIFY_WEBHOOK_URL")
                .map_err(|e| PyErr("NotifierError", e))?;
            let Some(raw) = raw else {
                return Ok(summary(
                    0,
                    due.len() as i64,
                    expired,
                    0,
                    0,
                    "MONEYHUB_NOTIFY_WEBHOOK_URL is not set".into(),
                ));
            };
            if let Err(e) = webhook_url(&raw) {
                return Ok(summary(0, due.len() as i64, expired, 0, 0, e));
            }
            hook = Some(raw);
        }
        "webpush" => {}
        _ => {
            return Ok(summary(
                0,
                due.len() as i64,
                expired,
                0,
                0,
                format!("unknown notifier '{kind}'; choose none, webpush or webhook"),
            ));
        }
    }
    let key = key.unwrap_or("");
    if kind == "webpush" {
        if key.is_empty() {
            return Ok(summary(0,due.len() as i64,expired,0,0,"no key: MONEYHUB_VAPID_KEY (or MONEYHUB_VAPID_KEY_FILE) was not handed to the sender".into()));
        }
        let public = match webpush::public_from_private(key) {
            Ok(p) => p,
            Err(e) => {
                return Ok(summary(
                    0,
                    due.len() as i64,
                    expired,
                    0,
                    0,
                    format!("bad key: {e}"),
                ));
            }
        };
        let stored = public_key(&hub.cfg.data_dir);
        if stored.as_deref() != Some(public.as_str()) {
            write_public_key(&hub.cfg.data_dir, &public)
                .map_err(|e| PyErr("OSError", e.to_string()))?;
            if stored.is_some() {
                status = "key changed: devices must turn notifications on again".into();
            }
        }
        dropped += exec(
            conn,
            "DELETE FROM push_subscriptions WHERE vapid_pub != ?",
            [&public],
        )?;
    }
    let p = prefs(conn)?;
    let midnight = app::utc_iso(now.at(0));
    let mut room = CAP_PER_DAY
        - count(
            conn,
            "SELECT count(*) FROM push_events WHERE state='sent' AND kind != 'test' AND sent_at >= ?",
            [&midnight],
        )?;
    let subject = subject.unwrap_or(webpush::DEFAULT_SUB);
    for (_, ev) in &due {
        if ev.kind != "test" {
            if quiet(now) {
                held += 1;
                continue;
            }
            if p.get(&ev.kind) != Some(&Value::Bool(true)) {
                exec(
                    conn,
                    "UPDATE push_events SET state='off' WHERE key=?",
                    [&ev.key],
                )?;
                continue;
            }
            if room <= 0 {
                held += 1;
                continue;
            }
        }
        if kind == "webpush"
            && !conn
                .query_row("SELECT EXISTS(SELECT 1 FROM push_subscriptions)", [], |r| {
                    r.get::<_, bool>(0)
                })
                .map_err(db)?
        {
            exec(
                conn,
                "UPDATE push_events SET state='no-device' WHERE key=?",
                [&ev.key],
            )?;
            continue;
        }
        let expires = views::dt::Dt::parse(&ev.expires_at)
            .ok_or_else(|| PyErr("ValueError", "expires_at".into()))?;
        let left_us = crate::clock::unix_us(&expires) - now.unix_us;
        let ttl = (left_us / 1_000_000).clamp(60, webpush::TTL_S);
        let body = if p["names"] != Value::Bool(true) {
            "A money update is ready. Open Plainbook to review it."
        } else if p["amounts"] == Value::Bool(true) {
            &ev.body
        } else {
            &ev.body_private
        };
        let url = if p["names"] == Value::Bool(true) { ev.url.as_str() } else { "#/home" };
        let payload =
            json!({"title": ev.title, "body": body, "url": url, "tag": ev.kind, "ts": utc});
        let mut delivered = false;
        let retry;
        if let Some(hook) = &hook {
            let body =
                views::json::dumps_spaced(&json!({"title":ev.title,"body":body,"url":url}));
            match post(hook, body.as_bytes()) {
                Ok(code) => {
                    delivered = (200..300).contains(&code);
                    retry = code == 429 || code >= 500;
                }
                Err(()) => retry = true,
            }
        } else {
            let result = crate::notifier::send_devices(
                conn,
                &payload,
                key,
                subject,
                crate::notifier::Options {
                    ttl,
                    topic: Some(&ev.kind),
                    last_ok_at: Some(&utc),
                },
                transport,
            )?;
            delivered = result.delivered;
            retry = result.retry;
            dropped += result.dropped;
        }
        if delivered {
            exec(
                conn,
                "UPDATE push_events SET state='sent', sent_at=?, attempts=attempts+1 WHERE key=?",
                [&utc, &ev.key],
            )?;
            sent += 1;
            if ev.kind != "test" {
                room -= 1;
            }
        } else if retry && ev.attempts + 1 < RETRIES {
            exec(
                conn,
                "UPDATE push_events SET attempts=attempts+1 WHERE key=?",
                [&ev.key],
            )?;
            held += 1;
        } else {
            exec(
                conn,
                "UPDATE push_events SET state='failed', attempts=attempts+1 WHERE key=?",
                [&ev.key],
            )?;
            failed += 1;
        }
    }
    Ok(summary(sent, held, expired, dropped, failed, status))
}

#[derive(Clone, Copy, PartialEq)]
pub enum Phase {
    All,
    Queue,
    Deliver,
}

pub fn run(
    hub: &mut Hub,
    now: &Now,
    key: Option<&str>,
    transport: &dyn Transport,
    subject: Option<&str>,
    phase: Phase,
) -> Res<Map<String, Value>> {
    let mut res = Map::new();
    res.insert("at".into(), now.utc().into());
    let mut step = || -> Res<()> {
        if phase != Phase::Deliver {
            res.extend(queue(hub, now)?);
        }
        if phase != Phase::Queue {
            res.extend(deliver(hub, now, key, transport, subject)?);
        }
        let due = count(
            &hub.hub,
            "SELECT count(*) FROM push_events WHERE state='queued' AND not_before <= ?",
            [now.utc()],
        )?;
        res.insert("due".into(), due.into());
        Ok(())
    };
    let outcome = step();
    if let Err(e) = &outcome {
        res.insert("status".into(), format!("error: {}", e.0).into());
    }
    if phase == Phase::Deliver {
        let prev = app::get_setting(&hub.hub, "push.last_run")
            .ok()
            .flatten()
            .and_then(|s| serde_json::from_str::<Value>(&s).ok());
        if let Some(Value::Object(prev)) = prev
            && let Some(at) = prev
                .get("at")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            && let Some(at) = views::dt::Dt::parse(at)
            && (crate::clock::unix_us(&at) - now.unix_us).abs() < 600_000_000
        {
            let mut merged = prev;
            merged.extend(std::mem::take(&mut res));
            res = merged;
        }
    }
    app::set_setting(
        &hub.hub,
        "push.last_run",
        &views::json::dumps_spaced(&Value::Object(res.clone())),
    )
    .map_err(db)?;
    outcome.map(|()| res)
}

fn cfg() -> Res<Cfg> {
    Ok(Cfg::from_env()?)
}

pub fn cli(args: &[String]) -> i32 {
    let phase = match args {
        [] => Phase::All,
        [a] if a == "--queue" => Phase::Queue,
        [a] if a == "--deliver" => Phase::Deliver,
        [a, b] if a == b && (a == "--queue" || a == "--deliver") => {
            if a == "--queue" {
                Phase::Queue
            } else {
                Phase::Deliver
            }
        }
        [a, b] if (a == "--queue" || a == "--deliver") && (b == "--queue" || b == "--deliver") => {
            return crate::usage(
                "push-run",
                &format!("argument {b}: not allowed with argument {a}"),
            );
        }
        _ => {
            return crate::usage(
                "push-run",
                &format!("unrecognized arguments: {}", args.join(" ")),
            );
        }
    };
    let go = || -> Res<Map<String, Value>> {
        let now = Now::from_env().map_err(|e| PyErr("ValueError", e))?;
        let mut hub = Hub::open(cfg()?)?;
        let key = hub_store::config::secret("MONEYHUB_VAPID_KEY")?;
        let subject = hub_store::config::secret("MONEYHUB_PUSH_SUB")?;
        run(
            &mut hub,
            &now,
            key.as_deref(),
            &webpush::Https,
            subject.as_deref(),
            phase,
        )
    };
    match go() {
        Ok(res) => {
            println!("{}", views::json::dumps_spaced(&Value::Object(res.clone())));
            if phase == Phase::Queue {
                println!(
                    "due={}",
                    res.get("due").and_then(Value::as_i64).unwrap_or(0)
                );
            }
            0
        }
        Err(e) => {
            eprintln!("{e}");
            1
        }
    }
}

/// Only the settings lines go to stdout, so `>>` can add them to the settings file; the rest is said on stderr.
fn generate_key_cli(data_dir: &Path, key_set: bool) -> i32 {
    if key_set {
        eprintln!("STOP: a push key is already set (MONEYHUB_VAPID_KEY). To use it, run `plainbook push-key --write-public`");
        return 1;
    }
    let file = data_dir.join(PUBLIC_FILE);
    if file.exists() {
        eprintln!(
            "STOP: this Plainbook already has a push key, so its settings need the MONEYHUB_VAPID_KEY made with it. \
             If that is lost, delete {} and run this again; every phone must then turn notifications on again",
            file.display()
        );
        return 1;
    }
    let (private, public) = webpush::generate_key();
    if let Err(e) = hub_store::hubdb::private_dir(data_dir) {
        eprintln!("{e}");
        return 1;
    }
    let lines = format!("\n# Phone alerts. Keep this key private.\nMONEYHUB_NOTIFIER=webpush\nMONEYHUB_VAPID_KEY={private}\n");
    let mut out = std::io::stdout().lock();
    if let Err(e) = std::io::Write::write_all(&mut out, lines.as_bytes()).and_then(|()| std::io::Write::flush(&mut out)) {
        eprintln!("STOP: could not write the key: {e}. Remove any MONEYHUB_VAPID_KEY line it left in your settings file, then run this again");
        return 1;
    }
    if let Err(e) = write_public_key(data_dir, &public) {
        eprintln!("STOP: the key is made, but its public half could not be saved in {}: {e}. Fix that, restart Plainbook, then run `plainbook push-key --write-public`", data_dir.display());
        return 1;
    }
    eprintln!("{GENERATED}");
    if let Some(old) = std::env::var("MONEYHUB_NOTIFIER").ok().filter(|v| !matches!(v.as_str(), "" | "none" | "webpush")) {
        eprintln!("This replaces MONEYHUB_NOTIFIER={old}: your reminders go to your phone instead.");
    }
    0
}

const GENERATED: &str = "Made a push key for phone alerts. Next:
1. Put the two MONEYHUB_ lines in your settings file: ~/.config/plainbook/plainbook.env after a one-line install,
   .env with Docker. If you ended this command with >> and that file, they are there already.
2. Restart Plainbook: plainbook restart (with Docker: docker compose up -d).
3. Open Plainbook on your phone and turn on notifications in Settings.";

pub fn push_key_cli(args: &[String]) -> i32 {
    let generate = args == ["--generate"];
    if !generate && args != ["--write-public"] {
        return crate::usage(
            "push-key",
            if args.is_empty() {
                "one of the arguments --generate --write-public is required"
            } else {
                "unrecognized arguments"
            },
        );
    }
    let cfg = match cfg() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("{e}");
            return 1;
        }
    };
    if let Err(e) = app::check_private_dir(&cfg.data_dir) {
        eprintln!("{e}");
        return 1;
    }
    let key = match hub_store::config::secret("MONEYHUB_VAPID_KEY") {
        Ok(k) => k,
        Err(e) => {
            eprintln!("STOP: {e}");
            return 1;
        }
    };
    if generate {
        return generate_key_cli(&cfg.data_dir, key.is_some());
    }
    let Some(key) = key else {
        println!("STOP: MONEYHUB_VAPID_KEY (or MONEYHUB_VAPID_KEY_FILE) is not set. Make a key with `plainbook push-key --generate`");
        return 1;
    };
    match webpush::public_from_private(&key) {
        Err(e) => {
            println!("STOP: {e}");
            1
        }
        Ok(public) => match write_public_key(&cfg.data_dir, &public) {
            Ok(()) => {
                println!(
                    "public key written to {}",
                    cfg.data_dir.join(PUBLIC_FILE).display()
                );
                0
            }
            Err(e) => {
                eprintln!("{e}");
                1
            }
        },
    }
}
