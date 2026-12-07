use super::{
    catalog::{Result, error},
    parsers::Options,
    pipeline,
};
use crate::plugins::Host;
use hub_store::config::Config;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    fs,
    io::Read,
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::Path,
};
pub type Seen = HashSet<(String, i64, u64)>;
pub fn scan(
    conn: &Connection,
    cfg: &Config,
    host: &mut Host,
    inbox: &Path,
    seen: &mut Seen,
    options: &Options,
) -> Result<Vec<Value>> {
    let mut paths = fs::read_dir(inbox)
        .map_err(|e| error("OSError", e.to_string()))?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .collect::<Vec<_>>();
    paths.sort();
    let mut out = vec![];
    let max = cfg
        .intake_max_mb
        .max(1)
        .saturating_mul(1024 * 1024)
        .saturating_add(1);
    for path in paths {
        let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
        if name.starts_with('.') {
            continue;
        }
        let mut file = match fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC)
            .open(&path)
        {
            Ok(file) => file,
            Err(_) => continue,
        };
        let info = match file.metadata() {
            Ok(info) if info.is_file() => info,
            _ => continue,
        };
        let modified = info
            .mtime()
            .saturating_mul(1_000_000_000)
            .saturating_add(info.mtime_nsec());
        let key = (name.to_string(), modified, info.len());
        if seen.contains(&key) {
            continue;
        }
        let mut bytes = vec![];
        if file.by_ref().take(max).read_to_end(&mut bytes).is_err() {
            continue;
        }
        drop(file);
        seen.insert(key);
        let result = pipeline::ingest_bytes(conn, cfg, host, &bytes, name, options);
        let got = match result {
            Ok(got) => got,
            Err(e) => {
                out.push(
                    json!({"name":name,"status":"failed","exception":e.class,"error":e.message}),
                );
                continue;
            }
        };
        let mut event = json!({"name":name,"status":got["status"],"result":got});
        if event["status"] != "failed" {
            let archive = (|| -> std::io::Result<()> {
                let now = fs::symlink_metadata(&path)?;
                if !now.is_file()
                    || now.ino() != info.ino()
                    || now.mtime() != info.mtime()
                    || now.mtime_nsec() != info.mtime_nsec()
                    || now.len() != info.len()
                {
                    return Err(std::io::Error::other("input changed after it was read"));
                }
                let folder = inbox.join(".processed");
                fs::DirBuilder::new()
                    .recursive(true)
                    .mode(0o700)
                    .create(&folder)?;
                if fs::symlink_metadata(&folder)?.file_type().is_symlink() {
                    return Err(std::io::Error::other("processed folder is a symlink"));
                }
                let mut target = folder.join(name);
                let mut index = 1;
                while target.exists() {
                    target = folder.join(format!("{name}.{index}"));
                    index += 1;
                }
                fs::rename(&path, target)
            })();
            if let Err(e) = archive {
                event["archive_error"] = json!(e.to_string());
            }
        }
        out.push(event);
    }
    Ok(out)
}
