use base64::{Engine, engine::general_purpose::STANDARD};
use regex::Regex;
use serde_json::{Value, json};
use std::time::Duration;
use views::py::Get;
#[derive(Debug)]
pub enum Error {
    Refused(String),
    Network(String),
    Plaid {
        status: u16,
        info: Value,
        path: String,
    },
}
impl Error {
    pub fn code(&self) -> &str {
        match self {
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
            Self::Refused(s) | Self::Network(s) => f.write_str(s),
            Self::Plaid { status, info, path } => {
                write!(f, "Plaid {path} {status}: {}", info.s("error_code"))
            }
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
        response.map_err(|_| Error::Network(format!("{method}: network request failed")))?;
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
    let payload = serde_json::from_slice::<Value>(if raw.is_empty() { b"{}" } else { &raw })
        .unwrap_or(json!({}));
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
    let (status, body) = send("POST", url, Some(b""), &[("Content-Length", "0")])?;
    if status != 200 {
        return Err(Error::Network(format!(
            "SimpleFIN claim: the bridge answered {status}"
        )));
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
    )?;
    if status != 200 {
        return Err(Error::Network(format!(
            "SimpleFIN {path}: the bridge answered {status}"
        )));
    }
    let value = serde_json::from_slice::<Value>(if body.is_empty() { b"{}" } else { &body })
        .map_err(|_| Error::Network(format!("SimpleFIN {path}: the bridge did not answer JSON")))?;
    if !value.is_object() {
        return Err(Error::Network(format!(
            "SimpleFIN {path}: the bridge did not answer a JSON object"
        )));
    }
    Ok(value)
}
pub fn redact(raw: &str, known: &[&str]) -> String {
    let mut text = raw.to_string();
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
