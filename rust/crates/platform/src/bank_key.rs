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

/// Where the sync helper keeps the bank key when `MONEYHUB_BANK_KEY_FILE` is not set.
pub fn default_file() -> PathBuf {
    hub_store::config::home().join(".config/plainbook/bank.key")
}

/// The sync helper's own folder, beside the bank key and outside the data folder: which sources were
/// set up in the app and the proof needed to replace them. `MONEYHUB_SYNC_STATE_DIR`, else
/// `~/.config/plainbook`; under Compose, the `bank-key` volume only the sync service mounts.
pub fn state_dir() -> PathBuf {
    match std::env::var("MONEYHUB_SYNC_STATE_DIR").ok().filter(|v| !v.is_empty()) {
        Some(path) => hub_store::config::expand(&path),
        None => hub_store::config::home().join(".config/plainbook"),
    }
}

/// The bank key file: `MONEYHUB_BANK_KEY_FILE`, else `default_file()`.
pub fn key_file() -> PathBuf {
    match std::env::var("MONEYHUB_BANK_KEY_FILE").ok().filter(|v| !v.is_empty()) {
        Some(path) => hub_store::config::expand(&path),
        None => default_file(),
    }
}

/// The bank key: `MONEYHUB_BANK_KEY`, else the key file, if it exists.
pub fn load() -> Result<Option<String>, String> {
    check_key_file_env()?;
    if let Some(key) = std::env::var("MONEYHUB_BANK_KEY").ok().filter(|v| !v.is_empty()) {
        return Ok(Some(key));
    }
    let path = key_file();
    if std::env::var_os("MONEYHUB_BANK_KEY_FILE").is_none_or(|v| v.is_empty()) && !path.exists() {
        return Ok(None);
    }
    hub_store::config::secret_file("MONEYHUB_BANK_KEY", &path)
}

/// A short, non-secret fingerprint to tell keys apart.
pub fn fingerprint(key: &str) -> String {
    crate::hash(key.trim().as_bytes())[..12].to_string()
}

/// Writes a new bank key to `path` (owner-only, never replacing a file) and returns it.
pub fn write_new(path: &Path) -> Result<String, String> {
    use base64::Engine;
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    let mut raw = [0u8; 32];
    getrandom::fill(&mut raw).map_err(|_| "random source unavailable")?;
    let key = base64::engine::general_purpose::URL_SAFE.encode(raw);
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)
        .map_err(|e| {
            if e.kind() == std::io::ErrorKind::AlreadyExists {
                format!("{} exists already (refusing to replace a bank key)", path.display())
            } else {
                "cannot create the bank key file".into()
            }
        })?;
    file.write_all(format!("{key}\n").as_bytes()).map_err(|e| e.to_string())?;
    Ok(key)
}

/// Bank data already locked with a bank key: connected banks or keys saved in the app.
fn locked_rows(money_db: &Path) -> bool {
    hub_store::source::mend(money_db);
    let Ok(db) = rusqlite::Connection::open_with_flags(money_db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return false;
    };
    ["SELECT 1 FROM items WHERE token_item LIKE 'fernet:%'", "SELECT 1 FROM source_settings WHERE id!='helper'"]
        .iter()
        .any(|sql| db.query_row(sql, [], |_| Ok(())).is_ok())
}

/// The bank key is gone but the bank data holds connections locked with it: the helper waits for a saved copy
/// to be brought back (`key_copy`) instead of making a new key that could not open them.
pub fn missing(money_db: &Path) -> bool {
    !std::env::var("MONEYHUB_BANK_KEY").is_ok_and(|v| !v.is_empty()) && !key_file().exists() && locked_rows(money_db)
}

/// What the helper says when the bank key is missing (`missing`).
pub fn stop_missing(path: &Path) -> String {
    format!(
        "STOP: the bank key is missing, but the bank data holds connections locked with it. Bring back a saved copy on \
         Connections in the app, or put your saved key file back at {} (or point MONEYHUB_BANK_KEY_FILE at it) and start \
         again. No copy? See \"Lost the bank key\" in docs/bank-and-files.md",
        path.display()
    )
}

/// Writes a bank key brought back from a saved copy where the helper looks for it (never replacing a file).
pub fn write_restored(data_dir: &Path, key: &str) -> Result<PathBuf, String> {
    use std::io::Write;
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    let path = key_file();
    refuse_inside(&path, data_dir, "the bank key file")?;
    if let Some(dir) = path.parent() {
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(dir).map_err(|_| "cannot create the bank key folder")?;
    }
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)
        .map_err(|_| format!("cannot write the bank key file {}", path.display()))?;
    file.write_all(format!("{}\n", key.trim()).as_bytes()).map_err(|e| e.to_string())?;
    Ok(path)
}

/// On the sync helper's first run with no bank key anywhere, makes the key file. True when it made one.
/// Refuses when the bank data already holds connections locked with a key: a new one could not open them.
pub fn ensure(money_db: &Path) -> Result<bool, String> {
    if std::env::var("MONEYHUB_BANK_KEY").is_ok_and(|v| !v.is_empty()) {
        return Ok(false);
    }
    let path = key_file();
    if path.exists() {
        return Ok(false);
    }
    refuse_inside(&path, &data_dir_from_env(), "the bank key file")?;
    if locked_rows(money_db) {
        return Err(stop_missing(&path));
    }
    if let Some(dir) = path.parent() {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(dir).map_err(|_| "cannot create the bank key folder")?;
    }
    write_new(&path).map(|_| true)
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_made_key_is_private_and_never_replaced() {
        let dir = std::env::temp_dir().join(format!("bank-key-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("bank.key");
        let key = super::write_new(&path).unwrap();
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(crate::credentials::TokenCipher::new(&key).is_ok());
        assert!(super::write_new(&path).unwrap_err().contains("refusing to replace"));
        assert_eq!(super::fingerprint(&format!("{key}\n")), super::fingerprint(&key));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
