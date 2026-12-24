use hub_store::config::Config;
use serde_json::{Value, json};
use views::py::Get;

fn jobs(cfg: &Config, names: &str, interval: Option<i64>) -> Result<Vec<(String, f64)>, String> {
    let mut jobs = Vec::new();
    for name in names.split(',').map(str::trim).filter(|s| !s.is_empty()) {
        let every = match name {
            "sync" => {
                if cfg.bank_source.as_deref() == Some("simplefin") {
                    14400
                } else {
                    1800
                }
            }
            "push" => 300,
            "receipts" => 1800,
            "backup" | "audit" => 86400,
            "uploads" => 5,
            _ => {
                return Err(format!(
                    "unknown job '{name}': use sync, push, receipts, backup, audit or uploads"
                ));
            }
        };
        if name == "sync" && cfg.bank_source.is_none() || name == "receipts" && !cfg.receipts {
            continue;
        }
        jobs.push((
            name.to_string(),
            interval.filter(|&n| n != 0).unwrap_or(every) as f64,
        ));
    }
    Ok(jobs)
}
fn run_job(cfg: &Config, name: &str) -> Result<Value, String> {
    match name {
        "sync" => {
            let (row, source) = crate::oss_jobs::sync(cfg, None)?;
            if !source {
                return Ok(json!({"state":"skipped"}));
            }
            let mut result = json!({"state":if ["done","skipped"].contains(&row.s("state")){"ok"}else{"failed"},"error":row.at("error")});
            for key in ["added", "modified", "removed"] {
                if let Some(n) = row.get(key) {
                    result[key] = n.clone();
                }
            }
            Ok(result)
        }
        "backup" => {
            let dir = cfg.data_dir.join("backups");
            let made = platform::backup::create_paths(&platform::backup::Paths::configured(cfg), Some(&dir), true, None, None)?;
            let kept = platform::backup::prune(&dir, 7, 4)?;
            Ok(
                json!({"bytes":made.at("bytes"),"checkpoint":made.at("checkpoint"),"kept":kept.at("kept").as_array().map_or(0,Vec::len),"removed":kept.at("removed").as_array().map_or(0,Vec::len)}),
            )
        }
        "push" => {
            let _hub = crate::hub::Hub::open(cfg.clone())?;
            drop(_hub);
            let mut hub = workers::hub::Hub::open(cfg.clone()).map_err(|e| e.to_string())?;
            let key = hub_store::config::secret("MONEYHUB_VAPID_KEY")?;
            let subject = hub_store::config::secret("MONEYHUB_PUSH_SUB")?;
            let row = workers::notify::run(
                &mut hub,
                &workers::clock::Now::system(),
                key.as_deref(),
                &workers::webpush::Https,
                subject.as_deref(),
                workers::notify::Phase::All,
            )
            .map_err(|e| e.to_string())?;
            let (trials, trials_failed) = workers::trialpush::week_before(cfg, &hub.hub, &workers::clock::Now::system().naive())?;
            let mut out: serde_json::Map<_, _> = row
                .into_iter()
                .filter(|(k, _)| ["sent", "held", "failed", "due", "status"].contains(&k.as_str()))
                .collect();
            out.insert("failed".into(), json!(out.get("failed").and_then(Value::as_i64).unwrap_or(0) + trials_failed));
            if trials > 0 {
                out.insert("trials".into(), trials.into());
            }
            Ok(Value::Object(out))
        }
        "audit" => {
            let hub = crate::hub::Hub::open(cfg.clone())?;
            let pruned = platform::agents::prune(&hub.hub, cfg.agent_audit_days)?;
            Ok(json!({"pruned":pruned,"chain":true}))
        }
        "uploads" => platform::intake::uploads::run(cfg),
        "receipts" => {
            let conn = platform::backup::open_hub(cfg)?;
            let _held =
                hub_store::heavylock::hold(&cfg.data_dir, true).map_err(|e| e.to_string())?;
            let rows = views::db::rows(&conn, "SELECT * FROM taxonomy ORDER BY sort,label", [])
                .map_err(|e| e.to_string())?
                .into_iter()
                .map(Value::Object)
                .collect::<Vec<_>>();
            let tax = receipts::tax::Tax::from_rows(&rows);
            let bank = hub_store::source::connect_ro(&cfg.money_db)
                .ok()
                .and_then(|bank| rebuild::bank_view(&bank, &conn).ok());
            let cat = receipts::categorize::run_all(&conn, &tax, bank.as_deref())
                .map_err(|e| format!("{e:?}"))?;
            let matched =
                workers::syncer::match_bank(&conn, &cfg.money_db).map_err(|e| e.to_string())?;
            Ok(
                json!({"receipts":cat.i("receipts_changed"),"lines":cat.i("lines_changed"),"matched":matched.as_object().into_iter().flatten().filter_map(|(_,v)|v.as_i64()).sum::<i64>()}),
            )
        }
        _ => Err("unknown job".into()),
    }
}
pub fn run(argv: &[String]) -> i32 {
    let result = (|| -> Result<i32, String> {
        let (mut once, mut dry, mut names, mut interval) = (
            false,
            false,
            "sync,push,receipts,backup,audit,uploads".to_string(),
            None,
        );
        let mut args = argv[1..].iter();
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--once" => once = true,
                "--dry-run" => dry = true,
                "--jobs" => names = args.next().ok_or("--jobs needs a value")?.clone(),
                "--interval" => {
                    interval = Some(
                        args.next()
                            .ok_or("--interval needs an integer")?
                            .parse::<i64>()
                            .map_err(|_| "--interval needs an integer")?,
                    )
                }
                "-h" | "--help" => {
                    println!(
                        "usage: plainbook schedule [--once] [--dry-run] [--jobs sync,push,receipts,backup,audit,uploads] [--interval SECONDS]"
                    );
                    return Ok(0);
                }
                _ => return Err(format!("unrecognized argument {arg}")),
            }
        }
        let cfg = Config::from_env()?;
        hub_store::config::check_private_dir(&cfg.data_dir)?;
        let jobs = jobs(&cfg, &names, interval)?;
        if jobs.is_empty() {
            println!(
                "{}",
                if once || dry {
                    "nothing to schedule: set MONEYHUB_BANK_SOURCE or MONEYHUB_RECEIPTS=1"
                } else {
                    "scheduler: nothing to schedule yet (set MONEYHUB_BANK_SOURCE or MONEYHUB_RECEIPTS=1); idling"
                }
            );
        }
        crate::oss_cli::signals();
        loop {
            let rows = platform::scheduler::run_due(
                &jobs,
                &cfg.data_dir,
                "schedule.json",
                None,
                dry,
                |name| run_job(&cfg, name).map_err(Into::into),
            )?;
            let mut failed = false;
            for (name, row) in rows.as_object().into_iter().flatten() {
                failed |= row.s("state") == "failed";
                if once || dry {
                    println!("{name}: {}", views::json::dumps_spaced(row));
                } else if row.s("state") != "wait" && !(row.s("state") == "ok" && row.at("files") == &json!(0)) {
                    println!(
                        "scheduler: {name} {}{}",
                        row.s("state"),
                        row.at("error")
                            .as_str()
                            .map_or(String::new(), |e| format!(" ({e})"))
                    );
                }
            }
            if once || dry {
                return Ok(i32::from(failed));
            }
            use std::io::Write;
            let _ = std::io::stdout().flush();
            crate::oss_cli::pause(5);
            if crate::oss_cli::stopped() != 0 {
                return Ok(if crate::oss_cli::stopped() == libc::SIGINT {
                    0
                } else {
                    128 + crate::oss_cli::stopped()
                });
            }
        }
    })();
    match result {
        Ok(code) => code,
        Err(e) => {
            println!("STOP: {e}");
            1
        }
    }
}
