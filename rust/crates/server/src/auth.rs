use std::collections::HashMap;
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::Mutex;
use base64::Engine;
use hmac::{Hmac, Mac, digest::KeyInit};
use sha2::Sha256;

pub const COOKIE: &str = "mh_session";
/// Hard limit on a sign-in, counted from when it was made.
pub const COOKIE_DAYS: i64 = 90;
/// A sign-in that goes unused this long ends.
pub const IDLE_DAYS: i64 = 30;
/// hub.sqlite setting holding a fingerprint of the sign-in credential; a change ends every session.
pub const CREDENTIAL_SETTING: &str = "auth.credential";
/// Cookie a browser gets at each successful password sign-in. While valid, that browser's password
/// attempts skip the install-wide wait (never its own address's lock), so a flood of wrong guesses
/// from elsewhere cannot keep the owner out.
pub const DEVICE_COOKIE: &str = "mh_device";
/// How long a known-device cookie lasts (browsers cap cookies at 400 days).
pub const DEVICE_DAYS: i64 = 400;
/// hub.sqlite setting every known-device cookie is bound to; `identity::revoke_all` replaces it.
pub const DEVICE_EPOCH_SETTING: &str = "auth.device_epoch";
pub const REQUEST_TOKEN_HEADER: &str = "x-csrf-token";
pub const REQUEST_TOKEN_ERROR: &str = "That action wasn't completed. Reload this page and try again.";

pub fn now_f() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
        + test_skew()
}

#[cfg(feature = "test-clock")]
fn test_skew() -> f64 {
    std::env::var_os("MONEYHUB_TEST_CLOCK_FILE")
        .and_then(|p| std::fs::read_to_string(p).ok())
        .and_then(|s| s.trim().parse::<f64>().ok())
        .unwrap_or(0.0)
}

#[cfg(not(feature = "test-clock"))]
fn test_skew() -> f64 {
    0.0
}

pub fn hex(b: &[u8]) -> String {
    use std::fmt::Write;
    b.iter()
        .fold(String::with_capacity(b.len() * 2), |mut s, x| {
            let _ = write!(s, "{x:02x}");
            s
        })
}

pub fn random_hex(n: usize) -> String {
    let mut b = vec![0u8; n];
    getrandom::fill(&mut b).expect("system random");
    hex(&b)
}

pub fn lock<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(std::sync::PoisonError::into_inner)
}

pub fn random_bytes<const N: usize>() -> [u8; N] {
    let mut b = [0u8; N];
    getrandom::fill(&mut b).expect("system random");
    b
}

pub struct Sessions {
    pub identity: crate::identity::Identity,
    verifier: Mutex<Option<String>>,
    /// "off", "pin", "password", or "setup" (first run: no password yet; see `first_run`).
    mode: Mutex<&'static str>,
    /// One first-run setup at a time.
    pub setting_up: Mutex<()>,
    pub no_auth: bool,
    request_key: Vec<u8>,
    /// One password hash at a time: bounds memory (scrypt at 2^17 uses 128 MiB) and keeps lockout counts exact.
    pub hashing: Mutex<()>,
    last_prune: std::sync::atomic::AtomicI64,
}

/// Compare the configured credential with the fingerprint saved last time. Returns the verifier to
/// check passwords with and whether the credential changed (in which case every session was ended).
pub fn settle_credential(c: &rusqlite::Connection, mode: &str, cfg: &hub_store::config::Config) -> Result<(Option<String>, bool), String> {
    use rusqlite::OptionalExtension;
    let stored: Option<String> = c
        .query_row("SELECT value FROM settings WHERE key=?", [CREDENTIAL_SETTING], |r| r.get(0))
        .optional()
        .map_err(|e| e.to_string())?;
    let (fingerprint, verifier, same) = match (mode, cfg.password_hash.as_ref()) {
        ("off", _) => ("off".to_string(), None, stored.as_deref() == Some("off")),
        ("setup", _) => ("setup".to_string(), None, stored.as_deref() == Some("setup")),
        ("password", Some(hash)) => {
            platform::credentials::parse(hash)
                .map_err(|e| format!("MONEYHUB_PASSWORD_HASH is not usable: {e}"))?;
            let f = format!("hash:{}", platform::hash(hash));
            let same = stored.as_deref() == Some(f.as_str());
            (f, Some(hash.clone()), same)
        }
        _ => {
            let value = if mode == "password" { cfg.password.as_deref() } else { cfg.pin.as_deref() }
                .ok_or("no sign-in credential is set")?;
            let prefix = format!("{mode}:");
            match stored.as_deref().and_then(|s| s.strip_prefix(&prefix)) {
                Some(old) if platform::credentials::check(value, old) => {
                    (format!("{prefix}{old}"), Some(old.to_string()), true)
                }
                _ => {
                    let v = platform::credentials::verifier(value)?;
                    (format!("{prefix}{v}"), Some(v), false)
                }
            }
        }
    };
    if same {
        return Ok((verifier, false));
    }
    let changed = stored.is_some();
    if changed {
        crate::identity::revoke_all(c, now_f() as i64)?;
    }
    c.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [CREDENTIAL_SETTING, fingerprint.as_str()],
    )
    .map_err(|e| e.to_string())?;
    Ok((verifier, changed))
}

const PROXY_HEADERS: [&str; 10] = [
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded", "x-real-ip",
    "via", "x-forwarded-server", "x-forwarded-port", "cf-connecting-ip", "true-client-ip",
];

pub fn loopback_host(host: &str) -> bool {
    hub_store::config::loopback_host(host)
}

fn configured_host(host: &str, cfg: &hub_store::config::Config) -> bool {
    let host = host.trim().to_lowercase();
    cfg.origin.iter().chain(cfg.origins.iter()).filter_map(|o| origin_parts(o)).any(|(key, authority)| {
        host == authority
            || !authority.contains(']') && !authority.contains(':') && {
                let port = if key.starts_with("https://") { ":443" } else { ":80" };
                host == format!("{authority}{port}")
            }
    })
}

/// Refuse requests that must not reach this server: with no sign-in or a short PIN, anything sent
/// through a proxy or to a host name other than localhost/127.0.0.1/[::1] (DNS rebinding); otherwise,
/// when public addresses are configured, requests to any other host name. Agent and receipt-upload
/// requests that carry a bearer key are exempt from the host-name rules: the key itself is checked, and
/// a rebinding page has none.
pub fn host_guard(headers: &axum::http::HeaderMap, cfg: &hub_store::config::Config, path: &str) -> Option<String> {
    if path == "/api/health" {
        return None;
    }
    let host = headers.get("host").and_then(|v| v.to_str().ok()).unwrap_or("");
    let bearer = headers.contains_key("authorization")
        && (path == "/mcp" || path == "/api/agent/v1" || path.starts_with("/api/agent/v1/") || path == crate::http::UPLOAD_PATH);
    if cfg.local_only() {
        let why = if cfg.no_auth { "is running without sign-in" } else { "uses a short PIN" };
        if PROXY_HEADERS.iter().any(|h| headers.contains_key(*h)) {
            return Some(format!(
                "Plainbook {why}, so it only answers direct requests to localhost, 127.0.0.1 or [::1] on this computer. Set a password to reach it through a proxy."
            ));
        }
        // Another host name means DNS rebinding (or a misdirected request): the same answer as any cross-site refusal.
        return (!bearer && !loopback_host(host)).then(|| "cross-site request refused".to_string());
    }
    if cfg.origin.is_none() && cfg.origins.is_empty() || bearer {
        return None;
    }
    if loopback_host(host) || configured_host(host, cfg) {
        return None;
    }
    Some("This address is not one Plainbook is set up for. Add it to MONEYHUB_ORIGINS.".into())
}

pub fn load_key(p: &Path) -> std::io::Result<Vec<u8>> {
    if let Some(dir) = p.parent() {
        hub_store::hubdb::private_dir(dir)?;
    }
    let _held = hub_store::heavylock::hold_file(&p.with_extension("key.lock"), true)?;
    // An empty file is a first start that was cut off: it never held a key. Any content stays as it is.
    if p.exists() && std::fs::metadata(p)?.len() > 0 {
        return std::fs::read(p);
    }
    let key = random_bytes::<32>().to_vec();
    let new = p.with_extension("key.new");
    // One left by a stopped start may be open to others.
    if let Err(e) = std::fs::remove_file(&new) && e.kind() != std::io::ErrorKind::NotFound {
        return Err(e);
    }
    let mut f = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(&new)?;
    f.write_all(&key)?;
    f.sync_all()?;
    std::fs::rename(&new, p)?;
    if let Some(dir) = p.parent() {
        std::fs::File::open(dir)?.sync_all()?;
    }
    Ok(key)
}

impl Sessions {
    pub fn new(key: Vec<u8>, cfg: &hub_store::config::Config, identity: crate::identity::Identity) -> Result<Sessions, String> {
        if key.len() < 32 {
            return Err("session key must contain at least 32 bytes".into());
        }
        let c = identity.connection()?;
        // No sign-in in the server's settings: the password made in the app, or first-run setup.
        let made = if crate::first_run::configured(cfg) {
            // A sign-in in the server's settings wins, and the app's password is removed for good: if that setting
            // is later emptied, the server asks for a new password with a setup code instead of quietly going back to
            // an old one. Every sign-in made with the old password ends.
            let gone = c.execute("DELETE FROM settings WHERE key=?", [crate::first_run::APP_PASSWORD_SETTING]).map_err(|e| e.to_string())?;
            if gone > 0 {
                crate::identity::revoke_all(&c, now_f() as i64)?;
                eprintln!("Plainbook: sign-in is set in the server's settings, so the password made in the app was removed and everyone signed in with it was signed out");
            }
            None
        } else {
            use rusqlite::OptionalExtension;
            c.query_row("SELECT value FROM settings WHERE key=?", [crate::first_run::APP_PASSWORD_SETTING], |r| r.get::<_, String>(0))
                .optional()
                .map_err(|e| e.to_string())?
        };
        let settled = hub_store::config::Config { password_hash: made.clone().or(cfg.password_hash.clone()), ..cfg.clone() };
        let mode = if cfg.no_auth {
            "off"
        } else if settled.password.is_some() || settled.password_hash.is_some() {
            "password"
        } else if cfg.pin.is_some() {
            "pin"
        } else {
            "setup"
        };
        let (verifier, changed) = settle_credential(&c, mode, &settled)?;
        if changed {
            eprintln!("Plainbook: the sign-in password changed, so every existing sign-in was ended");
        }
        let sessions = Sessions {
            identity,
            verifier: Mutex::new(verifier),
            mode: Mutex::new(mode),
            setting_up: Mutex::new(()),
            no_auth: cfg.no_auth,
            request_key: key,
            hashing: Mutex::new(()),
            last_prune: std::sync::atomic::AtomicI64::new(0),
        };
        sessions.prune(&c);
        Ok(sessions)
    }

    /// Delete expired or revoked sign-ins and quiet lockout rows, at most once a day.
    pub fn prune(&self, c: &rusqlite::Connection) {
        use std::sync::atomic::Ordering;
        let at = now_f() as i64;
        let last = self.last_prune.load(Ordering::Relaxed);
        if at - last < 86400 && last != 0
            || self.last_prune.compare_exchange(last, at, Ordering::Relaxed, Ordering::Relaxed).is_err()
        {
            return;
        }
        let _ = crate::identity::prune(c, at);
        let _ = platform::credentials::prune(c);
    }

    pub fn issue(&self) -> Result<String,String> {
        self.identity.issue()
    }

    pub fn mode(&self) -> &'static str {
        *lock(&self.mode)
    }

    /// What the person signs in with, in messages: "password" or "PIN", the way the sign-in screen says it.
    pub fn secret_word(&self) -> &'static str {
        secret_word(self.mode())
    }

    /// First run: keeps the hash of the password made in the app and switches to password sign-in. The caller
    /// holds `setting_up` and has checked the setup code.
    pub fn create_password(&self, cfg: &hub_store::config::Config, hash: String) -> Result<(), String> {
        let c = self.identity.connection()?;
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [crate::first_run::APP_PASSWORD_SETTING, hash.as_str()],
        )
        .map_err(|e| e.to_string())?;
        let settled = hub_store::config::Config { password_hash: Some(hash), ..cfg.clone() };
        let (verifier, _) = settle_credential(&c, "password", &settled)?;
        *lock(&self.verifier) = verifier;
        *lock(&self.mode) = "password";
        Ok(())
    }

    pub fn resolve(&self, token: Option<&str>) -> Result<crate::identity::AccessContext,String> {
        if self.no_auth {
            return self.identity.ready(&self.identity.connection()?);
        }
        if self.mode() == "setup" {
            return Err("sign in".into());
        }
        self.identity.resolve(token.ok_or("sign in")?)
    }

    pub fn valid(&self, token: Option<&str>) -> bool {
        self.resolve(token).is_ok()
    }

    fn request_mac(&self, token: &str) -> Hmac<Sha256> {
        let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(&self.request_key)
            .expect("HMAC accepts any key length");
        mac.update(b"plainbook-session-request-v1\0");
        mac.update(token.as_bytes());
        mac
    }

    pub fn request_token(&self, session: Option<&str>) -> Result<Option<String>, String> {
        self.resolve(session)?;
        if self.no_auth {
            return Ok(None);
        }
        let token = session.ok_or("sign in")?;
        Ok(Some(base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(
            self.request_mac(token).finalize().into_bytes(),
        )))
    }

    pub fn valid_request_token(&self, session: Option<&str>, supplied: Option<&str>) -> bool {
        if self.resolve(session).is_err() {
            return false;
        }
        if self.no_auth {
            return true;
        }
        let (Some(session), Some(supplied)) = (session, supplied) else {
            return false;
        };
        let Ok(bytes) = base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(supplied) else {
            return false;
        };
        self.request_mac(session).verify_slice(&bytes).is_ok()
    }

    fn device_tag(&self, epoch: &str, issued: i64, nonce: &str) -> Hmac<Sha256> {
        let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(&self.request_key)
            .expect("HMAC accepts any key length");
        mac.update(b"plainbook-known-device-v1\0");
        mac.update(epoch.as_bytes());
        mac.update(b"\0");
        mac.update(issued.to_string().as_bytes());
        mac.update(b"\0");
        mac.update(nonce.as_bytes());
        mac
    }

    /// A fresh known-device cookie value: `issued.nonce.tag`, signed with session.key and bound to
    /// the current device epoch.
    pub fn device_token_at(&self, c: &rusqlite::Connection, now: i64) -> Result<String, String> {
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
            [DEVICE_EPOCH_SETTING, random_hex(16).as_str()],
        )
        .map_err(|e| e.to_string())?;
        let epoch = device_epoch(c).ok_or("device epoch unavailable")?;
        let nonce = random_hex(16);
        let tag = self.device_tag(&epoch, now, &nonce).finalize().into_bytes();
        Ok(format!("{now}.{nonce}.{}", base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(tag)))
    }

    pub fn device_token(&self, c: &rusqlite::Connection) -> Result<String, String> {
        self.device_token_at(c, now_f() as i64)
    }

    /// Whether `value` is a known-device cookie this install issued, under the current epoch, within
    /// the last `DEVICE_DAYS`.
    pub fn known_device_at(&self, c: &rusqlite::Connection, value: Option<&str>, now: i64) -> bool {
        let Some(value) = value else { return false };
        let mut parts = value.split('.');
        let (Some(issued), Some(nonce), Some(tag), None) = (parts.next(), parts.next(), parts.next(), parts.next()) else {
            return false;
        };
        let Ok(issued) = issued.parse::<i64>() else { return false };
        if nonce.len() != 32 || !nonce.bytes().all(|b| b.is_ascii_hexdigit()) || issued > now + 300 || now - issued > DEVICE_DAYS * 86400 {
            return false;
        }
        let (Some(epoch), Ok(tag)) = (device_epoch(c), base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(tag)) else {
            return false;
        };
        self.device_tag(&epoch, issued, nonce).verify_slice(&tag).is_ok()
    }

    pub fn known_device(&self, c: &rusqlite::Connection, value: Option<&str>) -> bool {
        self.known_device_at(c, value, now_f() as i64)
    }

    pub fn check_pin(&self, pin: &str) -> bool {
        let verifier = lock(&self.verifier).clone();
        verifier.is_some_and(|v| platform::credentials::check(pin, &v))
    }
}

pub struct Limiter {
    limit: usize,
    window: f64,
    hits: Mutex<HashMap<String, Vec<f64>>>,
}

impl Limiter {
    pub fn new(limit: usize, window: f64) -> Limiter {
        Limiter {
            limit,
            window,
            hits: Mutex::new(HashMap::new()),
        }
    }

    fn check(&self, key: &str, hit: bool) -> bool {
        let now = now_f();
        let mut hits = lock(&self.hits);
        hits.retain(|_, q| q.last().is_some_and(|t| now - t < self.window));
        let q = hits.entry(key.to_string()).or_default();
        q.retain(|t| now - t < self.window);
        if q.len() >= self.limit {
            return false;
        }
        if hit {
            q.push(now);
        }
        true
    }

    pub fn allow(&self, key: &str) -> bool {
        self.check(key, true)
    }

    pub fn blocked(&self, key: &str) -> bool {
        !self.check(key, false)
    }

    pub fn retry_after(&self, key: &str) -> i64 {
        let now = now_f();
        let hits = lock(&self.hits);
        hits.get(key)
            .and_then(|v| v.iter().find(|t| now - **t < self.window))
            .map_or(1, |t| (self.window - (now - t)).ceil().max(1.0) as i64)
    }

    pub fn hit(&self, key: &str) {
        self.allow(key);
    }
}

fn device_epoch(c: &rusqlite::Connection) -> Option<String> {
    use rusqlite::OptionalExtension;
    c.query_row("SELECT value FROM settings WHERE key=?", [DEVICE_EPOCH_SETTING], |r| r.get(0))
        .optional()
        .ok()
        .flatten()
}

pub fn token(header: Option<&str>) -> Option<String> {
    cookie_value(header, COOKIE)
}

pub fn cookie_value(header: Option<&str>, name: &str) -> Option<String> {
    header?
        .split(';')
        .filter_map(|p| p.trim().split_once('='))
        .find(|(k, _)| k.trim() == name)
        .map(|(_, v)| {
            let v = v.trim();
            v.strip_prefix('"')
                .and_then(|x| x.strip_suffix('"'))
                .unwrap_or(v)
                .to_string()
        })
}

pub fn cookie_header(token: &str, clear: bool, secure: bool) -> String {
    let age = if clear { 0 } else { COOKIE_DAYS * 86400 };
    let value = if clear { "" } else { token };
    format!(
        "{COOKIE}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{}",
        if secure { "; Secure" } else { "" }
    )
}

pub fn device_cookie_header(value: &str, secure: bool) -> String {
    format!(
        "{DEVICE_COOKIE}={value}; Path=/api; Max-Age={}; HttpOnly; SameSite=Strict{}",
        DEVICE_DAYS * 86400,
        if secure { "; Secure" } else { "" }
    )
}

fn origin_parts(raw: &str) -> Option<(String, String)> {
    let raw = raw.trim().trim_end_matches('/').to_lowercase();
    let (scheme, rest) = raw.split_once("://")?;
    if scheme.is_empty() {
        return None;
    }
    let host = rest.split(['/', '?', '#']).next()?.to_string();
    if host.is_empty() {
        return None;
    }
    Some((format!("{scheme}://{host}"), host))
}

pub fn origin_ok(
    headers: &axum::http::HeaderMap,
    cfg: &hub_store::config::Config,
    allow_none: bool,
) -> bool {
    let get = |name: &str| headers.get(name).and_then(|v| v.to_str().ok());
    if let Some(site) = get("sec-fetch-site") {
        let site = site.trim().to_lowercase();
        return site == "same-origin" || allow_none && site == "none";
    }
    let raw = get("origin")
        .filter(|s| !s.is_empty())
        .or_else(|| get("referer"))
        .unwrap_or("");
    let Some((key, host)) = origin_parts(raw) else {
        return false;
    };
    host == get("host").unwrap_or("").to_lowercase()
        || cfg
            .origins
            .iter()
            .filter_map(|s| origin_parts(s))
            .any(|p| p.0 == key)
}

pub fn client_ip(
    headers: &axum::http::HeaderMap,
    peer: std::net::IpAddr,
    cfg: &hub_store::config::Config,
) -> String {
    let mapped = match peer {
        std::net::IpAddr::V6(v) => v.to_ipv4_mapped().map(std::net::IpAddr::V4),
        _ => None,
    };
    let trusted = cfg.trusted_proxy
        && cfg
            .trusted_proxy_from
            .iter()
            .filter_map(|s| s.parse::<ipnet::IpNet>().ok())
            .any(|net| net.contains(&peer) || mapped.is_some_and(|p| net.contains(&p)));
    let ip = if trusted {
        headers
            .get_all("x-forwarded-for")
            .iter()
            .last()
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.rsplit(',').next())
            .and_then(|s| s.trim().parse::<std::net::IpAddr>().ok())
            .unwrap_or(peer)
    } else {
        peer
    };
    address_key(ip)
}

/// The key wrong-password counts are kept under: an IPv4 address, or the /64 network of an IPv6
/// address (one machine usually controls a whole /64).
pub fn address_key(ip: std::net::IpAddr) -> String {
    match ip {
        std::net::IpAddr::V4(v) => v.to_string(),
        std::net::IpAddr::V6(v) => match v.to_ipv4_mapped() {
            Some(v4) => v4.to_string(),
            None => {
                let s = v.segments();
                format!("{}/64", std::net::Ipv6Addr::new(s[0], s[1], s[2], s[3], 0, 0, 0, 0))
            }
        },
    }
}

/// "password" in password mode, else "PIN": the same choice the sign-in screen makes from `/api/login`'s `auth`.
pub fn secret_word(mode: &str) -> &'static str {
    if mode == "password" { "password" } else { "PIN" }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_empty_session_key_heals_and_a_key_with_content_stays() {
        let dir = std::env::temp_dir().join(format!("plainbook-key-{}", random_hex(8)));
        let path = dir.join("session.key");
        let first = load_key(&path).unwrap();
        assert_eq!((first.len(), load_key(&path).unwrap()), (32, first.clone()));
        std::fs::write(&path, b"").unwrap();
        let healed = load_key(&path).unwrap();
        assert!(healed.len() == 32 && healed != first);
        assert_eq!(std::fs::read(&path).unwrap(), healed);
        std::fs::write(&path, b"short").unwrap();
        assert_eq!(load_key(&path).unwrap(), b"short");
        assert_eq!(std::fs::read(&path).unwrap(), b"short");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    use axum::http::{HeaderMap, HeaderValue};

    #[test]
    fn messages_name_what_the_person_signs_in_with() {
        assert_eq!(secret_word("password"), "password");
        assert_eq!(secret_word("pin"), "PIN");
        assert_eq!(secret_word("off"), "PIN");
    }

    fn cfg() -> hub_store::config::Config {
        hub_store::config::Config {
            money_db: "/tmp/x/bank.sqlite".into(), data_dir: "/tmp/x".into(), pin: None,
            password: Some("synthetic owner password".into()), password_hash: None, origins: vec![],
            trusted_proxy: false, trusted_proxy_from: vec!["127.0.0.1/32".into(), "::1/128".into()],
            bank_source: None, notifier: "none".into(), plugins: String::new(), agent_rate: 60,
            agent_audit_days: 365, intake_max_mb: 25, no_auth: false, bind: "127.0.0.1".into(), port: 8151,
            link_helper_env: None, receipts: false, receipts_min_free_mb: 0, statements: "/tmp/x/s.jsonl".into(),
            stale_hours: 36.0, rp_id: None, origin: None, demo: false,
        }
    }

    fn headers(pairs: &[(&'static str, &str)]) -> HeaderMap {
        let mut h = HeaderMap::new();
        for (k, v) in pairs {
            h.append(*k, HeaderValue::from_str(v).unwrap());
        }
        h
    }

    #[test]
    fn ipv6_addresses_in_one_slash_64_share_a_key() {
        let a = address_key("2001:db8:1:2::1".parse().unwrap());
        assert_eq!(a, "2001:db8:1:2::/64");
        assert_eq!(address_key("2001:db8:1:2:ffff:1:2:3".parse().unwrap()), a);
        assert_ne!(address_key("2001:db8:1:3::1".parse().unwrap()), a);
        assert_eq!(address_key("::ffff:192.0.2.7".parse().unwrap()), "192.0.2.7");
        assert_eq!(address_key("192.0.2.7".parse().unwrap()), "192.0.2.7");
        let mut c = cfg();
        c.trusted_proxy = true;
        let h = headers(&[("x-forwarded-for", "2001:db8:9:9:1::5")]);
        assert_eq!(client_ip(&h, "127.0.0.1".parse().unwrap(), &c), "2001:db8:9:9::/64");
        c.trusted_proxy = false;
        assert_eq!(client_ip(&h, "::1".parse().unwrap(), &c), "::/64");
    }

    #[test]
    fn no_sign_in_answers_only_direct_loopback_requests() {
        let c = hub_store::config::Config { no_auth: true, password: None, ..cfg() };
        for host in ["localhost:8151", "127.0.0.1:8151", "[::1]:8151", "localhost", "LOCALHOST:1"] {
            assert_eq!(host_guard(&headers(&[("host", host)]), &c, "/api/me"), None, "{host}");
        }
        for host in ["evil.example", "evil.example:8151", "127.0.0.1.evil.example", "localhost.evil.example:80", "",
            "[::1]evil.com", "[::1].evil.com:80", "[::1]:8151evil", "localhost:", "localhost:80:80"] {
            assert!(host_guard(&headers(&[("host", host)]), &c, "/api/me").is_some(), "{host}");
        }
        for proxy in PROXY_HEADERS {
            assert!(host_guard(&headers(&[("host", "127.0.0.1:8151"), (proxy, "for=192.0.2.1")]), &c, "/").is_some(), "{proxy}");
        }
        assert_eq!(host_guard(&headers(&[("host", "evil.example")]), &c, "/api/health"), None);
        let keyed = headers(&[("host", "evil:8000"), ("authorization", "Bearer mha_x")]);
        assert_eq!(host_guard(&keyed, &c, "/mcp"), None, "agent keys are checked on their own");
        assert_eq!(host_guard(&keyed, &c, "/api/receipts/upload"), None);
        assert!(host_guard(&keyed, &c, "/logos/0123456789abcdef.png").is_some(), "a made-up header opens nothing else");
        assert!(host_guard(&keyed, &c, "/api/accounts").is_some());
        let proxied = headers(&[("host", "localhost"), ("authorization", "Bearer mha_x"), ("x-forwarded-for", "192.0.2.1")]);
        assert!(host_guard(&proxied, &c, "/mcp").is_some(), "never through a proxy");
        assert_eq!(host_guard(&headers(&[("host", "evil.example")]), &c, "/").unwrap(), "cross-site request refused");
        assert!(host_guard(&headers(&[("host", "localhost"), ("forwarded", "for=x")]), &c, "/").unwrap().contains("without sign-in"));
        let pin = hub_store::config::Config { pin: Some("4242".into()), password: None, ..cfg() };
        assert!(host_guard(&headers(&[("host", "evil.example")]), &pin, "/").is_some());
        assert!(host_guard(&headers(&[("host", "localhost:1"), ("x-forwarded-for", "192.0.2.1")]), &pin, "/").unwrap().contains("short PIN"));
    }

    #[test]
    fn the_known_device_cookie_is_private_and_long_lived() {
        let plain = device_cookie_header("1.ab.cd", false);
        for part in ["mh_device=1.ab.cd", "Path=/api", "Max-Age=34560000", "HttpOnly", "SameSite=Strict"] {
            assert!(plain.contains(part), "{plain}");
        }
        assert!(!plain.contains("Secure"));
        assert!(device_cookie_header("1.ab.cd", true).ends_with("; Secure"));
        let jar = Some("mh_session=s1; mh_device=1.ab.cd");
        assert_eq!(cookie_value(jar, DEVICE_COOKIE).as_deref(), Some("1.ab.cd"));
        assert_eq!(token(jar).as_deref(), Some("s1"));
    }

    #[test]
    fn configured_origins_limit_browser_host_names() {
        let open = cfg();
        assert_eq!(host_guard(&headers(&[("host", "anything.example")]), &open, "/"), None, "no origins set: no check");
        let c = hub_store::config::Config { origins: vec!["https://hub.example.com".into(), "http://192.0.2.4:8151".into()], ..cfg() };
        for host in ["hub.example.com", "HUB.example.com:443", "192.0.2.4:8151", "localhost:8151", "127.0.0.1"] {
            assert_eq!(host_guard(&headers(&[("host", host)]), &c, "/api/login"), None, "{host}");
        }
        for host in ["evil.example", "hub.example.com:8443", "192.0.2.4", ""] {
            assert!(host_guard(&headers(&[("host", host)]), &c, "/api/login").is_some(), "{host}");
        }
        assert_eq!(host_guard(&headers(&[("host", "192.0.2.9:8151"), ("authorization", "Bearer x")]), &c, "/mcp"), None);
        assert!(host_guard(&headers(&[("host", "192.0.2.9:8151"), ("authorization", "Bearer x")]), &c, "/").is_some());
        let passkeys = hub_store::config::Config { origin: Some("https://money.example".into()), ..cfg() };
        assert_eq!(host_guard(&headers(&[("host", "money.example")]), &passkeys, "/"), None);
        assert!(host_guard(&headers(&[("host", "evil.example")]), &passkeys, "/").is_some());
    }
}
