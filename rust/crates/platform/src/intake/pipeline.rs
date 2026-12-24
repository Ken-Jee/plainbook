use super::{
    catalog::{self, Catalog, Limits, Result, error},
    ocr::Backend,
    orders,
    parsers::{self, Options},
};
use crate::{bank, plugins::Host};
use hub_store::config::Config;
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
};
use views::py::Get;
const MANUAL: &str = "OCR is off: add this receipt by hand, or enable the ocr profile";
fn out(sha: &str, status: &str) -> Value {
    json!({"sha":sha,"status":status,"name":null,"parser":null,"parser_version":null,"preset":null,"added":0,"modified":0,"removed":0,"transactions":0,"documents":0,"rows":0,"duplicate":false,"error":null,"loaded":0,"synthetic":false})
}
fn result(sha: &str, row: &Value, status: &str) -> Value {
    let mut value = out(sha, status);
    value["name"] = row.at("original_name").clone();
    value
}
struct Work(PathBuf);
impl Drop for Work {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}
fn work(cat: &Catalog<'_>, sha: &str, name: &str) -> Result<Work> {
    let root = cat.root.join("work");
    catalog::secure_dir(&root)?;
    let name = Path::new(name)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || "._-".contains(c) {
                c
            } else {
                '_'
            }
        })
        .take(80)
        .collect::<String>();
    let name = if name.is_empty() {
        format!("{}.bin", &sha[..16])
    } else {
        name
    };
    let path = root.join(format!("{}-{name}", &sha[..16]));
    let bytes = catalog::read(&cat.get(sha)?, cat.limits.max_bytes)?;
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(&path)
        .map_err(|e| error("IntakeError", e.to_string()))?;
    file.write_all(&bytes)
        .map_err(|e| error("IntakeError", e.to_string()))?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600))
        .map_err(|e| error("IntakeError", e.to_string()))?;
    Ok(Work(path))
}
fn version(host: &Host, name: &str) -> String {
    host.metadata
        .at("parser_meta")
        .as_array()
        .and_then(|ps| ps.iter().find(|p| p.s("name") == name))
        .map_or("1", |p| p.s("version"))
        .into()
}
fn process_file(
    cat: &Catalog<'_>,
    cfg: &Config,
    host: &mut Host,
    sha: &str,
    path: &Path,
    options: &Options,
) -> Result<Value> {
    let row = cat.entry(sha)?;
    let bytes = catalog::read(path, cat.limits.max_bytes)?;
    let backend = Backend::default();
    let Some(name) = parsers::best(path, &bytes, options, host, backend.available()) else {
        let manual = if backend.available() {
            false
        } else if row.s("mime").starts_with("image/") {
            true
        } else if row.s("mime") == "application/pdf" {
            match super::pdf::text(&bytes, 500) {
                Ok(lines) => lines.is_empty(),
                Err(e) if e.class == "OcrLimit" => {
                    let message = format!(
                        "OcrLimit: {}",
                        e.message.chars().take(240).collect::<String>()
                    );
                    cat.record(sha, None, None, Some("failed"), Some(&message), None)?;
                    let mut value = result(sha, &row, "failed");
                    value["error"] = json!(message);
                    return Ok(value);
                }
                Err(_) => true,
            }
        } else {
            false
        };
        let status = if manual {
            "needs_manual"
        } else {
            "unsupported"
        };
        let message = if manual {
            MANUAL
        } else {
            "no parser matches this file"
        };
        cat.record(sha, None, None, Some(status), Some(message), None)?;
        let mut value = result(sha, &row, status);
        if manual {
            value["error"] = json!(message);
        }
        return Ok(value);
    };
    let version = version(host, &name);
    let parsed = match parsers::parse(&name, path, &bytes, options, host) {
        Ok(value) => value,
        Err(e) => {
            let message = format!(
                "{}: {}",
                e.class,
                e.message.chars().take(240).collect::<String>()
            );
            cat.record(
                sha,
                Some(&name),
                Some(&version),
                Some("failed"),
                Some(&message),
                None,
            )?;
            let mut value = result(sha, &row, "failed");
            value["parser"] = json!(name);
            value["parser_version"] = json!(version);
            value["preset"] = json!(options.preset);
            value["error"] = json!(message);
            return Ok(value);
        }
    };
    let rows = parsed
        .at("rows")
        .as_array()
        .ok_or_else(|| error("ParserError", "parser rows must be a list"))?;
    let mut value = result(sha, &row, "parsed");
    value["parser"] = json!(name);
    value["parser_version"] = json!(version);
    if ["receipt", "bill"].contains(&parsed.s("kind")) {
        cat.record(sha, Some(&name), Some(&version), Some("parsed"), None, None)?;
        value["documents"] = json!(rows.len());
        value["preset"] = parsed.at("preset").clone();
        return Ok(value);
    }
    if parsed.s("kind") == "order" {
        match orders::load(cat.conn, &cfg.money_db, &parsed, sha) {
            Ok(loaded) => {
                cat.record(
                    sha,
                    Some(&name),
                    Some(&version),
                    Some("loaded"),
                    None,
                    Some(rows.len() as i64),
                )?;
                value["status"] = json!("loaded");
                value["rows"] = json!(rows.len());
                value["loaded"] = json!(loaded);
                value["synthetic"] = json!(parsers::ORDERS.iter().any(|(n, _, _)| *n == name));
            }
            Err(e) => {
                let message = format!(
                    "{}: {}",
                    if e.contains("overflow") {
                        "OverflowError"
                    } else {
                        "OperationalError"
                    },
                    e.chars().take(240).collect::<String>()
                );
                cat.record(
                    sha,
                    Some(&name),
                    Some(&version),
                    Some("failed"),
                    Some(&message),
                    None,
                )?;
                value = result(sha, &row, "failed");
                value["error"] = json!(message);
                value["parser"] = json!(name);
                value["parser_version"] = json!(version);
                value["rows"] = json!(rows.len());
            }
        }
        return Ok(value);
    }
    let accounts = if let Some(account) = parsed.at("account").as_str().filter(|s| !s.is_empty()) {
        vec![account.to_string()]
    } else {
        rows.iter()
            .filter_map(|row| row.at("account_id").as_str())
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .collect::<std::collections::BTreeSet<_>>()
            .into_iter()
            .collect()
    };
    let got = json!({"transactions":rows,"accounts":accounts,"institution":parsed.at("institution"),"balance":parsed.at("balance"),"observed_at":parsed.at("observed_at"),"nickname":parsed.at("nickname")});
    let currency = parsed
        .at("currency")
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("USD");
    let institution = parsed
        .at("institution")
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("Imported statement");
    let loaded = bank::Store::open(&cfg.money_db)
        .and_then(|store| bank::load_file(&store, &got, currency, Some(institution)));
    value["transactions"] = json!(rows.len());
    value["preset"] = parsed.at("preset").clone();
    match loaded {
        Ok((counts, _)) => {
            cat.record(sha, Some(&name), Some(&version), Some("loaded"), None, None)?;
            value["status"] = json!("loaded");
            value["accounts"] = json!(accounts.len());
            if let Some(name) = counts.get("new_account") {
                value["new_account"] = name.clone();
            }
            for key in ["added", "modified", "removed"] {
                value[key] = counts.at(key).clone();
            }
        }
        Err(e) => {
            let message = format!("SourceError: {}", e.chars().take(240).collect::<String>());
            cat.record(
                sha,
                Some(&name),
                Some(&version),
                Some("failed"),
                Some(&message),
                None,
            )?;
            value["status"] = json!("failed");
            value["error"] = json!(message);
        }
    }
    Ok(value)
}
fn duplicate(sha: &str, row: &Value, retry: bool) -> Value {
    let mut value = result(sha, row, row.s("status"));
    for key in ["parser", "parser_version"] {
        value[key] = row.at(key).clone();
    }
    value["duplicate"] = json!(true);
    if !retry {
        value["rows"] = json!(row.i("rows"));
        value["error"] = row.at("error").clone();
    }
    value
}
fn is_zip(path: &Path) -> bool {
    fs::File::open(path)
        .ok()
        .and_then(|file| zip::ZipArchive::new(file).ok())
        .is_some()
}
fn process(
    cat: &Catalog<'_>,
    cfg: &Config,
    host: &mut Host,
    sha: &str,
    options: &Options,
    force: bool,
) -> Result<Value> {
    let row = cat.entry(sha)?;
    if row.s("mime") != "application/zip" {
        let work = work(cat, sha, row.s("original_name"))?;
        return process_file(cat, cfg, host, sha, &work.0, options);
    }
    let mut entries = vec![];
    let mut refused = vec![];
    let mut counts = [0i64; 4];
    for (child_sha, entry_name) in cat.extract(sha)? {
        let path = cat.extracted.join(sha).join(&child_sha);
        let bytes = catalog::read(&path, cat.limits.max_bytes)?;
        let child = match cat.add(&bytes, &entry_name, Some(sha)) {
            Ok(child) => child,
            Err(e) => {
                refused.push(e.message);
                continue;
            }
        };
        if is_zip(&cat.get(&child)?) {
            cat.record(
                &child,
                None,
                None,
                Some("failed"),
                Some("a nested zip is refused"),
                None,
            )?;
            refused.push(format!(
                "intake: the entry {:?} is a nested zip",
                Path::new(&entry_name)
                    .file_name()
                    .and_then(|s| s.to_str())
                    .unwrap_or("")
                    .chars()
                    .take(80)
                    .collect::<String>()
            ));
            let mut value = out(&child, "failed");
            value["name"] = json!(entry_name);
            value["error"] = json!("a nested zip is refused");
            entries.push(value);
            continue;
        }
        let child_row = cat.entry(&child)?;
        if !force && !child_row.s("status").is_empty() && child_row.s("status") != "new" {
            let mut value = duplicate(&child, &child_row, true);
            value["name"] = json!(entry_name);
            value["error"] = child_row.at("error").clone();
            entries.push(value);
            continue;
        }
        let work = work(cat, &child, &entry_name)?;
        let value = process_file(cat, cfg, host, &child, &work.0, options)?;
        for (i, key) in ["added", "modified", "removed", "transactions"]
            .iter()
            .enumerate()
        {
            counts[i] = counts[i]
                .checked_add(value.i(key))
                .ok_or_else(|| error("OverflowError", "intake count overflow"))?;
        }
        entries.push(value);
    }
    let status = ["loaded", "failed", "parsed", "needs_manual"]
        .into_iter()
        .find(|status| entries.iter().any(|entry| entry.s("status") == *status))
        .unwrap_or("unsupported");
    // a zip that did not load says which file in it stopped it, and why
    let why = entries
        .iter()
        .find(|e| ["failed", "needs_manual"].contains(&status) && e.s("status") == status && !e.s("error").is_empty())
        .map(|e| format!("{}: {}", e.s("name"), e.s("error")));
    cat.record(sha, None, None, Some(status), why.as_deref(), None)?;
    let mut value = result(sha, &row, status);
    value["error"] = json!(why);
    for (i, key) in ["added", "modified", "removed", "transactions"]
        .iter()
        .enumerate()
    {
        value[*key] = json!(counts[i]);
    }
    value["entries"] = json!(entries);
    value["refused"] = json!(refused);
    Ok(value)
}
fn catalog<'a>(cfg: &Config, conn: &'a rusqlite::Connection) -> Result<Catalog<'a>> {
    let mut limits = Limits::default();
    limits.max_bytes = cfg.intake_max_mb.max(1).saturating_mul(1024 * 1024);
    Catalog::new(&cfg.data_dir, conn, limits)
}
pub fn ingest_bytes(
    conn: &rusqlite::Connection,
    cfg: &Config,
    host: &mut Host,
    bytes: &[u8],
    name: &str,
    options: &Options,
) -> Result<Value> {
    let cat = catalog(cfg, conn)?;
    let sha = cat.add(bytes, name, None)?;
    let row = cat.entry(&sha)?;
    if !row.s("status").is_empty() && row.s("status") != "new" {
        return Ok(duplicate(&sha, &row, false));
    }
    process(&cat, cfg, host, &sha, options, false)
}
pub fn ingest(
    conn: &rusqlite::Connection,
    cfg: &Config,
    host: &mut Host,
    path: &Path,
    name: Option<&str>,
    options: &Options,
) -> Result<Value> {
    let max = cfg.intake_max_mb.max(1).saturating_mul(1024 * 1024);
    let bytes = catalog::read(path, max)?;
    let name = name
        .or_else(|| path.file_name().and_then(|s| s.to_str()))
        .unwrap_or("");
    ingest_bytes(conn, cfg, host, &bytes, name, options)
}
pub fn retry(
    conn: &rusqlite::Connection,
    cfg: &Config,
    host: &mut Host,
    sha: &str,
    options: &Options,
) -> Result<Value> {
    let cat = catalog(cfg, conn)?;
    let row = cat.entry(sha)?;
    if row.is_null() {
        return Err(error(
            "IntakeError",
            format!(
                "intake: no catalogued file has the sha {:?}",
                sha.chars().take(16).collect::<String>()
            ),
        ));
    }
    if row.s("status") == "loaded" {
        return Ok(duplicate(sha, &row, true));
    }
    process(&cat, cfg, host, sha, options, true)
}
