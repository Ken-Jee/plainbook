//! The owner's proof for the bank key's recovery code (`moneyhub_oss/sources/pairing.py` is the reference). The web
//! process relays every request, so a sealed request alone isn't the owner's word: the first recovery code, or a new
//! one when the current one is lost, needs a pairing code the helper printed to its own log (hash on disk, 15
//! minutes, used once). The helper also keeps a record, in its own folder (`MONEYHUB_SYNC_STATE_DIR`, outside the
//! data volume), of the recovery code copy it made: a hash of it, as a JSON body plus an HMAC under the bank key.
//! That record, never the bank data, says whether a code exists, and a restore must bring back the key it was
//! written under.
use crate::{
    Result,
    bank_key,
    credentials::{mac, same},
    link_job::{read_json, write_json},
};
use serde_json::{Value, json};
use std::path::PathBuf;
use views::py::Get;

pub const FILE: &str = "pairing.json";
pub const CODE_FILE: &str = "pairing-code.json";
const ALPHABET: &[u8; 32] = b"23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
const CODE_LEN: usize = 12;
pub const CODE_TTL_S: f64 = 900.0;
pub const NEEDED: &str = "pairing needed";
pub const EXPIRED: &str = "That pairing code has expired. A new one is in the sync helper's log.";
pub const WRONG_CODE: &str = "That pairing code isn't right. Check the sync helper's log.";

fn normalize(code: &str) -> String {
    code.chars().filter(char::is_ascii_alphanumeric).map(|c| c.to_ascii_uppercase()).collect()
}

fn digest(code: &str) -> String {
    crate::hash(format!("plainbook pairing code v1:{}", normalize(code)))
}

fn epoch() -> f64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn folder() -> PathBuf {
    bank_key::state_dir()
}

/// A fresh pairing code, replacing any earlier one, grouped XXXX-XXXX-XXXX for the helper's log.
pub fn make_code() -> Result<String> {
    let mut raw = [0u8; CODE_LEN];
    getrandom::fill(&mut raw).map_err(|_| "random source unavailable")?;
    let code: String = raw.iter().map(|b| ALPHABET[(b & 31) as usize] as char).collect();
    hub_store::hubdb::private_dir(&folder()).map_err(|e| e.to_string())?;
    write_json(&folder().join(CODE_FILE), &json!({"sha256": digest(&code), "made_at": epoch()}))?;
    Ok(code.as_bytes().chunks(4).map(|c| String::from_utf8_lossy(c).into_owned()).collect::<Vec<_>>().join("-"))
}

pub fn banner(code: &str) -> String {
    format!("setup: pairing code {code} (type it in the app to save a recovery code for the bank key; it works once, for {} minutes)",
        CODE_TTL_S as u64 / 60)
}

/// Checks the pairing code. When it was missing or expired, a new one is printed, so the owner always finds a fresh
/// one in the log. The caller clears it once the request has succeeded.
pub fn take_code(code: &str) -> Result<()> {
    let saved = read_json(&folder().join(CODE_FILE)).unwrap_or(Value::Null);
    let made = saved.at("made_at").as_f64();
    if !made.is_some_and(|m| (0.0..CODE_TTL_S).contains(&(epoch() - m))) {
        match make_code() {
            Ok(fresh) => println!("{}", banner(&fresh)),
            Err(e) => eprintln!("setup: couldn't make a pairing code ({e})"),
        }
        return Err(if normalize(code).is_empty() { NEEDED } else { EXPIRED }.into());
    }
    if normalize(code).is_empty() {
        return Err(NEEDED.into());
    }
    let want = saved.s("sha256");
    if normalize(code).len() != CODE_LEN || !same(want.as_bytes(), digest(code).as_bytes()) {
        return Err(WRONG_CODE.into());
    }
    Ok(())
}

pub fn clear_code() {
    let _ = std::fs::remove_file(folder().join(CODE_FILE));
}

/// The helper's record of its recovery code copy: `code` is a hash of the copy it made. `trusted` is false until its
/// HMAC checks out under the bank key in use.
pub struct Record {
    pub code: Option<String>,
    pub trusted: bool,
}

fn proof(proof_key: &[u8], body: &str) -> Result<String> {
    Ok(mac(proof_key, format!("pairing:{body}").as_bytes())?.iter().map(|b| format!("{b:02x}")).collect())
}

/// The record, or None when there is none. With no bank key (restoring), it is returned untrusted.
pub fn load(proof_key: Option<&[u8]>) -> Option<Record> {
    let got = read_json(&folder().join(FILE))?;
    let text = got.at("body").as_str()?;
    let body: Value = serde_json::from_str(text).ok().filter(Value::is_object)?;
    let given = got.s("proof");
    let trusted = proof_key
        .filter(|k| !k.is_empty())
        .and_then(|k| proof(k, text).ok())
        .is_some_and(|want| !given.is_empty() && same(want.as_bytes(), given.as_bytes()));
    Some(Record { code: body.at("code").as_str().map(str::to_string), trusted })
}

pub fn store(proof_key: &[u8], code: &str) -> Result<()> {
    // The body is stored as written and the HMAC covers exactly that text.
    let body = json!({"code": code, "v": 2}).to_string();
    hub_store::hubdb::private_dir(&folder()).map_err(|e| e.to_string())?;
    write_json(&folder().join(FILE), &json!({"body": body, "proof": proof(proof_key, &body)?}))
}

pub fn blob_hash(blob: &str) -> String {
    crate::hash(blob.as_bytes())
}
