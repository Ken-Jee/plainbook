//! First run (`moneyhub_oss/auth.py` is the reference): with no sign-in in the server's settings, the first
//! visitor creates the password in the app. To stop someone else who reaches a fresh server first from claiming
//! it, they must also enter a one-time setup code the server prints at start (`plainbook setup-code` makes a new
//! one). Only a hash of the code is kept, in the data folder; only a scrypt hash of the password, in hub.sqlite.
use serde_json::json;
use std::path::Path;

/// hub.sqlite setting holding the scrypt hash of a password made in the app.
pub const APP_PASSWORD_SETTING: &str = "auth.app_password";
pub const CODE_FILE: &str = "setup-code.json";
const ALPHABET: &[u8; 32] = b"23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
/// 60 bits; guesses are rate-limited like sign-in.
const CODE_LEN: usize = 12;

fn normalize(code: &str) -> String {
    code.chars().filter(char::is_ascii_alphanumeric).map(|c| c.to_ascii_uppercase()).collect()
}

fn digest(code: &str) -> String {
    platform::hash(format!("plainbook setup code v1:{}", normalize(code)))
}

/// A fresh setup code, replacing any earlier one, grouped as XXXX-XXXX-XXXX for showing once.
pub fn make_code(data_dir: &Path) -> Result<String, String> {
    let mut raw = [0u8; CODE_LEN];
    getrandom::fill(&mut raw).map_err(|_| "random source unavailable")?;
    let code: String = raw.iter().map(|b| ALPHABET[(b & 31) as usize] as char).collect();
    platform::link_job::write_json(&data_dir.join(CODE_FILE), &json!({"sha256": digest(&code), "made_at": platform::now()}))?;
    Ok(code.as_bytes().chunks(4).map(|c| String::from_utf8_lossy(c).into_owned()).collect::<Vec<_>>().join("-"))
}

pub fn check_code(data_dir: &Path, code: &str) -> bool {
    let saved = platform::link_job::read_json(&data_dir.join(CODE_FILE));
    let want = saved.as_ref().and_then(|v| v.get("sha256")).and_then(|v| v.as_str()).unwrap_or("");
    let given = digest(code);
    normalize(code).len() == CODE_LEN
        && want.len() == given.len()
        && want.bytes().zip(given.bytes()).fold(0u8, |n, (a, b)| n | (a ^ b)) == 0
}

pub fn clear_code(data_dir: &Path) {
    let _ = std::fs::remove_file(data_dir.join(CODE_FILE));
}

/// A sign-in set in the server's own settings; it always wins over a password made in the app.
pub fn configured(cfg: &hub_store::config::Config) -> bool {
    cfg.no_auth || cfg.password.is_some() || cfg.password_hash.is_some() || cfg.pin.is_some()
}

pub fn banner(code: &str) -> String {
    format!("Plainbook: no password yet. Open the app and enter this setup code to create one: {code}\n\
             Plainbook: (it works once; `plainbook setup-code` makes a new one)")
}

/// The password made in the app, if any (read-only; `None` when hub.sqlite doesn't exist yet).
pub fn app_password(data_dir: &Path) -> Option<String> {
    let db = rusqlite::Connection::open_with_flags(data_dir.join("hub.sqlite"), rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    db.query_row("SELECT value FROM settings WHERE key=?", [APP_PASSWORD_SETTING], |r| r.get(0)).ok()
}

/// `plainbook setup-code`: a new code, only while no password exists.
pub fn command() -> i32 {
    let result = (|| -> Result<String, String> {
        let cfg = hub_store::config::Config::from_env()?;
        hub_store::config::check_private_dir(&cfg.data_dir)?;
        if configured(&cfg) {
            return Err("sign-in is set in the server's settings (MONEYHUB_PASSWORD, _HASH or _PIN); no setup code is needed".into());
        }
        if app_password(&cfg.data_dir).is_some() {
            return Err("a password was created in the app already; sign in with it".into());
        }
        make_code(&cfg.data_dir)
    })();
    match result {
        Ok(code) => {
            println!("setup code {code} (works once; it replaces any earlier code)");
            0
        }
        Err(e) => {
            println!("STOP: {e}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_code_works_only_as_made_and_only_its_hash_is_kept() {
        let dir = std::env::temp_dir().join(format!("first-run-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let code = super::make_code(&dir).unwrap();
        assert_eq!(code.len(), 14);
        let saved = std::fs::read_to_string(dir.join(super::CODE_FILE)).unwrap();
        assert!(!saved.contains(&code) && !saved.contains(&code.replace('-', "")));
        assert!(super::check_code(&dir, &code.to_lowercase().replace('-', " ")));
        assert!(!super::check_code(&dir, "2222-2222-2222") && !super::check_code(&dir, &code[..13]));
        let again = super::make_code(&dir).unwrap();
        assert!(!super::check_code(&dir, &code) || code == again);
        super::clear_code(&dir);
        assert!(!super::check_code(&dir, &again));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
