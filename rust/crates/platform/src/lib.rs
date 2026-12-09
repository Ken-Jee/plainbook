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
