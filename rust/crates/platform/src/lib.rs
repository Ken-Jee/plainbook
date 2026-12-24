pub mod agents;
pub mod bank_key;
pub mod child_env;
pub mod credentials;
pub mod query;
pub mod sources;

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

pub type Result<T> = std::result::Result<T, String>;

pub fn hash(raw: impl AsRef<[u8]>) -> String {
    Sha256::digest(raw.as_ref())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

pub fn now() -> String {
    hub_store::hubdb::now()
}

pub use hub_store::config::secret;

pub fn random_token(prefix: &str) -> Result<String> {
    use base64::Engine;
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).map_err(|_| "random source unavailable")?;
    Ok(format!(
        "{prefix}{}",
        base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(bytes)
    ))
}

/// A file size for people, such as `1.5 GB`. Round up what is needed and down what is free.
pub fn size_text(bytes: u64, up: bool) -> String {
    let Some((unit, name)) = [(1u64 << 30, "GB"), (1 << 20, "MB"), (1 << 10, "KB")].into_iter().find(|u| bytes >= u.0) else {
        return if bytes == 1 { "1 byte".into() } else { format!("{bytes} bytes") };
    };
    let tenths = (bytes as u128 * 10 + if up { unit as u128 - 1 } else { 0 }) / unit as u128;
    if tenths % 10 == 0 { format!("{} {name}", tenths / 10) } else { format!("{}.{} {name}", tenths / 10, tenths % 10) }
}

#[test]
fn sizes_are_readable_and_never_hide_a_shortfall() {
    for (bytes, up, text) in [(0, true, "0 bytes"), (1, false, "1 byte"), (1023, true, "1023 bytes"), (8 << 20, false, "8 MB"),
                              ((5 << 30) + 1, true, "5.1 GB"), ((5 << 30) + 1, false, "5 GB"), (u64::MAX, false, "17179869183.9 GB")] {
        assert_eq!(size_text(bytes, up), text);
    }
}
pub fn public_error(error: &str) -> Value {
    json!({"error": error})
}

pub mod tools;

pub mod saved_views;

pub mod bank;

pub mod file_import;

pub mod net;

pub mod plaid_source;

pub mod simplefin_source;

pub mod link_job;

pub mod setup;

pub mod key_copy;
pub mod pairing;

pub mod link_page;
pub mod scheduler;

pub static STOP: std::sync::atomic::AtomicI32 = std::sync::atomic::AtomicI32::new(0);

pub mod backup;

pub mod plugins;
pub mod intake;

pub mod logos;
