//! Bank files uploaded in the app. The web server drops them in an inbox folder; the jobs worker
//! imports them with the intake pipeline (or the server does, when no worker is running) and leaves a
//! small result the app reads back.
use super::{
    catalog::{Catalog, Limits},
    parsers::Options,
    pipeline,
};
use crate::{link_job::write_json, plugins::Host};
use hub_store::config::Config;
use serde_json::{Value, json};
use std::{
    fs,
    io::Read,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};
use views::py::Get;

pub const INBOX: &str = "file-uploads";
pub const PATH: &str = "/api/files/upload";
pub const HEAD: usize = 1024;
const KINDS: [&str; 3] = ["csv", "ofx", "qfx"];
const KEEP: Duration = Duration::from_secs(86400);
const BINARY: [&[u8]; 4] = [b"%PDF-", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff"];
const LAYOUT: &str = "We couldn't tell how this CSV is laid out. Choose your bank's layout and try again.";
const WRONG_LAYOUT: &str = "That layout doesn't fit this file. Try another one.";
const NOT_OFX: &str = "This file couldn't be read as a bank statement. Check that it's the OFX or QFX file from your bank.";
const NOT_BANK: &str = "This doesn't look like a bank statement.";
const LOST: &str = "The upload didn't arrive whole. Try again.";
const INTAKE_ERRORS: [&str; 4] = ["IntakeError", "UnsupportedFile", "LimitExceeded", "UnsafeArchive"];

pub fn inbox(data_dir: &Path) -> PathBuf {
    data_dir.join(INBOX)
}

pub fn kind(name: &str) -> Option<&'static str> {
    let ext = Path::new(name).extension()?.to_str()?.to_lowercase();
    KINDS.into_iter().find(|k| *k == ext)
}

fn clean_name(name: &str) -> String {
    let base = Path::new(name).file_name().and_then(|s| s.to_str()).unwrap_or("");
    let base = base.chars().filter(|c| !c.is_control()).collect::<String>();
    let base = base.trim().chars().collect::<Vec<_>>();
    base[base.len().saturating_sub(120)..].iter().collect()
}

pub fn preset_names() -> Vec<String> {
    let presets: Value = serde_json::from_str(include_str!("../presets.json")).unwrap_or_default();
    presets.as_array().into_iter().flatten().map(|p| p.s("name").to_string()).collect()
}

/// The start of an upload must be text, and an OFX or QFX file must say OFX near its top.
pub fn head_ok(ext: &str, head: &[u8]) -> bool {
    if head.contains(&0) || BINARY.iter().any(|magic| head.starts_with(magic)) {
        return false;
    }
    ext == "csv" || head.to_ascii_uppercase().windows(3).any(|w| w == b"OFX")
}

/// Hands a fully received `<id>.part` to the jobs worker.
pub fn queue(data_dir: &Path, id: &str, name: &str, preset: Option<&str>, account: Option<&str>) -> Result<(), String> {
    // A checkpoint must see both the payload and its request, or neither.
    let _publish = hub_store::heavylock::shared_file(&data_dir.join("uploads.lock"), true)
        .map_err(|e| e.to_string())?;
    let dir = inbox(data_dir);
    fs::rename(dir.join(format!("{id}.part")), dir.join(format!("{id}.upload"))).map_err(|e| e.to_string())?;
    write_json(&dir.join(format!("{id}.request.json")), &json!({"name": clean_name(name), "preset": preset, "account": account}))
}

fn is_id(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub fn status(data_dir: &Path, id: &str) -> Option<Value> {
    if !is_id(id) {
        return None;
    }
    let dir = inbox(data_dir);
    if let Some(done) = fs::read(dir.join(format!("{id}.result.json")))
        .ok()
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
    {
        return Some(done);
    }
    dir.join(format!("{id}.request.json"))
        .exists()
        .then(|| json!({"id": id, "state": "queued", "worker": worker_running(data_dir)}))
}

/// Seconds since the jobs worker's last uploads run within which it counts as running.
pub const WORKER_S: f64 = 90.0;

/// True when the jobs worker (`moneyhub schedule`) ran its uploads job lately.
pub fn worker_running(data_dir: &Path) -> bool {
    let Some(last) = fs::read(data_dir.join("schedule.json"))
        .ok()
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        .and_then(|state| state.at("jobs").at("uploads").at("at").as_str().and_then(crate::scheduler::epoch))
    else {
        return false;
    };
    let now = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64());
    (now - last).abs() <= WORKER_S
}

fn detail(message: Option<&str>) -> String {
    let mut text = message.unwrap_or("");
    if let Some((head, rest)) = text.split_once(": ") {
        if !head.is_empty() && head.chars().all(|c| c.is_ascii_alphabetic()) {
            text = rest;
        }
    }
    for prefix in ["file: ", "intake: "] {
        text = text.strip_prefix(prefix).unwrap_or(text);
    }
    if text.is_empty() {
        "This file couldn't be imported.".into()
    } else {
        format!("This file couldn't be imported: {}.", text.trim_end_matches('.'))
    }
}

/// What the app shows for one upload, from the intake result (`None` when nothing was imported).
pub fn result(id: &str, name: &str, preset: Option<&str>, got: Option<&Value>, error: &str, presets: &[String]) -> Value {
    let mut out = json!({"id": id, "name": name, "state": "done", "status": "failed", "added": 0, "modified": 0, "skipped": 0,
        "accounts": 0, "transactions": 0, "error": null, "presets": [], "finished_at": crate::now()});
    let Some(got) = got else {
        out["error"] = json!(error);
        return out;
    };
    let status = got.s("status");
    if status == "loaded" {
        if got.at("duplicate").as_bool() == Some(true) {
            out["status"] = json!("duplicate");
            return out;
        }
        let (added, modified) = (got.i("added"), got.i("modified"));
        out["status"] = json!("loaded");
        out["added"] = json!(added);
        out["modified"] = json!(modified);
        out["skipped"] = json!(got.i("transactions") - added - modified);
        out["transactions"] = json!(got.i("transactions"));
        out["accounts"] = json!(got.i("accounts"));
        out["new_account"] = got.at("new_account").clone();
        return out;
    }
    let csv = kind(name) == Some("csv");
    if csv && (status == "unsupported" || status == "failed" && got.i("transactions") == 0) {
        out["error"] = json!(if preset.is_some() { WRONG_LAYOUT } else { LAYOUT });
        out["presets"] = json!(presets);
    } else if status == "unsupported" {
        out["error"] = json!(NOT_OFX);
    } else if status == "failed" {
        out["error"] = json!(detail(Some(error)));
    } else {
        out["error"] = json!(NOT_BANK);
    }
    out
}

fn read(path: &Path, limit: u64) -> Option<Vec<u8>> {
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
        .ok()?;
    let mut data = vec![];
    file.take(limit + 1).read_to_end(&mut data).ok()?;
    (data.len() as u64 <= limit).then_some(data)
}

fn pending(data_dir: &Path) -> Vec<String> {
    let Ok(entries) = fs::read_dir(inbox(data_dir)) else {
        return vec![];
    };
    let mut ids = entries
        .filter_map(|e| e.ok()?.file_name().to_str()?.strip_suffix(".request.json").map(str::to_string))
        .filter(|id| is_id(id))
        .collect::<Vec<_>>();
    ids.sort();
    ids
}

fn prune(data_dir: &Path, now: SystemTime) {
    let Ok(entries) = fs::read_dir(inbox(data_dir)) else {
        return;
    };
    for entry in entries.flatten() {
        if entry.file_name().to_str().is_some_and(|n| n.ends_with(".request.json")) {
            continue;
        }
        let old = entry
            .metadata()
            .and_then(|m| m.modified())
            .is_ok_and(|at| now.duration_since(at).is_ok_and(|age| age > KEEP));
        if old {
            let _ = fs::remove_file(entry.path());
        }
    }
}

fn import(conn: &rusqlite::Connection, cfg: &Config, host: &mut Host, bytes: &[u8], name: &str, options: &Options) -> super::catalog::Result<(Value, String)> {
    let mut got = pipeline::ingest_bytes(conn, cfg, host, bytes, name, options)?;
    if got.at("duplicate").as_bool() == Some(true) && got.s("status") != "loaded" {
        got = pipeline::retry(conn, cfg, host, &got.s("sha").to_string(), options)?;
    }
    let row = Catalog::new(&cfg.data_dir, conn, Limits::default())?.entry(got.s("sha"))?;
    Ok((got, row.s("error").to_string()))
}

/// The jobs worker's `uploads` job: import every waiting upload, then forget old results.
pub fn run(cfg: &Config) -> Result<Value, String> {
    let ids = pending(&cfg.data_dir);
    if !ids.is_empty() {
        let dir = inbox(&cfg.data_dir);
        let limit = cfg.intake_max_mb.max(1).saturating_mul(1024 * 1024);
        let presets = preset_names();
        let conn = hub_store::hubdb::open(&cfg.hub_db(), true)?;
        let mut host = Host::start(cfg, &[]);
        let _held = hub_store::heavylock::hold(&cfg.data_dir, true).map_err(|e| e.to_string())?;
        for id in &ids {
            let request = dir.join(format!("{id}.request.json"));
            if !request.exists() {
                continue;
            }
            let ask = fs::read(&request)
                .ok()
                .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
                .unwrap_or(json!({}));
            let name = ask.s("name").to_string();
            let preset = ask.at("preset").as_str().filter(|s| !s.is_empty()).map(str::to_string);
            let options = Options {
                account: ask.at("account").as_str().map(str::to_string),
                preset: preset.clone(),
                grammar: std::env::var("MONEYHUB_RECEIPT_GRAMMAR").ok(),
                ..Options::default()
            };
            let data = kind(&name).and_then(|_| read(&dir.join(format!("{id}.upload")), limit));
            let (got, error) = match data.map(|bytes| import(&conn, cfg, &mut host, &bytes, &name, &options)) {
                None => (None, LOST.to_string()),
                Some(Ok((got, error))) => (Some(got), error),
                Some(Err(e)) => (None, detail(INTAKE_ERRORS.contains(&e.class.as_str()).then_some(e.message.as_str()))),
            };
            let done = result(id, &name, preset.as_deref(), got.as_ref(), &error, &presets);
            write_json(&dir.join(format!("{id}.result.json")), &done)?;
            let _ = fs::remove_file(dir.join(format!("{id}.upload")));
            let _ = fs::remove_file(&request);
        }
    }
    let _cleanup = hub_store::heavylock::shared_file(&cfg.data_dir.join("uploads.lock"), true)
        .map_err(|e| e.to_string())?;
    prune(&cfg.data_dir, SystemTime::now());
    Ok(json!({"files": ids.len()}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_text_bank_files_pass_the_type_check() {
        assert_eq!(kind("Checking.OFX"), Some("ofx"));
        assert_eq!(kind("statement.pdf"), None);
        assert_eq!(kind(".csv"), None);
        assert!(head_ok("csv", b"Date,Description,Amount\n"));
        assert!(head_ok("qfx", b"OFXHEADER:100\nDATA:OFXSGML"));
        assert!(!head_ok("ofx", b"Date,Description,Amount\n"));
        assert!(!head_ok("csv", b"%PDF-1.7\n"));
        assert!(!head_ok("csv", b"a,b\0c"));
    }

    #[test]
    fn plain_errors_drop_the_class_and_prefix() {
        assert_eq!(detail(Some("SourceError: file: import one account per statement")),
            "This file couldn't be imported: import one account per statement.");
        assert_eq!(detail(None), "This file couldn't be imported.");
        assert_eq!(clean_name("../bank\u{7}/My Statement.csv "), "My Statement.csv");
    }

    #[test]
    fn a_layout_the_app_cannot_read_lists_the_presets() {
        let presets = preset_names();
        assert!(presets.contains(&"signed-amount".to_string()));
        let got = json!({"status": "unsupported", "duplicate": false, "transactions": 0});
        let out = result("a", "x.csv", None, Some(&got), "", &presets);
        assert_eq!(out["error"], LAYOUT);
        assert_eq!(out["presets"], json!(presets));
        assert_eq!(result("a", "x.ofx", None, Some(&got), "", &presets)["error"], NOT_OFX);
    }
}
