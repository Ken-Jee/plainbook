use std::path::{Path, PathBuf};

/// The name part of a `Host` header value (`name`, `name:port`, `[v6]` or `[v6]:port`), or `None`
/// when anything else follows the name. A port must be 1 to 5 digits.
pub fn host_name(host: &str) -> Option<&str> {
    let port_ok = |p: &str| (1..=5).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit());
    if host.starts_with('[') {
        let end = host.find(']')?;
        let (name, rest) = host.split_at(end + 1);
        return (rest.is_empty() || rest.strip_prefix(':').is_some_and(port_ok)).then_some(name);
    }
    match host.split_once(':') {
        None => Some(host),
        Some((name, port)) => port_ok(port).then_some(name),
    }
}

/// True only for `localhost`, `127.0.0.1` or `[::1]`, with or without a port, in any letter case.
pub fn loopback_host(host: &str) -> bool {
    host_name(&host.trim().to_ascii_lowercase()).is_some_and(|n| matches!(n, "localhost" | "127.0.0.1" | "[::1]"))
}

/// True when a configured origin (`scheme://host[:port][/...]`) names this computer only.
fn loopback_origin(origin: &str) -> bool {
    origin
        .trim()
        .split_once("://")
        .and_then(|(_, rest)| rest.split(['/', '?', '#']).next())
        .is_some_and(loopback_host)
}

#[derive(Debug, Clone)]
pub struct Config {
    pub money_db: PathBuf,
    pub data_dir: PathBuf,
    pub pin: Option<String>,
    pub password: Option<String>,
    pub password_hash: Option<String>,
    pub origins: Vec<String>,
    pub trusted_proxy: bool,
    pub trusted_proxy_from: Vec<String>,
    pub bank_source: Option<String>,
    pub notifier: String,
    pub plugins: String,
    pub agent_rate: usize,
    pub agent_audit_days: i64,
    pub intake_max_mb: u64,
    pub no_auth: bool,
    pub bind: String,
    pub port: u16,
    pub link_helper_env: Option<String>,
    pub receipts: bool,
    pub receipts_min_free_mb: u64,
    pub statements: PathBuf,
    pub stale_hours: f64,
    pub rp_id: Option<String>,
    pub origin: Option<String>,
    /// Set by `moneyhub demo`: made-up data, so its short PIN may be served beyond this computer.
    pub demo: bool,
}

pub fn home() -> PathBuf {
    PathBuf::from(std::env::var_os("HOME").unwrap_or_default())
}

fn var(k: &str) -> Option<String> {
    std::env::var(k).ok().filter(|v| !v.is_empty())
}

pub fn expand(v: &str) -> PathBuf {
    match v.strip_prefix('~') {
        Some(rest) if rest.is_empty() || rest.starts_with('/') => {
            home().join(rest.trim_start_matches('/'))
        }
        _ => PathBuf::from(v),
    }
}

pub fn secret(name: &str) -> Result<Option<String>, String> {
    if let Some(value) = var(name) {
        return Ok(Some(value));
    }
    let Some(path) = var(&format!("{name}_FILE")) else {
        return Ok(None);
    };
    secret_file(name, &expand(&path))
}

/// Reads a private secret file: refused when group or others can read it (`chmod 600`).
pub fn secret_file(name: &str, path: &Path) -> Result<Option<String>, String> {
    use std::os::unix::fs::PermissionsExt;
    let info = std::fs::metadata(path).map_err(|_| format!("{name}_FILE points at a file that does not exist"))?;
    if info.len() == 0 {
        // An empty file holds nothing to protect: the setting is unset.
        return Ok(None);
    }
    let mode = info.permissions().mode();
    if mode & 0o077 != 0 {
        return Err(format!(
            "{name}_FILE must not be readable by group or others (chmod 600)"
        ));
    }
    let value = std::fs::read_to_string(path).map_err(|_| format!("cannot read {name}_FILE"))?;
    Ok(Some(value.trim().to_string()).filter(|s| !s.is_empty()))
}

fn list(name: &str, default: &str) -> Vec<String> {
    var(name)
        .unwrap_or_else(|| default.into())
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect()
}

fn int<T: std::str::FromStr>(k: &str, default: T) -> Result<T, String> {
    // A blank value means the default: `.env.example` lists names with nothing after them.
    match var(k).filter(|v| !v.trim().is_empty()) {
        Some(v) => v.trim().parse().map_err(|_| format!("{k} must be a whole number, 0 or more, not {v:?}")),
        None => Ok(default),
    }
}

pub fn check_private_dir(dir: &Path) -> Result<(), String> {
    if dir.is_absolute() {
        Ok(())
    } else {
        Err("the data dir must be an absolute path".into())
    }
}

impl Config {
    pub fn from_env() -> Result<Config, String> {
        let data_dir = var("MONEYHUB_DATA_DIR")
            .map(|s| expand(&s))
            .unwrap_or_else(|| PathBuf::from("/data"));
        Ok(Config {
            money_db: var("MONEYHUB_BANK_DB")
                .map(|s| expand(&s))
                .unwrap_or_else(|| data_dir.join("bank.sqlite")),
            data_dir: data_dir.clone(),
            pin: secret("MONEYHUB_PIN")?,
            password: secret("MONEYHUB_PASSWORD")?,
            password_hash: secret("MONEYHUB_PASSWORD_HASH")?,
            origins: list("MONEYHUB_ORIGINS", "")
                .into_iter()
                .map(|s| s.trim_end_matches('/').to_lowercase())
                .collect(),
            trusted_proxy: var("MONEYHUB_TRUSTED_PROXY").as_deref() == Some("1"),
            trusted_proxy_from: list("MONEYHUB_TRUSTED_PROXY_FROM", "127.0.0.1/32,::1/128"),
            bank_source: var("MONEYHUB_BANK_SOURCE"),
            notifier: var("MONEYHUB_NOTIFIER").unwrap_or_else(|| "none".into()),
            plugins: var("MONEYHUB_PLUGINS").unwrap_or_default(),
            agent_rate: int("MONEYHUB_AGENT_RATE", 60)?,
            agent_audit_days: int("MONEYHUB_AGENT_AUDIT_DAYS", 365)?,
            intake_max_mb: int("MONEYHUB_INTAKE_MAX_MB", 25)?,
            no_auth: std::env::var("MONEYHUB_NO_AUTH").is_ok_and(|v| v == "1"),
            bind: var("MONEYHUB_BIND").unwrap_or_else(|| "127.0.0.1".into()),
            port: int("MONEYHUB_PORT", 8151)?,
            link_helper_env: var("MONEYHUB_LINK_HELPER"),
            receipts: receipts_on(std::env::var("MONEYHUB_RECEIPTS").ok().as_deref()),
            receipts_min_free_mb: int("MONEYHUB_RECEIPTS_MIN_FREE_MB", 5120)?,
            statements: var("MONEYHUB_STATEMENTS")
                .map(|s| expand(&s))
                .unwrap_or_else(|| data_dir.join("bill-statements.jsonl")),
            stale_hours: 36.0,
            rp_id: var("MONEYHUB_RP_ID"),
            origin: var("MONEYHUB_ORIGIN"),
            demo: false,
        })
    }

    pub fn link_helper(&self) -> bool {
        match self.link_helper_env.as_deref() {
            Some(v @ ("0" | "1")) => v == "1",
            _ => false,
        }
    }

    pub fn hub_db(&self) -> PathBuf {
        self.data_dir.join("hub.sqlite")
    }

    pub fn session_key(&self) -> PathBuf {
        self.data_dir.join("session.key")
    }

    pub fn passkeys_db(&self) -> PathBuf {
        self.data_dir.join("passkeys.sqlite")
    }

    pub fn loopback_bind(&self) -> bool {
        matches!(self.bind.as_str(), "127.0.0.1" | "::1" | "localhost")
    }

    /// PIN sign-in (no password set) with a PIN shorter than a password must be.
    pub fn short_pin(&self) -> bool {
        !self.no_auth
            && self.password.is_none()
            && self.password_hash.is_none()
            && self.pin.as_ref().is_some_and(|p| p.chars().count() < 8)
    }

    /// No sign-in, or a short PIN: answer only direct requests made on this computer.
    pub fn local_only(&self) -> bool {
        self.no_auth || self.short_pin() && !self.demo
    }

    /// Whether the configured public address is https, so cookies are always Secure and HSTS is sent.
    pub fn https(&self) -> bool {
        self.origin
            .iter()
            .chain(self.origins.iter())
            .any(|o| o.trim().to_lowercase().starts_with("https://"))
    }

    pub fn validate(self) -> Result<Config, String> {
        check_private_dir(&self.data_dir)?;
        if self.no_auth && !self.loopback_bind() {
            return Err("MONEYHUB_NO_AUTH is only allowed on loopback".into());
        }
        // With none of MONEYHUB_PASSWORD, _HASH, _PIN or _NO_AUTH set, the first visit asks for a password
        // (with a setup code from the server's log; see server::first_run).
        if !self.no_auth
            && self
                .password
                .as_ref()
                .is_some_and(|s| s.chars().count() < 8)
        {
            return Err("MONEYHUB_PASSWORD must be at least 8 characters".into());
        }
        if self.short_pin() && !self.demo && !self.loopback_bind() {
            return Err("MONEYHUB_PIN must be at least 8 characters unless Plainbook listens only on 127.0.0.1; a password (MONEYHUB_PASSWORD) is better".into());
        }
        // A public address of its own means a proxy or port forward is intended, and local-only mode
        // must never sit behind one (the server cannot always tell a proxied request from a local one).
        // MONEYHUB_ORIGINS is left alone: in this mode it only lists pages whose keyed agent requests
        // are accepted, and never makes another host name reachable.
        if self.local_only() && self.origin.as_deref().is_some_and(|o| !loopback_origin(o)) {
            let why = if self.no_auth { "sign-in is off" } else { "the PIN is shorter than 8 characters" };
            return Err(format!(
                "MONEYHUB_ORIGIN names an address other than this computer, but {why}, so Plainbook only answers requests made on this computer and must never sit behind a proxy. Set MONEYHUB_PASSWORD to reach it from elsewhere."
            ));
        }
        if self.agent_rate == 0 {
            return Err("MONEYHUB_AGENT_RATE must be at least 1".into());
        }
        if self.agent_audit_days < 0 {
            return Err("MONEYHUB_AGENT_AUDIT_DAYS must be at least 0".into());
        }
        if self.intake_max_mb == 0 {
            return Err("MONEYHUB_INTAKE_MAX_MB must be at least 1".into());
        }
        Ok(self)
    }

    pub fn views(&self) -> views::Config {
        views::Config {
            data_dir: self.data_dir.clone(),
            stale_hours: self.stale_hours,
            link_helper: self.link_helper(),
            receipts: self.receipts,
        }
    }
}

/// Receipts are on unless `MONEYHUB_RECEIPTS` says off (`0`, `false`, `no` or `off`).
pub fn receipts_on(v: Option<&str>) -> bool {
    !matches!(v.map(|v| v.trim().to_ascii_lowercase()).as_deref(), Some("0" | "false" | "no" | "off"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn receipts_are_on_unless_turned_off() {
        for on in [None, Some(""), Some("1"), Some("yes"), Some("true")] {
            assert!(receipts_on(on), "{on:?}");
        }
        for off in ["0", "false", "FALSE", " no ", "off"] {
            assert!(!receipts_on(Some(off)), "{off}");
        }
    }

    fn base() -> Config {
        Config {
            money_db: "/tmp/x/bank.sqlite".into(), data_dir: "/tmp/x".into(), pin: None, password: None,
            password_hash: None, origins: vec![], trusted_proxy: false, trusted_proxy_from: vec![],
            bank_source: None, notifier: "none".into(), plugins: String::new(), agent_rate: 60,
            agent_audit_days: 365, intake_max_mb: 25, no_auth: false, bind: "127.0.0.1".into(), port: 8151,
            link_helper_env: None, receipts: false, receipts_min_free_mb: 0, statements: "/tmp/x/s.jsonl".into(),
            stale_hours: 36.0, rp_id: None, origin: None, demo: false,
        }
    }

    #[test]
    fn a_short_pin_is_only_allowed_on_loopback() {
        let pin = Config { pin: Some("4242".into()), ..base() };
        assert!(pin.short_pin() && pin.local_only());
        assert!(pin.clone().validate().is_ok());
        let wide = Config { bind: "0.0.0.0".into(), ..pin.clone() };
        assert!(wide.clone().validate().unwrap_err().contains("at least 8 characters"));
        assert!(Config { demo: true, ..wide }.validate().is_ok(), "the demo's made-up data may use its PIN");
        let long = Config { pin: Some("12345678".into()), bind: "0.0.0.0".into(), ..base() };
        assert!(!long.short_pin() && !long.local_only());
        assert!(long.validate().is_ok());
        let password = Config { pin: Some("1".into()), password: Some("long enough".into()), bind: "0.0.0.0".into(), ..base() };
        assert!(!password.short_pin(), "a password wins over the PIN");
    }

    #[test]
    fn local_only_mode_refuses_a_public_origin() {
        let local = |no_auth, pin: Option<&str>, origins: Vec<&str>, origin: Option<&str>| Config {
            no_auth, pin: pin.map(Into::into), origins: origins.into_iter().map(Into::into).collect(),
            origin: origin.map(Into::into), ..base()
        };
        for (no_auth, pin) in [(true, None), (false, Some("4242"))] {
            for origin in ["http://127.0.0.1:8151", "http://localhost", "http://[::1]:9/"] {
                assert!(local(no_auth, pin, vec![], Some(origin)).validate().is_ok(), "{origin}");
            }
            let err = local(no_auth, pin, vec![], Some("https://hub.example.com")).validate().unwrap_err();
            assert!(err.contains("must never sit behind a proxy"), "{err}");
            assert!(local(no_auth, pin, vec![], Some("http://192.0.2.4:8151")).validate().is_err());
            assert!(local(no_auth, pin, vec![], Some("http://localhost.evil.example")).validate().is_err());
            assert!(local(no_auth, pin, vec![], Some("http://[::1]evil.example")).validate().is_err());
            assert!(local(no_auth, pin, vec!["https://agent.example"], None).validate().is_ok(), "an agent page's origin is fine");
        }
        let long_pin = local(false, Some("12345678"), vec![], Some("https://hub.example.com"));
        assert!(long_pin.validate().is_ok(), "a full-length PIN may sit behind a proxy");
        let password = Config { password: Some("long enough".into()), ..local(false, None, vec![], Some("https://hub.example.com")) };
        assert!(password.validate().is_ok());
    }

    #[test]
    fn loopback_hosts_are_matched_exactly() {
        for host in ["localhost", "LOCALHOST:1", "127.0.0.1:8151", "[::1]", "[::1]:8151", " localhost "] {
            assert!(loopback_host(host), "{host}");
        }
        for host in ["[::1]evil.com", "[::1].evil.com:80", "[::1]:", "[::1]:80:80", "[::1]:x", "localhost:", "localhost:123456",
            "localhost:80:80", "localhost.", "127.0.0.2", "[::1%lo]", "[::ffff:127.0.0.1]", "localhost.evil.com", "localhost@evil.com", ""] {
            assert!(!loopback_host(host), "{host}");
        }
    }

    #[test]
    fn no_auth_is_local_only_and_https_follows_the_configured_origin() {
        assert!(Config { no_auth: true, ..base() }.local_only());
        assert!(Config { no_auth: true, bind: "0.0.0.0".into(), ..base() }.validate().is_err());
        assert!(!base().https());
        assert!(Config { origin: Some("https://hub.example.com".into()), ..base() }.https());
        assert!(Config { origins: vec!["https://hub.example.com".into()], ..base() }.https());
        assert!(!Config { origins: vec!["http://192.0.2.4:8151".into()], ..base() }.https());
    }
}
