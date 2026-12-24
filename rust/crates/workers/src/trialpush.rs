use crate::app::{self, Cfg};
use money_core::Day;
use serde_json::{Map, Value, json};
use std::path::Path;
use views::py::Get;

const MILESTONES: [(&str, i64, i64); 2] = [("7d", 2, 7), ("1d", 0, 1)];
const STATE_FILE: &str = "trial-push.json";
const QUIET_FROM: i64 = 22;
const QUIET_UNTIL: i64 = 7;

pub struct Due {
    pub key: String,
    pub title: String,
    pub body: String,
}

fn day(v: &Value) -> Option<Day> {
    let s = match v {
        Value::Null => return None,
        Value::String(s) if s.is_empty() => return None,
        Value::String(s) => s.clone(),
        other => other.to_string(),
    };
    Day::parse_iso(&s.chars().take(10).collect::<String>()).ok()
}

pub fn due(rows: &[Value], today: Day, sent: &Map<String, Value>) -> Vec<Due> {
    let mut out = vec![];
    for r in rows {
        let Some(ends) = day(r.at("trial_ends_on")) else {
            continue;
        };
        let active = r.get("active").is_none_or(views::py::truthy);
        if r.s("trial_state") != "confirmed" || r.s("state") != "confirmed" || !active {
            continue;
        }
        let left = ends.days_since(today);
        let id = r.at("id");
        for (name, lo, hi) in MILESTONES {
            let key = format!("{id}:{}:{name}", ends.iso());
            if (lo..=hi).contains(&left) && !sent.contains_key(&key) {
                let when = match left {
                    0 => "today".to_string(),
                    1 => "tomorrow".to_string(),
                    _ => views::fmt_day(ends),
                };
                out.push(Due {
                    key,
                    title: format!("Free trial ends {when}"),
                    body: format!(
                        "{}: the free trial ends {}. Cancel before then if you don't want it.",
                        r.s("label"),
                        views::fmt_day(ends)
                    ),
                });
                break;
            }
        }
    }
    out
}

fn read_state(path: &Path) -> Map<String, Value> {
    match std::fs::read(path)
        .ok()
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
    {
        Some(Value::Object(mut o)) if o.get("sent").is_some_and(Value::is_object) => {
            match o.remove("sent") {
                Some(Value::Object(sent)) => sent,
                _ => Map::new(),
            }
        }
        _ => Map::new(),
    }
}

fn write_state(path: &Path, sent: &Map<String, Value>, today: Day) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
    let floor = today.add_days(-60).unwrap_or(today);
    let keep: Map<String, Value> = sent
        .iter()
        .filter(|(k, _)| {
            k.split(':')
                .nth(1)
                .and_then(|d| day(&Value::from(d)))
                .unwrap_or(today)
                >= floor
        })
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let tmp = std::path::PathBuf::from(format!("{}.tmp", path.display()));
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&tmp)?;
    f.write_all(views::json::dumps_spaced(&json!({"sent": keep})).as_bytes())?;
    drop(f);
    std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600))?;
    std::fs::rename(&tmp, path)
}

pub fn run(
    rows: &[Value],
    data_dir: &Path,
    now: &views::dt::Dt,
    send: &mut dyn FnMut(&Due) -> Result<bool, crate::PyErr>,
    dry_run: bool,
) -> Result<Map<String, Value>, crate::PyErr> {
    let path = data_dir.join(STATE_FILE);
    let mut sent = read_state(&path);
    let today = Day::from_ordinal(now.ord as i32).expect("a clock date");
    let hour = now.us / 3_600_000_000;
    let pending = due(rows, today, &sent);
    let trials = rows
        .iter()
        .filter(|r| r.s("trial_state") == "confirmed" && r.s("state") == "confirmed")
        .count();
    let quiet = !(QUIET_UNTIL..QUIET_FROM).contains(&hour);
    let (mut n_sent, mut failed) = (0, 0);
    if !(dry_run || quiet || pending.is_empty()) {
        let stamp = now.drop_micros().isoformat();
        let save = |sent: &Map<String, Value>| write_state(&path, sent, today).map_err(|e| crate::PyErr("OSError", e.to_string()));
        for ev in &pending {
            sent.insert(ev.key.clone(), stamp.clone().into());
            save(&sent)?; // first, or a notice that cannot be recorded would go out again at every run
            let ok = send(ev);
            if matches!(ok, Ok(true)) {
                n_sent += 1;
            } else {
                sent.remove(&ev.key);
                save(&sent)?;
                ok?;
                failed += 1;
            }
        }
    }
    Ok(crate::obj(
        json!({"trials": trials, "due": pending.len(), "sent": n_sent, "failed": failed, "quiet": quiet, "dry_run": dry_run}),
    ))
}

pub fn cli(args: &[String]) -> i32 {
    cli_inner(args, false)
}

pub fn cli_app(args: &[String]) -> i32 {
    cli_inner(args, true)
}

fn confirmed(conn: &rusqlite::Connection) -> Result<Vec<Value>, String> {
    rebuild::store::rows(
        conn,
        "SELECT id, label, state, active, trial_state, trial_ends_on FROM bills WHERE trial_state='confirmed' AND active=1",
        [],
    )
    .map_err(|e| e.to_string())
}

fn deliver(
    cfg: &Cfg,
    conn: &rusqlite::Connection,
    rows: &[Value],
    now: &views::dt::Dt,
    dry_run: bool,
) -> Result<Map<String, Value>, String> {
    let mut notifier = crate::notifier::Sender::from_config(cfg, conn).map_err(|e| format!("STOP: {e}"))?;
    let no_notifier = notifier.name == "none";
    let click = std::env::var("MONEYHUB_APP_URL")
        .ok()
        .filter(|s| !s.is_empty())
        .map(|a| format!("{}/#/recurring", a.trim_end_matches('/')));
    let mut send = |ev: &Due| {
        notifier.send_with(
            &ev.title,
            &ev.body,
            click.as_deref(),
            &crate::webpush::Https,
            &crate::notify::webhook_post,
        )
    };
    let mut res = run(rows, &cfg.data_dir, now, &mut send, dry_run || no_notifier).map_err(|e| e.to_string())?;
    if no_notifier {
        res.insert("notifier".into(), Value::from("none"));
    }
    Ok(res)
}

/// The background job's notice, a week before a free trial ends. The evening bill reminder covers the day before.
/// Gives how many were sent and how many failed.
pub fn week_before(cfg: &Cfg, conn: &rusqlite::Connection, now: &views::dt::Dt) -> Result<(i64, i64), String> {
    let prefs = crate::notify::prefs(conn).map_err(|e| e.to_string())?;
    if !prefs.get("bill").is_some_and(views::py::truthy) {
        return Ok((0, 0));
    }
    let (_, from, to) = MILESTONES[0];
    let today = Day::from_ordinal(now.ord as i32).expect("a clock date");
    let mut rows = confirmed(conn)?;
    rows.retain(|r| day(r.at("trial_ends_on")).is_some_and(|ends| (from..=to).contains(&ends.days_since(today))));
    if rows.is_empty() {
        return Ok((0, 0));
    }
    if !prefs.get("names").is_some_and(views::py::truthy) {
        for r in &mut rows {
            r["label"] = json!("A subscription");
        }
    }
    let res = deliver(cfg, conn, &rows, now, false)?;
    Ok((res["sent"].as_i64().unwrap_or(0), res["failed"].as_i64().unwrap_or(0)))
}

fn cli_inner(args: &[String], migrate: bool) -> i32 {
    let (mut dry_run, mut now_arg) = (false, None);
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--dry-run" => dry_run = true,
            "--now" => match it.next() {
                Some(v) => now_arg = Some(v.clone()),
                None => return crate::usage("trial-push", "argument --now: expected one argument"),
            },
            s if s.starts_with("--now=") => now_arg = Some(s[6..].to_string()),
            other => {
                return crate::usage("trial-push", &format!("unrecognized arguments: {other}"));
            }
        }
    }
    let go = || -> Result<i32, String> {
        let cfg = Cfg::from_env()?;
        app::check_private_dir(&cfg.data_dir)?;
        let conn = if migrate {
            hub_store::hubdb::open(&cfg.hub_db(), true)?
        } else {
            app::open_app(&cfg.hub_db())?
        };
        let rows = confirmed(&conn)?;
        let now = match &now_arg {
            Some(s) => views::dt::Dt::parse(s)
                .ok_or_else(|| format!("ValueError: Invalid isoformat string: '{s}'"))?,
            None => crate::clock::Now::system().naive(),
        };
        let res = match deliver(&cfg, &conn, &rows, &now, dry_run) {
            Err(e) if e.starts_with("STOP: ") => {
                println!("{e}");
                return Ok(1);
            }
            other => other?,
        };

        println!(
            "trial-push {}",
            views::json::dumps_spaced(&Value::Object(res.clone()))
        );
        Ok(if res["failed"] != json!(0) { 1 } else { 0 })
    };
    go().unwrap_or_else(|e| {
        eprintln!("{e}");
        1
    })
}
