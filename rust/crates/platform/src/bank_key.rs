//! Keeps the bank key file away from the data it protects: the data folder is shared with the
//! web, jobs and OCR processes, so a key file inside it would be readable by all of them.
use std::path::{Path, PathBuf};

/// The data folder as `Config::from_env` resolves it (`MONEYHUB_DATA_DIR`, default `/data`).
pub fn data_dir_from_env() -> PathBuf {
    match std::env::var("MONEYHUB_DATA_DIR").ok().filter(|v| !v.is_empty()) {
        Some(v) if v == "~" || v.starts_with("~/") => {
            hub_store::config::home().join(v.trim_start_matches('~').trim_start_matches('/'))
        }
        Some(v) => PathBuf::from(v),
        None => PathBuf::from("/data"),
    }
}

/// `path` with symbolic links resolved; for a file that does not exist yet, its folder is resolved.
fn resolve(path: &Path) -> PathBuf {
    if let Ok(real) = std::fs::canonicalize(path) {
        return real;
    }
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir().unwrap_or_default().join(path)
    };
    match (absolute.parent(), absolute.file_name()) {
        (Some(parent), Some(name)) => resolve(parent).join(name),
        _ => absolute,
    }
}

/// Refuses a bank key path that lies inside `data_dir` (after resolving symbolic links).
pub fn refuse_inside(path: &Path, data_dir: &Path, what: &str) -> Result<(), String> {
    let (file, data) = (resolve(path), resolve(data_dir));
    if file.starts_with(&data) {
        return Err(format!(
            "{what} is inside the data folder ({}); keep the bank key outside it, where only the sync process can read it",
            data.display()
        ));
    }
    Ok(())
}

/// Refuses `MONEYHUB_BANK_KEY_FILE` when it points inside the data folder.
pub fn check_key_file_env() -> Result<(), String> {
    match std::env::var_os("MONEYHUB_BANK_KEY_FILE").filter(|v| !v.is_empty()) {
        Some(path) => refuse_inside(Path::new(&path), &data_dir_from_env(), "MONEYHUB_BANK_KEY_FILE"),
        None => Ok(()),
    }
}
