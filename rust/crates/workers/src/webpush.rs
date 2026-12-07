
use std::io::Read;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, ToSocketAddrs};
use std::time::Duration;

use aes_gcm::aead::{Aead, KeyInit, Nonce};
use aes_gcm::Aes128Gcm;
use base64::Engine;
use hmac::{Hmac, Mac};
use p256::ecdsa::signature::Signer;
use p256::ecdsa::{Signature, SigningKey};
use p256::elliptic_curve::sec1::ToSec1Point;
use p256::{PublicKey, SecretKey};
use sha2::Sha256;

pub const ALLOWED_HOSTS: [&str; 3] = ["web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com"];
pub const ALLOWED_SUFFIXES: [&str; 3] = [".push.apple.com", ".notify.windows.com", ".push.services.mozilla.com"];
pub const RECORD_SIZE: usize = 4096;
pub const TTL_S: i64 = 12 * 3600;
pub const DEFAULT_SUB: &str = "mailto:moneyhub@example.invalid";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused(pub String);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unavailable(pub String);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BadKeys(pub String);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SendError {
    Refused(String),
    Network(String),
    BadKeys(String),
    Unavailable(String),
}

impl std::fmt::Display for SendError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            SendError::Refused(m) | SendError::Network(m) | SendError::BadKeys(m) | SendError::Unavailable(m) => f.write_str(m),
        }
    }
}

macro_rules! message {
    ($($t:ty),*) => {$(
        impl std::fmt::Display for $t {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str(&self.0)
            }
        }
    )*};
}
message!(Refused, Unavailable, BadKeys);

impl From<Refused> for SendError {
    fn from(e: Refused) -> Self {
        SendError::Refused(e.0)
    }
}
impl From<Unavailable> for SendError {
    fn from(e: Unavailable) -> Self {
        SendError::Unavailable(e.0)
    }
}
impl From<BadKeys> for SendError {
    fn from(e: BadKeys) -> Self {
        SendError::BadKeys(e.0)
    }
}

pub fn b64u(data: &[u8]) -> String {
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(data)
}

pub fn b64u_dec(s: &str) -> Result<Vec<u8>, BadKeys> {
    let s = s.trim();
    if s.is_empty() || s.len() > 2048 {
        return Err(BadKeys("bad base64url".into()));
    }
    base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(s)
        .or_else(|_| base64::engine::general_purpose::URL_SAFE.decode(s))
        .map_err(|_| BadKeys("bad base64url".into()))
}

pub fn valid_public_key(s: &str) -> bool {
    b64u_dec(s).is_ok_and(|raw| raw.len() == 65 && raw[0] == 4)
}

pub fn valid_auth(s: &str) -> bool {
    b64u_dec(s).is_ok_and(|raw| raw.len() == 16)
}

pub fn host_allowed(host: &str) -> bool {
    let host = host.to_lowercase();
    let host = host.trim_end_matches('.');
    ALLOWED_HOSTS.contains(&host) || ALLOWED_SUFFIXES.iter().any(|sfx| host.ends_with(sfx) && host.len() > sfx.len())
}

struct Split {
    scheme: String,
    netloc: String,
    path: String,
    query: String,
}

impl Split {
    fn hostinfo(&self) -> (&str, Option<&str>) {
        let hi = self.netloc.rsplit_once('@').map_or(self.netloc.as_str(), |(_, h)| h);
        let (host, port) = match hi.split_once('[') {
            Some((_, br)) => {
                let (h, rest) = br.split_once(']').unwrap_or((br, ""));
                (h, rest.split_once(':').map_or("", |(_, p)| p))
            }
            None => hi.split_once(':').unwrap_or((hi, "")),
        };
        (host, Some(port).filter(|p| !p.is_empty()))
    }

    fn hostname(&self) -> Option<String> {
        let (host, _) = self.hostinfo();
        if host.is_empty() {
            return None;
        }
        Some(match host.split_once('%') {
            Some((h, zone)) => format!("{}%{zone}", h.to_lowercase()),
            None => host.to_lowercase(),
        })
    }

    fn port(&self) -> Result<Option<u32>, ()> {
        let Some(p) = self.hostinfo().1 else { return Ok(None) };
        if !p.bytes().all(|b| b.is_ascii_digit()) {
            return Err(());
        }
        let digits = p.trim_start_matches('0');
        if digits.len() > 5 {
            return Err(());
        }
        let n: u32 = if digits.is_empty() { 0 } else { digits.parse().map_err(|_| ())? };
        if n > 65535 {
            return Err(());
        }
        Ok(Some(n))
    }
}

fn urlsplit(url: &str) -> Result<Split, ()> {
    let url: String = url.trim_start_matches(|c: char| c <= ' ').chars().filter(|c| !matches!(c, '\t' | '\r' | '\n')).collect();
    let mut scheme = String::new();
    let mut rest = url.as_str();
    if let Some(i) = url.find(':') {
        let s = &url[..i];
        if i > 0 && s.as_bytes()[0].is_ascii_alphabetic() && s.chars().all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c)) {
            scheme = s.to_ascii_lowercase();
            rest = &url[i + 1..];
        }
    }
    let mut netloc = "";
    if let Some(r) = rest.strip_prefix("//") {
        let d = r.find(['/', '?', '#']).unwrap_or(r.len());
        netloc = &r[..d];
        rest = &r[d..];
        let (open, close) = (netloc.contains('['), netloc.contains(']'));
        if open != close || (open && !bracketed_netloc_ok(netloc)) {
            return Err(());
        }
    }
    let rest = rest.split_once('#').map_or(rest, |(a, _)| a);
    let (path, query) = rest.split_once('?').unwrap_or((rest, ""));
    Ok(Split { scheme, netloc: netloc.into(), path: path.into(), query: query.into() })
}

fn bracketed_netloc_ok(netloc: &str) -> bool {
    let hp = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let host = match hp.split_once('[') {
        Some((before, br)) => {
            let (h, port) = br.split_once(']').unwrap_or((br, ""));
            if !before.is_empty() || (!port.is_empty() && !port.starts_with(':')) {
                return false;
            }
            h
        }
        None => hp.split_once(':').map_or(hp, |(h, _)| h),
    };
    match host.strip_prefix('v') {
        Some(fut) => {
            let hex = fut.bytes().take_while(u8::is_ascii_hexdigit).count();
            hex > 0 && fut[hex..].strip_prefix('.').is_some_and(|tail| !tail.is_empty())
        }
        None => matches!(ip_address(host), Some(IpAddr::V6(_))),
    }
}

fn ip_address(s: &str) -> Option<IpAddr> {
    if let Ok(v4) = s.parse::<Ipv4Addr>() {
        return Some(IpAddr::V4(v4));
    }
    let addr = match s.split_once('%') {
        Some((a, zone)) if !zone.is_empty() && !zone.contains('%') => a,
        Some(_) => return None,
        None => s,
    };
    addr.parse::<Ipv6Addr>().ok().map(IpAddr::V6)
}

pub fn check_endpoint(url: &str) -> Result<(String, u16, String), Refused> {
    let refuse = |m: &str| Err(Refused(m.into()));
    if url.chars().count() > 1024 || url.contains(['\r', '\n', '\t', ' ']) {
        return refuse("bad endpoint");
    }
    let Ok(p) = urlsplit(url) else { return refuse("bad endpoint") };
    if p.scheme != "https" {
        return refuse("endpoint must be https");
    }
    if p.netloc.contains('@') {
        return refuse("endpoint must not carry user info");
    }
    let host = p.hostname().unwrap_or_default().to_lowercase();
    let port = match p.port() {
        Err(()) => return refuse("bad port"),
        Ok(None | Some(0)) => 443,
        Ok(Some(n)) => n,
    };
    if port != 443 {
        return refuse("endpoint must use port 443");
    }
    if ip_address(&host).is_some() {
        return refuse("endpoint must be a push service name, not an address");
    }
    if !host_allowed(&host) {
        return refuse("not a known push service");
    }
    let mut path = if p.path.is_empty() { "/".to_string() } else { p.path };
    if !p.query.is_empty() {
        path = format!("{path}?{}", p.query);
    }
    Ok((host, 443, path))
}

fn v4_in(ip: Ipv4Addr, net: [u8; 4], len: u32) -> bool {
    let mask = if len == 0 { 0 } else { u32::MAX << (32 - len) };
    u32::from(ip) & mask == u32::from(Ipv4Addr::from(net)) & mask
}

fn v6_in(ip: Ipv6Addr, net: &str, len: u32) -> bool {
    let net: Ipv6Addr = net.parse().expect("a constant network");
    let mask = if len == 0 { 0 } else { u128::MAX << (128 - len) };
    u128::from(ip) & mask == u128::from(net) & mask
}

pub fn is_global(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            const PRIVATE: [([u8; 4], u32); 14] = [
                ([0, 0, 0, 0], 8), ([10, 0, 0, 0], 8), ([127, 0, 0, 0], 8), ([169, 254, 0, 0], 16), ([172, 16, 0, 0], 12),
                ([192, 0, 0, 0], 24), ([192, 0, 0, 170], 31), ([192, 0, 2, 0], 24), ([192, 168, 0, 0], 16), ([198, 18, 0, 0], 15),
                ([198, 51, 100, 0], 24), ([203, 0, 113, 0], 24), ([240, 0, 0, 0], 4), ([255, 255, 255, 255], 32),
            ];
            let excepted = v4_in(v4, [192, 0, 0, 9], 32) || v4_in(v4, [192, 0, 0, 10], 32);
            let private = PRIVATE.iter().any(|(n, l)| v4_in(v4, *n, *l)) && !excepted;
            !private && !v4_in(v4, [100, 64, 0, 0], 10) && !v4_in(v4, [224, 0, 0, 0], 4)
        }
        IpAddr::V6(v6) => {
            if let Some(v4) = v6.to_ipv4_mapped() {
                return is_global(IpAddr::V4(v4));
            }
            if v6_in(v6, "64:ff9b::", 96) {
                return is_global(IpAddr::V4(Ipv4Addr::from(u128::from(v6) as u32)));
            }
            const PRIVATE: [(&str, u32); 10] = [
                ("::1", 128), ("::", 128), ("64:ff9b:1::", 48), ("100::", 64), ("2001::", 23), ("2001:db8::", 32),
                ("2002::", 16), ("3fff::", 20), ("fc00::", 7), ("fe80::", 10),
            ];
            const EXCEPTIONS: [(&str, u32); 6] =
                [("2001:1::1", 128), ("2001:1::2", 128), ("2001:3::", 32), ("2001:4:112::", 48), ("2001:20::", 28), ("2001:30::", 28)];
            let private = PRIVATE.iter().any(|(n, l)| v6_in(v6, n, *l)) && !EXCEPTIONS.iter().any(|(n, l)| v6_in(v6, n, *l));
            !private && !v6_in(v6, "ff00::", 8) && !v6_in(v6, "fec0::", 10)
        }
    }
}

pub fn resolve_public(host: &str, port: u16) -> Result<Vec<SocketAddr>, SendError> {
    let addrs: Vec<SocketAddr> = (host, port)
        .to_socket_addrs()
        .map_err(|e| SendError::Network(format!("cannot resolve the push service now ({:?})", e.kind())))?
        .collect();
    if addrs.is_empty() {
        return Err(SendError::Network("cannot resolve the push service now (no address)".into()));
    }
    if addrs.iter().any(|a| !is_global(a.ip())) {
        return Err(SendError::Refused("the push service resolved to a non-public address".into()));
    }
    Ok(addrs)
}

fn random<const N: usize>() -> [u8; N] {
    let mut b = [0u8; N];
    getrandom::fill(&mut b).expect("the OS random source");
    b
}

fn random_secret() -> SecretKey {
    loop {
        if let Ok(k) = SecretKey::from_slice(&random::<32>()) {
            return k;
        }
    }
}

fn point(key: &PublicKey) -> Vec<u8> {
    key.to_sec1_point(false).as_bytes().to_vec()
}

pub fn generate_key() -> (String, String) {
    let k = random_secret();
    (b64u(&k.to_bytes()), b64u(&point(&k.public_key())))
}

fn load_private(b64: &str) -> Result<SecretKey, Unavailable> {
    let raw = b64u_dec(b64).map_err(|_| Unavailable("the VAPID key is not base64url".into()))?;
    if raw.len() != 32 {
        return Err(Unavailable("the VAPID key is not a 32-byte P-256 scalar".into()));
    }
    SecretKey::from_slice(&raw).map_err(|_| Unavailable("the VAPID key is not a valid P-256 scalar".into()))
}

pub fn public_from_private(private_b64: &str) -> Result<String, Unavailable> {
    Ok(b64u(&point(&load_private(private_b64)?.public_key())))
}

fn json_str(s: &str) -> String {
    String::from_utf8(views::json::dumps(&serde_json::Value::from(s))).expect("ASCII")
}

pub fn vapid_header(endpoint: &str, private_b64: &str, sub: &str, now_unix: i64) -> Result<String, Unavailable> {
    let key = load_private(private_b64)?;
    let (scheme, host) = match urlsplit(endpoint) {
        Ok(p) => (p.scheme.clone(), p.hostname().unwrap_or_else(|| "None".into())),
        Err(()) => (String::new(), "None".into()),
    };
    let claims = format!(
        "{{\"aud\":{},\"exp\":{},\"sub\":{}}}",
        json_str(&format!("{scheme}://{host}")),
        now_unix + TTL_S,
        json_str(sub)
    );
    let head = b64u(br#"{"typ":"JWT","alg":"ES256"}"#);
    let body = b64u(claims.as_bytes());
    let signing = format!("{head}.{body}");
    let sig: Signature = SigningKey::from(&key).sign(signing.as_bytes());
    Ok(format!("vapid t={signing}.{}, k={}", b64u(&sig.to_bytes()), b64u(&point(&key.public_key()))))
}

fn hmac256(key: &[u8], data: &[&[u8]]) -> [u8; 32] {
    let mut m = <Hmac<Sha256> as KeyInit>::new_from_slice(key).expect("HMAC takes any key length");
    for d in data {
        m.update(d);
    }
    m.finalize().into_bytes().into()
}

fn record_keys(auth: &[u8], ecdh: &[u8], ua_public: &[u8], as_public: &[u8], salt: &[u8]) -> ([u8; 16], [u8; 12]) {
    let ikm = hmac256(&hmac256(auth, &[ecdh]), &[b"WebPush: info\x00", ua_public, as_public, b"\x01"]);
    let prk = hmac256(salt, &[&ikm]);
    let cek = hmac256(&prk, &[b"Content-Encoding: aes128gcm\x00\x01"]);
    let nonce = hmac256(&prk, &[b"Content-Encoding: nonce\x00\x01"]);
    (cek[..16].try_into().expect("16 bytes"), nonce[..12].try_into().expect("12 bytes"))
}

pub fn encrypt(
    plaintext: &[u8],
    ua_public_b64: &str,
    auth_b64: &str,
    as_private: Option<&str>,
    salt: Option<[u8; 16]>,
    pad_to: usize,
) -> Result<Vec<u8>, BadKeys> {
    let ua_public = b64u_dec(ua_public_b64)?;
    let auth = b64u_dec(auth_b64)?;
    if ua_public.len() != 65 || ua_public[0] != 4 || auth.len() != 16 {
        return Err(BadKeys("bad subscription keys".into()));
    }
    let ua_key = PublicKey::from_sec1_bytes(&ua_public).map_err(|_| BadKeys("bad subscription keys".into()))?;
    let as_key = match as_private {
        Some(b64) => load_private(b64).map_err(|e| BadKeys(e.0))?,
        None => random_secret(),
    };
    let as_public = point(&as_key.public_key());
    let salt = salt.unwrap_or_else(random::<16>);
    let ecdh = as_key.diffie_hellman(&ua_key);
    let (cek, nonce) = record_keys(&auth, ecdh.raw_secret_bytes(), &ua_public, &as_public, &salt);
    let mut record = Vec::with_capacity(plaintext.len().max(pad_to) + 1);
    record.extend_from_slice(plaintext);
    record.push(2);
    record.resize(record.len() + pad_to.saturating_sub(plaintext.len()), 0);
    if record.len() + 16 > RECORD_SIZE {
        return Err(BadKeys("payload too large for one record".into()));
    }
    let sealed = Aes128Gcm::new_from_slice(&cek)
        .expect("a 16-byte key")
        .encrypt(&Nonce::<Aes128Gcm>::from(nonce), record.as_slice())
        .map_err(|_| BadKeys("cannot encrypt".into()))?;
    let mut out = Vec::with_capacity(21 + as_public.len() + sealed.len());
    out.extend_from_slice(&salt);
    out.extend_from_slice(&(RECORD_SIZE as u32).to_be_bytes());
    out.push(as_public.len() as u8);
    out.extend_from_slice(&as_public);
    out.extend_from_slice(&sealed);
    Ok(out)
}

pub fn decrypt(body: &[u8], ua_private_b64: &str, auth_b64: &str) -> Result<Vec<u8>, BadKeys> {
    let bad = || BadKeys("cannot decrypt".into());
    let ua_key = load_private(ua_private_b64).map_err(|e| BadKeys(e.0))?;
    if body.len() < 21 {
        return Err(bad());
    }
    let idlen = body[20] as usize;
    let as_public = body.get(21..21 + idlen).ok_or_else(bad)?;
    let as_key = PublicKey::from_sec1_bytes(as_public).map_err(|_| bad())?;
    let ua_public = point(&ua_key.public_key());
    let ecdh = ua_key.diffie_hellman(&as_key);
    let (cek, nonce) = record_keys(&b64u_dec(auth_b64)?, ecdh.raw_secret_bytes(), &ua_public, as_public, &body[..16]);
    let record = Aes128Gcm::new_from_slice(&cek)
        .expect("a 16-byte key")
        .decrypt(&Nonce::<Aes128Gcm>::from(nonce), &body[21 + idlen..])
        .map_err(|_| bad())?;
    let end = record.iter().rposition(|&b| b != 0).map_or(0, |i| i + 1);
    Ok(record[..end.saturating_sub(1)].to_vec())
}

pub trait Transport {
    fn post(&self, host: &str, port: u16, path: &str, headers: &[(String, String)], body: &[u8]) -> Result<u16, SendError>;
}

pub struct Https;

#[derive(Debug)]
struct Pinned(Vec<SocketAddr>);

impl ureq::unversioned::resolver::Resolver for Pinned {
    fn resolve(
        &self,
        _uri: &ureq::http::Uri,
        _config: &ureq::config::Config,
        _timeout: ureq::unversioned::transport::NextTimeout,
    ) -> Result<ureq::unversioned::resolver::ResolvedSocketAddrs, ureq::Error> {
        let mut out = self.empty();
        for a in self.0.iter().take(16) {
            out.push(*a);
        }
        Ok(out)
    }
}

impl Transport for Https {
    fn post(&self, host: &str, port: u16, path: &str, headers: &[(String, String)], body: &[u8]) -> Result<u16, SendError> {
        if port != 443 || !host_allowed(host) || !path.starts_with('/') {
            return Err(SendError::Refused("not a known push service".into()));
        }
        let addrs = resolve_public(host, port)?;
        let tls = ureq::tls::TlsConfig::builder().root_certs(ureq::tls::RootCerts::PlatformVerifier).build();
        let config = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .max_redirects(0)
            .proxy(None)
            .timeout_global(Some(Duration::from_secs(15)))
            .tls_config(tls)
            .build();
        let agent = ureq::Agent::with_parts(config, ureq::unversioned::transport::DefaultConnector::default(), Pinned(addrs));
        let mut req = agent.post(format!("https://{host}{path}"));
        for (k, v) in headers {
            req = req.header(k, v);
        }
        let net = |e: &dyn std::fmt::Display| SendError::Network(format!("push service: {e}"));
        let mut resp = req.send(body).map_err(|e| net(&e))?;
        let status = resp.status().as_u16();
        let mut sink = Vec::new();
        resp.body_mut().as_reader().take(4096).read_to_end(&mut sink).map_err(|e| net(&e))?;
        Ok(status)
    }
}

#[allow(clippy::too_many_arguments)]
pub fn send(
    sub_endpoint: &str,
    sub_p256dh: &str,
    sub_auth: &str,
    payload_json: &[u8],
    private_b64: &str,
    subject: &str,
    ttl: i64,
    urgency: &str,
    topic: Option<&str>,
    transport: &dyn Transport,
) -> Result<u16, SendError> {
    let (host, port, path) = check_endpoint(sub_endpoint)?;
    let body = encrypt(payload_json, sub_p256dh, sub_auth, None, None, 256)?;
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64);
    let mut headers: Vec<(String, String)> = vec![
        ("TTL".into(), ttl.to_string()),
        ("Urgency".into(), urgency.into()),
        ("Content-Encoding".into(), "aes128gcm".into()),
        ("Content-Type".into(), "application/octet-stream".into()),
        ("Content-Length".into(), body.len().to_string()),
        ("Authorization".into(), vapid_header(sub_endpoint, private_b64, subject, now)?),
    ];
    if let Some(t) = topic.filter(|t| !t.is_empty()) {
        headers.push(("Topic".into(), t.chars().take(32).collect()));
    }
    transport.post(&host, port, &path, &headers, &body)
}
