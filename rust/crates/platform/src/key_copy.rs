//! A copy of the bank key that the owner can bring back after a reinstall (`moneyhub_oss/sources/keycopy.py` is the
//! reference). The sync helper wraps the bank key under a recovery code the browser made and showed once. Only the
//! wrapped copy is kept, in the bank data beside the connections it opens (`key_copies`), so it travels with backups
//! and is useless without the code. The code reaches the helper sealed by the browser (`setup`); the web server only
//! relays it, and the bank key never leaves the helper. HKDF-SHA256, then AES-256-GCM bound to the key's fingerprint.
use crate::{Result, credentials::mac};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B64};
use openssl::symm::{Cipher, decrypt_aead, encrypt_aead};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};
use views::py::Get;

/// One recovery code at a time: the row id, kind and wrap label are all "code".
pub const ID: &str = "code";
const INFO: &[u8] = b"plainbook bank key copy v1 code";
pub const CODE_ALPHABET: &[u8] = b"23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
/// 140 bits, shown as 7 groups of 4.
pub const CODE_LEN: usize = 28;
const MALFORMED: &str = "the sealed copy is malformed";
const NOT_A_CODE: &str = "that isn't a recovery code: it has 28 letters and numbers, in groups of 4";

fn unb64(text: &str, limit: usize) -> Result<Vec<u8>> {
    if text.is_empty() || text.len() > limit || !text.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_') {
        return Err(MALFORMED.into());
    }
    B64.decode(text).map_err(|_| MALFORMED.into())
}

/// The recovery code's 28 symbols, read forgivingly (any case, spaces or dashes); refused unless it is whole.
pub fn secret(value: &Value) -> Result<Vec<u8>> {
    let code: String = value.as_str().ok_or(NOT_A_CODE)?.chars().filter(char::is_ascii_alphanumeric).map(|c| c.to_ascii_uppercase()).collect();
    if code.len() != CODE_LEN || !code.bytes().all(|b| CODE_ALPHABET.contains(&b)) {
        return Err(NOT_A_CODE.into());
    }
    Ok(code.into_bytes())
}

fn aad(fingerprint: &str) -> Vec<u8> {
    format!("plainbook bank key copy v1|code|code|{fingerprint}").into_bytes()
}

/// HKDF-SHA256 (RFC 5869) for one 32-byte block.
fn key(owner: &[u8], salt: &[u8]) -> Result<Vec<u8>> {
    let prk = mac(salt, owner)?;
    Ok(mac(&prk, &[INFO, &[1]].concat())?[..32].to_vec())
}

pub fn wrap(bank_key: &str, owner: &[u8], fingerprint: &str) -> Result<String> {
    let (mut salt, mut iv, mut tag) = ([0u8; 32], [0u8; 12], [0u8; 16]);
    getrandom::fill(&mut salt).and_then(|()| getrandom::fill(&mut iv)).map_err(|_| "random source unavailable")?;
    let mut ct = encrypt_aead(Cipher::aes_256_gcm(), &key(owner, &salt)?, Some(&iv), &aad(fingerprint), bank_key.trim().as_bytes(), &mut tag)
        .map_err(|e| e.to_string())?;
    ct.extend_from_slice(&tag);
    Ok(json!({"v": 1, "salt": B64.encode(salt), "iv": B64.encode(iv), "ct": B64.encode(ct)}).to_string())
}

/// The bank key, or None when this code doesn't open this copy (or the copy was tampered with).
pub fn unwrap(blob: &str, owner: &[u8], fingerprint: &str) -> Option<String> {
    let value: Value = serde_json::from_str(blob).ok()?;
    let part = |name: &str| unb64(value.at(name).as_str().unwrap_or(""), 4096).ok();
    let (salt, iv, ct) = (part("salt")?, part("iv")?, part("ct")?);
    if value.at("v") != &json!(1) || salt.len() != 32 || iv.len() != 12 || ct.len() < 17 {
        return None;
    }
    let (body, tag) = ct.split_at(ct.len() - 16);
    let plain = decrypt_aead(Cipher::aes_256_gcm(), &key(owner, &salt).ok()?, Some(&iv), &aad(fingerprint), body, tag).ok()?;
    String::from_utf8(plain).ok()
}

/// The recovery code copy in the bank data.
pub struct Row {
    pub fingerprint: String,
    pub at: String,
    pub blob: String,
    /// SHA-256 of the wrapped key, to match the helper's own record of the copy it made.
    pub hash: String,
}

pub fn row(db: &Connection) -> Option<Row> {
    db.query_row("SELECT fingerprint, created_at, blob FROM key_copies WHERE id=?1 AND kind=?1", [ID], |r| {
        let blob: String = r.get(2)?;
        Ok(Row { fingerprint: r.get(0)?, at: r.get(1)?, hash: crate::hash(blob.as_bytes()), blob })
    })
    .optional()
    .ok()
    .flatten()
}

pub fn save(db: &Connection, fingerprint: &str, blob: &str, at: &str) -> Result<()> {
    db.execute(
        "INSERT INTO key_copies(id, kind, fingerprint, blob, created_at) VALUES(?1,?1,?2,?3,?4) \
         ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, fingerprint=excluded.fingerprint, blob=excluded.blob, \
         created_at=excluded.created_at",
        rusqlite::params![ID, fingerprint, blob, at],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// Removes any other kind of copy (an earlier build also saved Face ID copies; nothing reads them now).
pub fn drop_others(db: &Connection) -> Result<()> {
    db.execute("DELETE FROM key_copies WHERE id<>?1 OR kind<>?1", [ID]).map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_copy_opens_only_with_its_code_and_fingerprint() {
        let key = format!("{}=", "A".repeat(43));
        let owner = secret(&json!("ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345")).unwrap();
        let blob = wrap(&key, &owner, "0123456789ab").unwrap();
        assert!(!blob.contains(&key));
        assert_eq!(unwrap(&blob, &owner, "0123456789ab").as_deref(), Some(key.as_str()));
        assert!(unwrap(&blob, &secret(&json!("BBCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345")).unwrap(), "0123456789ab").is_none());
        assert!(unwrap(&blob, &owner, "ffffffffffff").is_none());
    }

    #[test]
    fn copies_made_by_python_open_here() {
        let vectors: Value = serde_json::from_str(include_str!("../../../../tests/data/key-copy-vectors.json")).unwrap();
        for case in vectors.at("cases").as_array().unwrap() {
            let got = unwrap(case.s("blob"), &secret(case.at("secret")).unwrap(), case.s("fingerprint"));
            assert_eq!(got.as_deref(), Some(case.s("key")));
        }
    }

    #[test]
    fn recovery_codes_are_read_forgivingly_but_must_be_whole() {
        let code = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345";
        assert_eq!(secret(&json!(code.to_lowercase().replace('-', " "))).unwrap(), code.replace('-', "").into_bytes());
        for bad in ["", &code[..code.len() - 1], &format!("{code}A"), &code.replacen('A', "0", 1)] {
            assert!(secret(&json!(bad)).is_err(), "{bad}");
        }
        assert!(secret(&json!(7)).is_err());
    }
}
