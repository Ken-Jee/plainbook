use base64::{Engine, alphabet, engine::{DecodePaddingMode, GeneralPurpose, GeneralPurposeConfig, general_purpose::STANDARD}};
use regex::Regex;
use serde_json::{Value, json};
use std::{sync::LazyLock, time::Duration};
use views::py::Get;
/// Reads a token that was cut short, too.
const STANDARD_NO_PAD_LOOSE: GeneralPurpose = GeneralPurpose::new(&alphabet::STANDARD, GeneralPurposeConfig::new()
    .with_decode_allow_trailing_bits(true).with_decode_padding_mode(DecodePaddingMode::Indifferent));
#[derive(Debug)]
pub enum Error {
    Refused(String),
    Network(String),
    /// The request never reached the other side: no name, no connection or no secure one.
    NotSent(String),
    Plaid {
        status: u16,
        info: Value,
        path: String,
    },
    /// SimpleFIN answered with a status that isn't 200.
    SimpleFin(u16),
    /// SimpleFIN could not be reached or read, in words for people.
    Bridge(&'static str),
    /// Another request today would be more than SimpleFIN allows. False when the clock can't tell.
    Limit(bool),
}
const UNREADABLE: &str = "SimpleFIN sent an answer that can't be read. Try again later.";
const NO_ANSWER: &str = "SimpleFIN did not answer. Check the internet connection, or wait for the next sync.";
/// What a failed request means when it went to SimpleFIN.
fn bridge(error: Error) -> Error {
    match error {
        Error::Network(what) if what.contains("could not be read") => Error::Bridge(UNREADABLE),
        Error::Network(_) => Error::Bridge(NO_ANSWER),
        Error::NotSent(_) => Error::NotSent(NO_ANSWER.into()),
        Error::Refused(_) => Error::Bridge("SimpleFIN pointed to another address, so Plainbook stopped. Try again later, or connect SimpleFIN again."),
        other => other,
    }
}
impl Error {
    pub fn code(&self) -> &str {
        match self {
            Self::SimpleFin(401) => "SIMPLEFIN_401",
            Self::SimpleFin(402) => "SIMPLEFIN_402",
            Self::SimpleFin(403) => "SIMPLEFIN_403",
            Self::SimpleFin(429) => "SIMPLEFIN_429",
            Self::Limit(_) => "SIMPLEFIN_LIMIT",
            Self::Plaid { info, .. } => info
                .at("error_code")
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("PLAID_ERROR"),
            _ => "NETWORK",
        }
    }
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Refused(s) | Self::Network(s) | Self::NotSent(s) => f.write_str(s),
            Self::Bridge(s) => f.write_str(s),
            Self::Limit(true) => f.write_str("SimpleFIN allows 24 requests a day, and Plainbook sent them in the last 24 hours. It tries again later."),
            Self::Limit(false) => f.write_str("This computer's clock jumped, so Plainbook can't tell how many of SimpleFIN's 24 requests a day are left. \
                Check the clock. Plainbook tries again within a day."),
            Self::Plaid { status, info, path } => {
                write!(f, "Plaid {path} {status}: {}", info.s("error_code"))
            }
            Self::SimpleFin(402) => f.write_str("SimpleFIN needs a payment before it sends more bank data. Check your SimpleFIN account."),
            Self::SimpleFin(401 | 403) => f.write_str("SimpleFIN refused the saved connection. Connect SimpleFIN again."),
            Self::SimpleFin(429) => f.write_str("SimpleFIN was asked too often today. Try again tomorrow."),
            Self::SimpleFin(500..) => f.write_str("SimpleFIN isn't working right now. Try again later."),
            Self::SimpleFin(status) => write!(f, "SimpleFIN did not accept the request ({status}). Try again later."),
        }
    }
}
pub type Result<T> = std::result::Result<T, Error>;
fn refused(message: impl Into<String>) -> Error {
    Error::Refused(message.into())
}
/// Set to `1` to let a release build send SimpleFIN or Plaid requests over plain http to a loopback
/// stand-in (127.0.0.1, localhost, ::1). Only the test suites use it. Debug and test builds allow the
/// stand-ins without it; release builds otherwise refuse plain http and loopback for bank traffic.
pub const LOOPBACK_TEST_FLAG: &str = "MONEYHUB_TEST_LOOPBACK_BANKS";
fn stand_ins_allowed(debug: bool, flag: Option<&str>) -> bool {
    debug || flag == Some("1")
}
/// Whether bank requests may go to a plain-http loopback stand-in (see `LOOPBACK_TEST_FLAG`).
pub fn loopback_stand_ins() -> bool {
    stand_ins_allowed(cfg!(debug_assertions), std::env::var(LOOPBACK_TEST_FLAG).ok().as_deref())
}
fn loopback_name(host: &str) -> bool {
    ["127.0.0.1", "localhost", "::1", "[::1]"].contains(&host)
}
fn host(env: &str) -> Result<&'static str> {
    match env {
        "sandbox" => Ok("sandbox.plaid.com"),
        "production" => Ok("production.plaid.com"),
        _ => Err(refused(format!("unknown Plaid env {env:?}"))),
    }
}
pub fn plaid_base(env: &str) -> Result<String> {
    let host = host(env)?;
    if let Some(test) = std::env::var("MONEYHUB_TEST_PLAID_URL")
        .ok()
        .filter(|s| !s.is_empty())
    {
        if env != "sandbox" {
            return Err(refused(
                "MONEYHUB_TEST_PLAID_URL is only honoured in sandbox",
            ));
        }
        if !loopback_stand_ins() {
            return Err(refused(format!(
                "MONEYHUB_TEST_PLAID_URL is a test setting; this build refuses it unless {LOOPBACK_TEST_FLAG}=1"
            )));
        }
        let url = url::Url::parse(&test)
            .map_err(|_| refused("MONEYHUB_TEST_PLAID_URL must be loopback http"))?;
        if url.scheme() != "http"
            || url.host_str() != Some("127.0.0.1")
            || url.port().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
            || url.path() != "/"
            || url.query().is_some()
            || url.fragment().is_some()
        {
            return Err(refused("MONEYHUB_TEST_PLAID_URL must be loopback http"));
        }
        return Ok(format!("http://127.0.0.1:{}", url.port().unwrap()));
    }
    Ok(format!("https://{host}"))
}
pub fn check_plaid(env: &str, path: &str, body: &Value) -> Result<String> {
    if !Regex::new(r"\A(/[a-z_]+)+\z").unwrap().is_match(path) {
        return Err(refused("malformed Plaid path"));
    }
    if ![
        "/link/token/create",
        "/item/public_token/exchange",
        "/transactions/sync",
        "/accounts/get",
        "/item/get",
    ]
    .contains(&path)
        && !(env == "sandbox" && path == "/sandbox/public_token/create")
    {
        return Err(refused(format!("Plaid path not allowed in {env}: {path}")));
    }
    if !body.is_object() {
        return Err(refused("Plaid body must be a JSON object"));
    }
    for field in [
        "required_if_supported_products",
        "optional_products",
        "additional_consented_products",
    ] {
        if body.get(field).is_some() {
            return Err(refused(format!("{field} is not allowed")));
        }
    }
    if let Some(uri) = body.get("redirect_uri") {
        if !uri.as_str().is_some_and(|s| {
            Regex::new(r"\Ahttps://[a-z0-9.-]+(:[0-9]{2,5})?/[A-Za-z0-9/_.-]*\z")
                .unwrap()
                .is_match(s)
        }) {
            return Err(refused("redirect_uri must be an https URL"));
        }
    }
    if path == "/link/token/create" && body.get("access_token").is_some() {
        let allowed = [
            "client_name",
            "language",
            "country_codes",
            "user",
            "access_token",
            "update",
            "redirect_uri",
        ];
        if body
            .as_object()
            .unwrap()
            .keys()
            .any(|k| !allowed.contains(&k.as_str()))
        {
            return Err(refused("update-mode Link token may not carry extra fields"));
        }
        if body.at("access_token").as_str().is_none_or(str::is_empty) {
            return Err(refused(
                "update-mode Link token needs the Item's access token",
            ));
        }
        if let Some(update) = body.get("update").filter(|v| !v.is_null()) {
            if update.as_object().is_none_or(|o| {
                o.len() != 1
                    || !o
                        .get("account_selection_enabled")
                        .is_some_and(Value::is_boolean)
            }) {
                return Err(refused("update may only set account_selection_enabled"));
            }
        }
    } else if let Some(field) = match path {
        "/link/token/create" => Some("products"),
        "/sandbox/public_token/create" => Some("initial_products"),
        _ => None,
    } {
        if body.at(field) != &json!(["transactions"]) {
            return Err(refused(format!("{path} may request ['transactions'] only")));
        }
    }
    Ok(format!("{}{path}", plaid_base(env)?))
}
/// Largest bank answer read (SimpleFIN, Plaid). Two years of a household's history fits easily.
pub const RESPONSE_LIMIT: u64 = 10 * 1024 * 1024;

/// True for an address on the public internet: not loopback, private, link-local, shared (CGNAT),
/// unique-local, multicast, documentation or reserved.
pub fn public_ip(ip: std::net::IpAddr) -> bool {
    use std::net::IpAddr;
    match ip {
        IpAddr::V4(v) => {
            let [a, b, c, _] = v.octets();
            !(v.is_private()
                || v.is_loopback()
                || v.is_link_local()
                || v.is_unspecified()
                || v.is_broadcast()
                || v.is_multicast()
                || v.is_documentation()
                || a == 0
                || a >= 240
                || (a == 100 && (64..128).contains(&b))
                || (a == 192 && b == 0 && c == 0)
                || (a == 198 && (18..20).contains(&b)))
        }
        IpAddr::V6(v) => match v.to_ipv4_mapped() {
            Some(v4) => public_ip(IpAddr::V4(v4)),
            None => {
                let first = v.segments()[0];
                !(v.is_loopback()
                    || v.is_unspecified()
                    || v.is_multicast()
                    || v.is_unique_local()
                    || v.is_unicast_link_local()
                    || (first & 0xffc0) == 0xfec0
                    || (first == 0x2001 && v.segments()[1] == 0xdb8))
            }
        },
    }
}

/// Resolves names as usual, then keeps only public addresses (plus loopback when `loopback` is
/// set), so the bank and logo fetches cannot be pointed at this machine or the local network. The
/// check runs on the addresses actually connected to, so a name cannot change between check and use.
#[derive(Debug, Default)]
pub struct PublicOnly {
    pub loopback: bool,
    inner: ureq::unversioned::resolver::DefaultResolver,
}
impl ureq::unversioned::resolver::Resolver for PublicOnly {
    fn resolve(
        &self,
        uri: &ureq::http::Uri,
        config: &ureq::config::Config,
        timeout: ureq::unversioned::transport::NextTimeout,
    ) -> std::result::Result<ureq::unversioned::resolver::ResolvedSocketAddrs, ureq::Error> {
        let found = self.inner.resolve(uri, config, timeout)?;
        let mut kept = self.empty();
        for addr in found.iter() {
            if public_ip(addr.ip()) || (self.loopback && addr.ip().is_loopback()) {
                kept.push(*addr);
            }
        }
        if kept.is_empty() {
            return Err(ureq::Error::HostNotFound);
        }
        Ok(kept)
    }
}

/// An agent whose connections go to public addresses only (and loopback when `loopback` is set).
pub fn public_agent(config: ureq::config::Config, loopback: bool) -> ureq::Agent {
    ureq::Agent::with_parts(
        config,
        ureq::unversioned::transport::DefaultConnector::default(),
        PublicOnly { loopback, ..Default::default() },
    )
}

/// Whether a request failed before it was out.
fn unsent(error: &ureq::Error) -> bool {
    use std::io::ErrorKind::*;
    match error {
        ureq::Error::HostNotFound | ureq::Error::ConnectionFailed | ureq::Error::Tls(_) | ureq::Error::Rustls(_)
        | ureq::Error::Timeout(ureq::Timeout::Resolve | ureq::Timeout::Connect) => true,
        // rustls reports a certificate it does not trust as invalid data.
        ureq::Error::Io(e) => matches!(e.kind(), ConnectionRefused | HostUnreachable | NetworkUnreachable | NetworkDown | AddrNotAvailable | InvalidData),
        _ => false,
    }
}

pub fn send(
    method: &str,
    url: &str,
    body: Option<&[u8]>,
    headers: &[(&str, &str)],
) -> Result<(u16, Vec<u8>)> {
    let config = ureq::Agent::config_builder()
        .proxy(None)
        .max_redirects(0)
        .http_status_as_error(false)
        .timeout_global(Some(Duration::from_secs(30)))
        .build();
    // Plain http is only ever allowed to a loopback stand-in (tests); everything else is https to
    // a public address.
    let stand_in = loopback_stand_ins()
        && url::Url::parse(url).is_ok_and(|u| u.scheme() == "http" && u.host_str().is_some_and(loopback_name));
    let agent = public_agent(config, stand_in);
    let response = if method == "GET" {
        let mut request = agent.get(url);
        for (k, v) in headers {
            request = request.header(*k, *v);
        }
        request.call()
    } else {
        let mut request = agent.post(url);
        for (k, v) in headers {
            request = request.header(*k, *v);
        }
        request.send(body.unwrap_or(&[]))
    };
    let mut response =
        response.map_err(|e| (if unsent(&e) { Error::NotSent } else { Error::Network })(format!("{method}: network request failed")))?;
    let status = response.status().as_u16();
    if (300..400).contains(&status) {
        return Err(refused("redirects are refused"));
    }
    let bytes = response
        .body_mut()
        .with_config()
        .limit(RESPONSE_LIMIT)
        .read_to_vec()
        .map_err(|_| Error::Network("response could not be read".into()))?;
    Ok((status, bytes))
}
pub fn plaid_post(
    env: &str,
    path: &str,
    body: &Value,
    client: &str,
    secret: &str,
) -> Result<Value> {
    let url = check_plaid(env, path, body)?;
    let bytes = serde_json::to_vec(body).map_err(|_| refused("Plaid body must be JSON"))?;
    let (status, raw) = send(
        "POST",
        &url,
        Some(&bytes),
        &[
            ("Content-Type", "application/json"),
            ("Plaid-Version", "2020-09-14"),
            ("PLAID-CLIENT-ID", client),
            ("PLAID-SECRET", secret),
        ],
    )?;
    let mut payload = serde_json::from_slice::<Value>(&raw).unwrap_or(Value::Null);
    mask_answer(&mut payload, &[client.to_owned(), secret.to_owned()]);
    if status != 200 {
        let mut info = json!({});
        for key in [
            "error_type",
            "error_code",
            "error_message",
            "display_message",
            "request_id",
        ] {
            if let Some(v) = payload.get(key).filter(|v| !v.is_null()) {
                info[key] = v.clone();
            }
        }
        return Err(Error::Plaid {
            status,
            info,
            path: path.into(),
        });
    }
    if !payload.is_object() {
        return Err(Error::Network(format!(
            "Plaid {path}: response is not a JSON object"
        )));
    }
    Ok(payload)
}
pub fn simplefin_parts(access: &str) -> Result<(String, String)> {
    if access.is_empty() || access.len() > 2048 {
        return Err(refused("the SimpleFIN access URL is malformed"));
    }
    let url =
        url::Url::parse(access).map_err(|_| refused("the SimpleFIN access URL is malformed"))?;
    let host = url.host_str().unwrap_or("");
    if !["https", "http"].contains(&url.scheme())
        || url.query().is_some()
        || url.fragment().is_some()
        || access
            .split_once("://")
            .and_then(|(_, s)| s.find('/'))
            .is_none()
    {
        return Err(refused(
            "the SimpleFIN access URL must be https with a path",
        ));
    }
    if url.scheme() == "http" && !(loopback_stand_ins() && loopback_name(host)) {
        return Err(refused("SimpleFIN credentials must travel over https"));
    }
    if url.username().is_empty() || url.password().is_none_or(str::is_empty) {
        return Err(refused(
            "the SimpleFIN access URL carries no user and password",
        ));
    }
    let decode = |s: &str| {
        url::form_urlencoded::parse(format!("v={}", s.replace('+', "%2B")).as_bytes())
            .next()
            .map(|(_, v)| v.into_owned())
            .unwrap_or_default()
    };
    let auth = STANDARD.encode(format!(
        "{}:{}",
        decode(url.username()),
        decode(url.password().unwrap())
    ));
    let rest = access.split_once("://").unwrap().1;
    let slash = rest.find('/').unwrap();
    let authority = rest[..slash].rsplit('@').next().unwrap();
    let explicit_port = if authority.starts_with('[') {
        authority.split_once("]:").map(|(_, p)| p)
    } else {
        authority.rsplit_once(':').map(|(_, p)| p)
    };
    let port = explicit_port
        .and_then(|p| p.parse::<u16>().ok())
        .map(|p| format!(":{p}"))
        .unwrap_or_default();
    let host = host.trim_matches(['[', ']']);
    let path = &rest[slash..];
    let base = format!(
        "{}://{host}{port}{}",
        url.scheme(),
        path.trim_end_matches('/')
    );
    Ok((base, auth))
}
pub fn simplefin_claim(url: &str) -> Result<String> {
    let parts = url::Url::parse(url)
        .map_err(|_| refused("the SimpleFIN setup token does not name a claim URL"))?;
    if !["https", "http"].contains(&parts.scheme())
        || !parts.username().is_empty()
        || parts.password().is_some()
        || parts.query().is_some()
        || parts.fragment().is_some()
        || url
            .split_once("://")
            .and_then(|(_, s)| s.find('/'))
            .is_none()
    {
        return Err(refused(
            "the SimpleFIN setup token does not name a claim URL",
        ));
    }
    if parts.scheme() == "http" && !(loopback_stand_ins() && parts.host_str().is_some_and(loopback_name)) {
        return Err(refused(
            "the SimpleFIN setup token must be redeemed over https",
        ));
    }
    let (status, body) = send("POST", url, Some(b""), &[("Content-Length", "0")]).map_err(bridge)?;
    if status != 200 {
        return Err(Error::Bridge("SimpleFIN did not accept the setup token. It works once: make a new one and connect again."));
    }
    let access = String::from_utf8_lossy(&body).trim().to_string();
    simplefin_parts(&access)?;
    Ok(access)
}
pub fn simplefin_get(access: &str, path: &str, params: &[(&str, String)]) -> Result<Value> {
    if path != "/accounts" {
        return Err(refused(format!("SimpleFIN path not allowed: {path}")));
    }
    let (base, auth) = simplefin_parts(access)?;
    let mut url = format!("{base}{path}");
    if !params.is_empty() {
        url.push('?');
        url.push_str(
            &url::form_urlencoded::Serializer::new(String::new())
                .extend_pairs(params.iter().map(|(k, v)| (*k, v.as_str())))
                .finish(),
        );
    }
    let (status, body) = send(
        "GET",
        &url,
        None,
        &[
            ("Accept", "application/json"),
            ("Authorization", &format!("Basic {auth}")),
        ],
    ).map_err(bridge)?;
    if status != 200 {
        return Err(Error::SimpleFin(status));
    }
    let mut value = serde_json::from_slice::<Value>(&body).ok().filter(Value::is_object).ok_or(Error::Bridge(UNREADABLE))?;
    mask_answer(&mut value, &simplefin_secrets(access));
    Ok(value)
}
/// The access URL and the parts of it that open the bank data, as a message could show them.
pub fn simplefin_secrets(access: &str) -> Vec<String> {
    let Ok((_, auth)) = simplefin_parts(access) else { return vec![access.to_owned()] };
    let raw = access.split_once("://").and_then(|(_, rest)| rest.split('/').next()?.rsplit_once('@')).map_or("", |(user, _)| user);
    let plain = STANDARD.decode(&auth).ok().and_then(|b| String::from_utf8(b).ok()).unwrap_or_default();
    let mut known = vec![access.trim_end_matches('/').to_owned(), auth.trim_end_matches('=').to_owned()];
    for pair in [raw, plain.as_str()] {
        known.push(pair.to_owned());
        if let Some((user, password)) = pair.split_once(':') {
            // A short user name like "demo" is also an ordinary word, in names and in account IDs.
            known.extend([(user, 16), (password, 6)].into_iter().filter(|(s, least)| s.len() >= *least).map(|(s, _)| s.to_owned()));
        }
    }
    known
}
/// Text from outside without passwords: the known ones, any in a web address, and Basic or Bearer headers.
/// Everything else stays as it is, so this is safe for names and descriptions too.
fn mask(raw: &str, known: Option<&Regex>) -> String {
    static RULES: LazyLock<[Regex; 4]> = LazyLock::new(|| [
        r#"([A-Za-z][A-Za-z0-9+.-]*://)[^\s/?#"'<>]*@"#,
        r#"(?i)(\bauthorization["']?\s*[:=]\s*["']?(?:basic|bearer)\s+)[^\s"',;]+"#,
        r"(?i)\b(basic\s+)([a-z0-9+/_-]{4,}=*)",
        r"(?i)\b(bearer\s+)([a-z0-9._~+/-]{8,}=*)",
    ].map(|rule| Regex::new(rule).unwrap()));
    let mut text = known.map_or_else(|| raw.to_owned(), |known| known.replace_all(raw, "[REDACTED]").into_owned());
    let [address, header, basic, bearer] = &*RULES;
    text = address.replace_all(&text, "${1}[REDACTED]@").into_owned();
    text = header.replace_all(&text, "${1}[REDACTED]").into_owned();
    // "Basic Checking" is an account; "Basic dXNlcjpwYXNz" hides a user and password.
    text = basic.replace_all(&text, |c: &regex::Captures| {
        let token = c[2].trim_end_matches('=').replace('-', "+").replace('_', "/");
        let token = &token[..token.len() - usize::from(token.len() % 4 == 1)];
        let hidden = STANDARD_NO_PAD_LOOSE.decode(token).is_ok_and(|b| b.contains(&b':') && b.iter().all(|c| (32..127).contains(c)));
        if hidden { format!("{}[REDACTED]", &c[1]) } else { c[0].to_owned() }
    }).into_owned();
    bearer.replace_all(&text, |c: &regex::Captures| {
        if c[2].bytes().any(|b| b.is_ascii_digit()) { format!("{}[REDACTED]", &c[1]) } else { c[0].to_owned() }
    }).into_owned()
}
/// Finds the known passwords in any letter case, the longest first.
fn known_rule(known: &[String]) -> Option<Regex> {
    let mut known: Vec<_> = known.iter().filter(|s| !s.is_empty()).collect();
    known.sort_by_key(|s| (std::cmp::Reverse(s.chars().count()), *s));
    let rule = known.iter().map(|s| regex::escape(s)).collect::<Vec<_>>().join("|");
    (!known.is_empty()).then(|| Regex::new(&format!("(?i){rule}")).unwrap())
}
/// `mask` on every text in a bank's answer, before anything reads it. A password can go on over a line break;
/// only then the lines are joined.
fn mask_answer(value: &mut Value, known: &[String]) {
    static BREAK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[ \t]*[\r\n]+[ \t]*").unwrap());
    fn walk(value: &mut Value, known: Option<&Regex>) {
        match value {
            Value::String(s) => {
                let (mut shown, line) = (mask(s, known), BREAK.replace_all(s, ""));
                if line != *s {
                    let joined = mask(&line, known);
                    if joined != line && joined != BREAK.replace_all(&shown, "") {
                        shown = joined;
                    }
                }
                *s = shown;
            }
            Value::Array(rows) => rows.iter_mut().for_each(|v| walk(v, known)),
            Value::Object(o) => o.values_mut().for_each(|v| walk(v, known)),
            _ => {}
        }
    }
    walk(value, known_rule(known).as_ref());
}
pub fn redact(raw: &str, known: &[&str]) -> String {
    let mut text = mask(raw, None);
    let mut known = known.to_vec();
    known.sort_by_key(|s| std::cmp::Reverse(s.len()));
    for secret in known.into_iter().filter(|s| s.len() >= 6) {
        text = text.replace(secret, "[REDACTED]");
    }
    for (pattern, replacement) in [
        (
            r"(?i)\b(access|public|link|processor)-(sandbox|development|production)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            "$1-$2-[REDACTED]",
        ),
        (
            r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            "[REDACTED-UUID]",
        ),
        (
            r#"(?i)(["']?(?:secret|client_id|access_token|public_token|link_token|plaid-secret|plaid-client-id|account_number|routing_number|wire_routing)["']?\s*[:=]\s*["']?)([^"'\s,;&}]+)"#,
            "${1}[REDACTED]",
        ),
        (r"\b(?:[0-9a-f]{24}|[0-9a-f]{30})\b", "[REDACTED-ID]"),
    ] {
        text = Regex::new(pattern)
            .unwrap()
            .replace_all(&text, replacement)
            .into_owned();
    }
    let digits = Regex::new(r"\d{8,17}").unwrap();
    let mut end = 0;
    let mut out = String::new();
    for m in digits.find_iter(&text) {
        let left = text[..m.start()].chars().next_back();
        let right = text[m.end()..].chars().next();
        if left.is_none_or(|c| !c.is_numeric() && c != '.')
            && right.is_none_or(|c| !c.is_numeric() && c != '.')
        {
            out.push_str(&text[end..m.start()]);
            out.push_str("[REDACTED-NUM]");
            end = m.end();
        }
    }
    out.push_str(&text[end..]);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_password_never_gets_through_but_ordinary_names_do() {
        let secrets = simplefin_secrets("https://demo:p%40ssword-9@bridge.example/simplefin");
        let known = known_rule(&secrets);
        let known = known.as_ref();
        let auth = STANDARD.encode("someone:else");
        for (raw, shown) in [
            ("cannot read https://demo:p%40ssword-9@bridge.example/simplefin/accounts".to_owned(), "cannot read [REDACTED]/accounts".to_owned()),
            ("refused p@ssword-9".into(), "refused [REDACTED]".into()),
            ("refused P@SSWORD-9".into(), "refused [REDACTED]".into()),
            ("see ftp://me:pw-1@x.example/a now".into(), "see ftp://[REDACTED]@x.example/a now".into()),
            (format!("Authorization: Basic {auth}"), "Authorization: Basic [REDACTED]".into()),
            (format!("sent basic {auth}"), "sent basic [REDACTED]".into()),
            (format!("sent Basic {}", &auth[..13]), "sent Basic [REDACTED]".into()),
            ("Bearer abc123def456".into(), "Bearer [REDACTED]".into()),
        ] {
            assert_eq!(mask(&raw, known), shown);
        }
        for name in ["Basic Checking", "BASIC FITNESS 12345678", "BEARER BONDS FUND", "PRE-AUTHORIZATION: HOTEL", "demo savings", "shop@example.com", "https://example.com/@shop", "AMZN*12345678901"] {
            assert_eq!(mask(name, known), name);
        }
    }

    #[test]
    fn a_password_over_two_lines_is_hidden_and_other_lines_stay() {
        let secrets = simplefin_secrets("https://demo:p%40ssword-9@bridge.example/simplefin");
        for (raw, shown) in [("refused p@ss\r\n  word-9 today", "refused [REDACTED] today"), ("see https://me:pw\n-1@x.example/a", "see https://[REDACTED]@x.example/a"),
            ("first p@ssword-9\nsecond", "first [REDACTED]\nsecond"), ("Bean Cafe\n12 Main St", "Bean Cafe\n12 Main St")] {
            let mut value = json!({"msg": raw});
            mask_answer(&mut value, &secrets);
            assert_eq!(value["msg"], shown);
        }
    }

    #[test]
    fn loopback_stand_ins_need_a_debug_build_or_the_test_flag() {
        assert!(!stand_ins_allowed(false, None), "a release build refuses by default");
        assert!(!stand_ins_allowed(false, Some("")));
        assert!(!stand_ins_allowed(false, Some("yes")));
        assert!(stand_ins_allowed(false, Some("1")));
        assert!(stand_ins_allowed(true, None));
        assert_eq!(loopback_stand_ins(), cfg!(debug_assertions) || std::env::var(LOOPBACK_TEST_FLAG).as_deref() == Ok("1"));
    }

    #[test]
    fn plain_http_is_refused_beyond_loopback_in_every_build() {
        let e = simplefin_parts("http://user:pass@bridge.example/simplefin").unwrap_err().to_string();
        assert!(e.contains("https"), "{e}");
        assert!(simplefin_claim("http://bridge.example/claim").unwrap_err().to_string().contains("https"));
        if loopback_stand_ins() {
            assert!(simplefin_parts("http://user:pass@127.0.0.1:9/simplefin").is_ok());
        } else {
            assert!(simplefin_parts("http://user:pass@127.0.0.1:9/simplefin").is_err());
        }
    }
}
