use hub_store::config::Config;
use platform::intake::{parsers::Options, pipeline, watch};
use serde_json::Value;
use std::{collections::BTreeMap, fs, os::unix::fs::DirBuilderExt, path::Path};
use views::py::Get;

/// A refusal that names its file: several files can go in one command.
fn refusal(path: &str, message: &str) -> String {
    let reason = message.strip_prefix("intake: ").unwrap_or(message);
    let reason = reason.split(" (os error").next().unwrap_or(reason);
    format!("{path}: {reason}")
}
pub fn run(argv: &[String]) -> i32 {
    let mut flags = BTreeMap::<String, String>::new();
    let mut files = vec![];
    let mut i = 1;
    while i < argv.len() {
        let arg = &argv[i];
        if arg == "--" {
            files.extend(argv[i + 1..].iter().cloned());
            break;
        }
        if ["--help", "-h"].contains(&arg.as_str()) {
            println!(
                "usage: plainbook intake [FILE ...] [--retry SHA] [--watch DIR] [--account ID] [--institution NAME] [--currency ISO] [--preset NAME]"
            );
            return 0;
        }
        if let Some(option) = arg.strip_prefix("--") {
            let (key, inline) = option
                .split_once('=')
                .map_or((option, None), |(k, v)| (k, Some(v)));
            if ![
                "retry",
                "watch",
                "account",
                "institution",
                "currency",
                "preset",
            ]
            .contains(&key)
            {
                eprintln!("plainbook: error: unrecognized argument --{key}");
                return 2;
            }
            let value = if let Some(v) = inline {
                v.to_string()
            } else {
                i += 1;
                let Some(v) = argv.get(i).filter(|v| !v.starts_with("--")) else {
                    eprintln!("plainbook: error: --{key} needs a value");
                    return 2;
                };
                v.clone()
            };
            flags.insert(key.into(), value);
        } else if arg.starts_with('-') {
            eprintln!("plainbook: error: unrecognized argument {arg}");
            return 2;
        } else {
            files.push(arg.clone());
        }
        i += 1;
    }
    if files.is_empty() && !flags.contains_key("retry") && !flags.contains_key("watch") {
        println!("STOP: intake needs FILE... or --retry SHA");
        return 1;
    }
    let result = (|| -> Result<i32, String> {
        let cfg = Config::from_env()?;
        hub_store::config::check_private_dir(&cfg.data_dir)?;
        let options = Options {
            account: flags.get("account").cloned(),
            institution: flags.get("institution").cloned(),
            currency: flags.get("currency").cloned(),
            preset: flags.get("preset").cloned(),
            grammar: std::env::var("MONEYHUB_RECEIPT_GRAMMAR").ok(),
        };
        let conn = platform::backup::open_hub(&cfg)?;
        let mut host = platform::plugins::Host::start(&cfg, &[]);
        if let Some(folder) = flags.get("watch") {
            crate::oss_cli::signals();
            let folder = Path::new(folder);
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(folder)
                .map_err(|e| e.to_string())?;
            let mut seen = watch::Seen::new();
            while crate::oss_cli::stopped() == 0 {
                let _held =
                    hub_store::heavylock::hold(&cfg.data_dir, true).map_err(|e| e.to_string())?;
                let events = watch::scan(&conn, &cfg, &mut host, folder, &mut seen, &options)
                    .map_err(|e| e.to_string())?;
                drop(_held);
                for event in events {
                    if !event.at("exception").is_null() {
                        println!(
                            "intake: {} failed: {}: {}",
                            event.s("name"),
                            event.s("exception"),
                            event.s("error").chars().take(240).collect::<String>()
                        );
                    } else {
                        println!("intake: {} {}", event.s("name"), event.s("status"));
                        if let Some(error) = event.get("archive_error") {
                            println!(
                                "intake: {} was loaded but could not be moved: {}",
                                event.s("name"),
                                error.as_str().unwrap_or("OSError")
                            );
                        }
                    }
                }
                crate::oss_cli::pause(5);
            }
            let signal = crate::oss_cli::stopped();
            return Ok(if signal == libc::SIGINT {
                0
            } else {
                128 + signal
            });
        }
        let _held = hub_store::heavylock::hold(&cfg.data_dir, true).map_err(|e| e.to_string())?;
        let mut results = vec![];
        let mut refused = vec![];
        if let Some(sha) = flags.get("retry") {
            match pipeline::retry(&conn, &cfg, &mut host, sha, &options) {
                Ok(result) => results.push(result),
                Err(e) => refused.push(e.message),
            }
        }
        for path in &files {
            match pipeline::ingest(&conn, &cfg, &mut host, Path::new(path), None, &options) {
                Ok(result) => results.push(result),
                Err(e) => refused.push(refusal(path, &e.message)),
            }
        }
        for result in &results {
            if let Some(errors) = result.at("refused").as_array() {
                refused.extend(errors.iter().filter_map(Value::as_str).map(str::to_string));
            }
        }
        let count = |status: &str| results.iter().filter(|r| r.s("status") == status).count();
        let sum = |key: &str| results.iter().map(|r| r.i(key)).sum::<i64>();
        let entries: usize = results
            .iter()
            .filter_map(|r| r.at("entries").as_array())
            .map(Vec::len)
            .sum();
        println!(
            "intake: files={} entries={entries} loaded={} parsed={} unsupported={} failed={} needs_manual={} refused={} added={} transactions={} rows={} already={}",
            files.len(),
            count("loaded"),
            count("parsed"),
            count("unsupported"),
            count("failed"),
            count("needs_manual"),
            refused.len(),
            sum("added"),
            sum("transactions"),
            sum("rows"),
            results
                .iter()
                .filter(|r| r.at("duplicate").as_bool() == Some(true))
                .count()
        );
        for result in &results {
            let name = result
                .at("name")
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| &result.s("sha")[..16]);
            if result.s("status") == "parsed" {
                println!(
                    "intake: {name} parsed: documents={} parser={}",
                    result.i("documents"),
                    result.s("parser")
                );
            }
        }
        for result in &results {
            let name = result
                .at("name")
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| &result.s("sha")[..16]);
            if !result.at("preset").is_null() {
                println!(
                    "intake: {name} preset={} (unverified layout)",
                    result.s("preset")
                );
            }
            if result.s("status") == "loaded" && !result.s("parser").is_empty() {
                println!(
                    "intake: {name} loaded: parser={}{}",
                    result.s("parser"),
                    if result.at("synthetic").as_bool() == Some(true) {
                        " (synthetic layout)"
                    } else {
                        ""
                    }
                );
            }
        }
        for result in &results {
            if result.s("status") == "needs_manual" {
                println!(
                    "intake: {} needs_manual: {}",
                    result.s("name"),
                    result.s("error")
                );
            }
        }
        for result in results.iter().filter(|r| ["failed", "unsupported"].contains(&r.s("status"))) {
            let name = Some(result.s("name")).filter(|s| !s.is_empty()).unwrap_or_else(|| &result.s("sha")[..16]);
            let why = match (result.s("status"), result.s("error")) {
                ("unsupported", _) => "no layout Plainbook knows fits this file",
                (_, "") => "no reason was kept",
                (_, why) => why,
            };
            println!("intake: {name} {}: {why}", result.s("status"));
        }
        for message in &refused {
            eprintln!("STOP: {message}");
        }
        Ok(if !refused.is_empty() || count("failed") > 0 {
            1
        } else {
            0
        })
    })();
    match result {
        Ok(code) => code,
        Err(error) => {
            println!("STOP: {error}");
            1
        }
    }
}
