use crate::assets::{Assets, PUBLIC_PATHS};
use crate::auth::{Limiter, Sessions};
use crate::hub::Hub;
use crate::permission::{Access, Channel, Operation, Protected};
use axum::body::Body;
use axum::extract::{ConnectInfo, Request, State};
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode, header};
use axum::response::Response;
use bytes::Bytes;
use http_body_util::BodyExt;
use hub_store::config::Config;
use serde_json::{Map, Value, json};
use std::net::SocketAddr;
use std::sync::{Arc, Mutex, MutexGuard};
use views::Fail;

pub const MAX_BODY: usize = 64 * 1024;
pub const UPLOAD_PATH: &str = "/api/receipts/upload";
pub const JSON: &str = "application/json; charset=utf-8";
const NOT_FOUND: &[u8] = br#"{"error":"not found"}"#;

pub const APP_CSP: &str = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; \
script-src 'self'; connect-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; \
frame-ancestors 'none'";

pub fn connect_csp(nonce: &str) -> String {
    format!(
        "default-src 'self' https://cdn.plaid.com/; img-src 'self' data: https://cdn.plaid.com/; \
style-src 'self' 'unsafe-inline'; style-src-elem 'self' 'unsafe-inline'; style-src-attr 'unsafe-inline'; \
script-src 'self' 'nonce-{nonce}' https://cdn.plaid.com/link/v2/stable/link-initialize.js; frame-src https://cdn.plaid.com/; \
connect-src 'self' https://production.plaid.com/ https://sandbox.plaid.com/; object-src 'none'; base-uri 'none'; form-action 'self'; \
frame-ancestors 'none'"
    )
}

pub struct App {
    pub cfg: Config,
    pub hub: Mutex<Hub>,
    pub sessions: Sessions,
    pub limiter: Limiter,
    pub agent_limiter: Limiter,
    /// Wrong first-run setup codes are only slowed down, per address and never from this computer: a 60-bit code
    /// can't be guessed at that pace, and a lock would let anyone keep the owner from setting up a fresh server.
    pub setup_limiter: Limiter,
    pub assets: Assets,
    pub passkeys: crate::passkey::Passkeys,
    pub log: bool,
}

impl App {
    pub fn hub(&self) -> MutexGuard<'_, Hub> {
        crate::auth::lock(&self.hub)
    }
}

pub struct Out {
    pub status: u16,
    pub body: Bytes,
    pub ctype: String,
    pub extra: Vec<(&'static str, String)>,
    pub cache: &'static str,
    pub csp: Option<String>,
    pub gzip: Option<Bytes>,
}

impl Out {
    pub fn new(status: u16, body: impl Into<Bytes>, ctype: &str) -> Out {
        Out {
            status,
            body: body.into(),
            ctype: ctype.to_string(),
            extra: vec![],
            cache: "no-store",
            csp: None,
            gzip: None,
        }
    }

    pub fn json(status: u16, v: &Value) -> Out {
        Out::new(status, views::json::dumps(v), JSON)
    }

    pub fn error(status: u16, msg: &str) -> Out {
        Out::json(status, &json!({"error": msg}))
    }

    pub fn crash(class: &str) -> Out {
        Out::error(500, &format!("server error ({class})"))
    }

    pub fn with(mut self, k: &'static str, v: String) -> Out {
        self.extra.push((k, v));
        self
    }
}

/// A sign-in that could not be saved, with the reason when the owner can do something about it.
fn unsaved(e: &str) -> Out {
    if e.contains("disk is full") { Out::error(507, "The disk is full. Free some space, then try again.") } else { Out::crash("OperationalError") }
}

pub fn fail(f: Fail) -> Out {
    match f {
        Fail::Api(status, msg, extra) => {
            let mut m = Map::new();
            m.insert("error".into(), Value::String(msg));
            m.extend(extra.unwrap_or_default());
            Out::json(status, &Value::Object(m))
        }
        Fail::Crash(name) => Out::crash(name),
        Fail::Unavailable(_) => Out::crash("RuntimeError"),
    }
}

pub fn unquote(s: &str) -> String {
    percent_encoding::percent_decode_str(s)
        .decode_utf8_lossy()
        .into_owned()
}

pub fn parse_query(q: &str) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = vec![];
    for part in q.split('&') {
        let Some((k, v)) = part.split_once('=') else {
            continue;
        };
        if v.is_empty() {
            continue;
        }
        let (k, v) = (unquote(&k.replace('+', " ")), unquote(&v.replace('+', " ")));
        out.retain(|(x, _)| *x != k);
        out.push((k, v));
    }
    out
}

pub enum BodyIn {
    None,
    Bytes(Vec<u8>),
    TooLarge,
    BadLength,
}

pub fn parse_body(b: &BodyIn) -> Result<Map<String, Value>, String> {
    let raw = match b {
        BodyIn::BadLength => return Err("bad content length".into()),
        BodyIn::TooLarge => return Err("body too large".into()),
        BodyIn::None => return Ok(Map::new()),
        BodyIn::Bytes(raw) => raw,
    };
    if raw.is_empty() {
        return Ok(Map::new());
    }
    match serde_json::from_slice::<Value>(raw) {
        Ok(Value::Object(m)) => Ok(m),
        Ok(_) => Err("object expected".into()),
        Err(e) => Err(json_error(&e)),
    }
}

fn json_error(e: &serde_json::Error) -> String {
    let what = match e.classify() {
        serde_json::error::Category::Eof => "Expecting value",
        _ => "Invalid JSON",
    };
    format!("{what}: line {} column {}", e.line(), e.column())
}

pub struct Req {
    pub method: Method,
    pub path: String,
    pub query: Vec<(String, String)>,
    pub headers: HeaderMap,
    pub ip: String,
    pub body: BodyIn,
    /// The configured public address is https, so the cookie is always Secure.
    pub https: bool,
}

impl Req {
    pub fn header(&self, k: &str) -> Option<&str> {
        self.headers.get(k).and_then(|v| v.to_str().ok())
    }

    fn secure(&self) -> bool {
        self.https
            || self
                .header("x-forwarded-proto")
                .is_some_and(|v| v.eq_ignore_ascii_case("https"))
    }

    pub fn token(&self) -> Option<String> {
        crate::auth::token(self.header("cookie"))
    }

    pub fn cookie(&self, token: &str, clear: bool) -> String {
        crate::auth::cookie_header(token, clear, self.secure())
    }

    pub fn device_cookie(&self, value: &str) -> String {
        crate::auth::device_cookie_header(value, self.secure())
    }

    pub fn is_write(&self) -> bool {
        is_write(&self.method)
    }

    fn get_or_head(&self) -> bool {
        matches!(self.method, Method::GET | Method::HEAD)
    }
}

fn is_write(m: &Method) -> bool {
    matches!(
        *m,
        Method::POST | Method::PUT | Method::PATCH | Method::DELETE
    )
}

fn content_length(h: &HeaderMap) -> Result<usize, ()> {
    match h
        .get(header::CONTENT_LENGTH)
        .map(|v| v.to_str().map(str::trim))
    {
        None => Ok(0),
        Some(Ok("")) => Ok(0),
        Some(Ok(v)) => views::unicode::int(v)
            .ok_or(())
            .map(|n| if n < 0 { usize::MAX } else { n as usize }),
        Some(Err(_)) => Err(()),
    }
}

pub async fn handle(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
) -> Response {
    let (parts, body) = req.into_parts();
    let path = unquote(parts.uri.path());
    let query = parse_query(parts.uri.query().unwrap_or(""));
    let accept_gzip = parts
        .headers
        .get(header::ACCEPT_ENCODING)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.contains("gzip"));
    let head = parts.method == Method::HEAD;
    if app.log {
        eprintln!("{} {}", parts.method, route_template(&path));
    }
    let hsts = app.cfg.https();
    if let Some(why) = crate::auth::host_guard(&parts.headers, &app.cfg, &path) {
        if app.log {
            eprintln!("Plainbook: refused {} {}: host or proxy not allowed", parts.method, route_template(&path));
        }
        return finish(Out::error(403, &why), head, accept_gzip, hsts);
    }
    if path == UPLOAD_PATH {
        let out = crate::upload::route(&app, &parts, &query, body).await;
        return finish(out, head, accept_gzip, hsts);
    }
    if path == platform::intake::uploads::PATH && parts.method == Method::POST {
        let out = crate::file_upload::route(&app, &parts, &query, body).await;
        return finish(out, head, accept_gzip, hsts);
    }
    let body = if !is_write(&parts.method) {
        BodyIn::None
    } else {
        match content_length(&parts.headers) {
            Err(()) => BodyIn::BadLength,
            Ok(n) if n > MAX_BODY => BodyIn::TooLarge,
            Ok(0) => BodyIn::None,
            Ok(n) => match http_body_util::Limited::new(body, n).collect().await {
                Ok(b) => BodyIn::Bytes(b.to_bytes().into()),
                Err(_) => BodyIn::Bytes(vec![]),
            },
        }
    };
    let ip = crate::auth::client_ip(&parts.headers, peer.ip(), &app.cfg);
    let r = Req {
        method: parts.method,
        path,
        query,
        headers: parts.headers,
        ip,
        body,
        https: hsts,
    };
    let app2 = app.clone();
    let out = tokio::task::spawn_blocking(move || {
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| dispatch(&app2, &r)))
            .unwrap_or_else(|_| {
                eprintln!(
                    "Plainbook: PanicException in {} {}",
                    r.method,
                    route_template(&r.path)
                );
                Out::crash("PanicException")
            })
    })
    .await
    .unwrap_or_else(|_| Out::crash("PanicException"));
    finish(out, head, accept_gzip, hsts)
}

fn finish(out: Out, head: bool, accept_gzip: bool, hsts: bool) -> Response {
    let reason = StatusCode::from_u16(out.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    let (body, gz) = match out.gzip {
        Some(g) if accept_gzip => (g, true),
        _ => (out.body, false),
    };
    let mut b = Response::builder().status(reason);
    let h = b.headers_mut().expect("fresh builder");
    let mut set = |k: &'static str, v: &str| {
        if let Ok(v) = HeaderValue::from_str(v) {
            h.append(k, v);
        }
    };
    set("server", "plainbook");
    if out.status >= 400 {
        set("connection", "close");
    }
    set("content-type", &out.ctype);
    set("content-length", &body.len().to_string());
    set("cache-control", out.cache);
    set("x-content-type-options", "nosniff");
    set("referrer-policy", "no-referrer");
    set("x-frame-options", "DENY");
    if hsts {
        set("strict-transport-security", "max-age=31536000");
    }
    if out.ctype.starts_with("text/html") {
        set(
            "content-security-policy",
            out.csp.as_deref().unwrap_or(APP_CSP),
        );
    }
    if gz {
        set("content-encoding", "gzip");
    }
    for (k, v) in &out.extra {
        set(k, v);
    }
    b.body(if head {
        Body::empty()
    } else {
        Body::from(body)
    })
    .expect("valid response")
}

fn dispatch(app: &App, r: &Req) -> Out {
    let path = r.path.as_str();
    if path == "/mcp" || path == "/api/agent/v1" || path.starts_with("/api/agent/v1/") {
        return crate::agent::route(app, r);
    }
    if path.starts_with("/api/") && r.header("authorization").is_some() {
        return Out::error(401, "upload tokens work only for receipt uploads");
    }
    if path == "/api/health" && r.get_or_head() {
        return Out::json(200, &json!({"ok": true, "version": app.assets.version}));
    }
    if path == "/api/login" && r.method == Method::GET {
        let signed_in = app.sessions.valid(r.token().as_deref());
        return Out::json(200, &json!({"auth": app.sessions.mode(), "min_length": 8, "signed_in": signed_in}));
    }
    if path == "/api/login" && r.method == Method::POST {
        return login(app, r);
    }
    if path == "/api/setup" && r.method == Method::POST {
        return first_run(app, r);
    }
    if path == "/api/logout" && r.method == Method::POST {
        let _publication = match app.sessions.identity.publication_fence() {
            Ok(held) => held,
            Err(_) => return Out::crash("OperationalError"),
        };
        if !crate::auth::origin_ok(&r.headers, &app.cfg, true) {
            return Out::error(403, "cross-site request refused");
        }
        if app.sessions.valid(r.token().as_deref())
            && !app.sessions.valid_request_token(r.token().as_deref(), r.header(crate::auth::REQUEST_TOKEN_HEADER))
        {
            return Out::error(403, crate::auth::REQUEST_TOKEN_ERROR);
        }
        let everywhere = parse_body(&r.body).is_ok_and(|b| b.get("everywhere") == Some(&Value::Bool(true)));
        if everywhere {
            if !app.sessions.valid(r.token().as_deref()) {
                return Out::error(401, "sign in");
            }
            let ended = app.sessions.identity.connection()
                .and_then(|c| crate::identity::revoke_all(&c, crate::auth::now_f() as i64));
            return match ended {
                Ok(n) => Out::json(200, &json!({"ok": true, "ended": n})).with("set-cookie", r.cookie("", true)),
                Err(_) => Out::crash("OperationalError"),
            };
        }
        if app.sessions.identity.logout(r.token().as_deref()).is_err() {
            return Out::crash("OperationalError");
        }
        return Out::json(200, &json!({"ok": true})).with("set-cookie", r.cookie("", true));
    }
    if let Some(o) = crate::passkey::public(app, r) {
        return o;
    }
    if path.starts_with("/api/") {
        return api(app, r);
    }
    if let Some(name) = path.strip_prefix("/logos/") {
        if !r.get_or_head() {
            return Out::error(405, "method not allowed");
        }
        let Ok(actor) = app.sessions.resolve(r.token().as_deref()) else {
            return Out::error(401, "sign in");
        };
        let hub = app.hub();
        if let Err(out) = (Access {
            actor,
            channel: Channel::Browser,
        })
        .check(&hub, Some(Operation::Logo))
        {
            return out;
        }
        return match crate::logos::cached_file(&app.cfg.data_dir, name) {
            Some((body, ctype)) => {
                let mut o = Out::new(200, body, ctype);
                o.cache = "private, max-age=86400";
                o
            }
            None => Out::error(404, "not found"),
        };
    }
    if r.get_or_head() && path == "/connect" {
        let Some(page) = &app.assets.connect else {
            return Out::error(404, "not found");
        };
        let nonce = crate::passkey::b64url(&crate::auth::random_bytes::<18>());
        let body = String::from_utf8_lossy(page).replace("__NONCE__", &nonce);
        let mut o = Out::new(200, body, "text/html; charset=utf-8");
        o.csp = Some(connect_csp(&nonce));
        return o;
    }
    if r.get_or_head() && path=="/agents" {return static_file(app,r,"/agents.html");}
    if r.get_or_head() && PUBLIC_PATHS.contains(&path) {
        return static_file(app, r, path);
    }
    if r.get_or_head() {
        return static_file(app, r, "/");
    }
    Out::error(405, "method not allowed")
}

fn static_file(app: &App, r: &Req, path: &str) -> Out {
    let name = crate::assets::file_name(path);
    let Some(a) = app.assets.files.get(name) else {
        return Out::error(404, "not found");
    };
    let mut o = Out::new(200, a.body.clone(), a.ctype);
    o.gzip = a.gzip.clone();
    o.cache = if r.query.iter().any(|(k, _)| k == "v") {
        "public, max-age=31536000, immutable"
    } else {
        "no-cache"
    };
    if name == "sw.js" {
        o = o.with("service-worker-allowed", "/".into());
    }
    if o.gzip.is_some() {
        o = o.with("vary", "Accept-Encoding".into());
    }
    o
}

pub enum Attempt {
    Right,
    Wrong,
    Refused(Out),
}

fn too_many(wait: i64) -> Out {
    Out::error(429, &format!("too many attempts; try again in {wait}s")).with("retry-after", wait.to_string())
}

/// Check a password (sign-in, or the confirm step before adding a passkey) against the persistent
/// per-address lockout and the install-wide limit. A browser with a valid known-device cookie skips
/// the install-wide limit but not its address's lock. The app lock is not held while hashing.
pub fn password_attempt(app: &App, r: &Req, value: &str) -> Attempt {
    attempt(app, r, || app.sessions.check_pin(value), "wrong password")
}

/// One password guess under the lockout rules above.
fn attempt(app: &App, r: &Req, right: impl FnOnce() -> bool, wrong: &str) -> Attempt {
    let _one = crate::auth::lock(&app.sessions.hashing);
    let Ok(c) = app.sessions.identity.connection() else { return Attempt::Refused(Out::crash("OperationalError")) };
    app.sessions.prune(&c);
    let known = app.sessions.known_device(&c, crate::auth::cookie_value(r.header("cookie"), crate::auth::DEVICE_COOKIE).as_deref());
    let waiting = if known { Ok(platform::credentials::address_wait(&c, &r.ip)) } else { platform::credentials::retry(&c, &r.ip) };
    match waiting {
        Ok(wait) if wait > 0 => return Attempt::Refused(too_many(wait)),
        Err(_) => return Attempt::Refused(Out::crash("OperationalError")),
        _ => {}
    }
    if !app.limiter.allow(&r.ip) {
        return Attempt::Refused(Out::error(429, "too many attempts; wait a minute").with("retry-after", "60".into()));
    }
    if right() {
        return match platform::credentials::clear(&c, &r.ip) {
            Ok(()) => Attempt::Right,
            Err(e) => Attempt::Refused(unsaved(&e)),
        };
    }
    let failed = platform::credentials::fail(&c, &r.ip)
        .map(|wait| if known { platform::credentials::address_wait(&c, &r.ip) } else { wait });
    match failed {
        Ok(wait) if wait > 0 => {
            eprintln!("Plainbook: {wrong} from {}; password attempts from there wait {wait}s", r.ip);
            Attempt::Refused(too_many(wait))
        }
        Err(e) => Attempt::Refused(unsaved(&e)),
        _ => {
            eprintln!("Plainbook: {wrong} from {}", r.ip);
            Attempt::Wrong
        }
    }
}

/// The sign-in and first-run posts: same-site JSON only.
fn public_post(r: &Req) -> Result<Map<String, Value>, Out> {
    if r.header("sec-fetch-site")
        .is_some_and(|s| !matches!(s.trim().to_lowercase().as_str(), "same-origin" | "none"))
    {
        return Err(Out::error(403, "cross-site request refused"));
    }
    if !r
        .header("content-type")
        .unwrap_or("")
        .starts_with("application/json")
    {
        return Err(Out::error(415, "json only"));
    }
    parse_body(&r.body).map_err(|e| Out::error(400, &e))
}

/// First run: the setup code proves the visitor can see the server; the password is kept only as a hash.
fn first_run(app: &App, r: &Req) -> Out {
    let body = match public_post(r) {
        Ok(body) => body,
        Err(out) => return out,
    };
    let password = body.get("password").and_then(Value::as_str).unwrap_or("");
    if password.chars().count() < 8 {
        return Out::error(400, "use at least 8 characters");
    }
    if password.len() > 1024 {
        return Out::error(400, "that password is too long");
    }
    let code = body.get("code").and_then(Value::as_str).unwrap_or("");
    let _one = crate::auth::lock(&app.sessions.setting_up);
    if app.sessions.mode() != "setup" {
        return Out::error(409, "a password is set already; sign in");
    }
    let local = r.ip.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback());
    if !local && !app.setup_limiter.allow(&r.ip) {
        return Out::error(429, "too many attempts; wait a minute").with("retry-after", "60".into());
    }
    if !crate::first_run::check_code(&app.cfg.data_dir, code) {
        eprintln!("Plainbook: wrong setup code from {}", r.ip);
        return Out::error(401, "wrong setup code");
    }
    let made = platform::credentials::verifier(password).and_then(|hash| app.sessions.create_password(&app.cfg, hash));
    if let Err(e) = made {
        return unsaved(&e);
    }
    crate::first_run::clear_code(&app.cfg.data_dir);
    eprintln!("Plainbook: a password was created in the app; first-run setup is closed");
    signed_in(app, r, json!({"ok": true, "auth": "password"}))
}

/// A sign-in answer: the known-device cookie, then the session cookie.
fn signed_in(app: &App, r: &Req, body: Value) -> Out {
    let _publication = match app.sessions.identity.publication_fence() {
        Ok(held) => held,
        Err(_) => return Out::crash("OperationalError"),
    };
    let mut out = Out::json(200, &body);
    if !app.sessions.no_auth {
        // Before the session cookie, so clients that keep only one Set-Cookie keep the session.
        match app.sessions.identity.connection().and_then(|c| app.sessions.device_token(&c)) {
            Ok(device) => out = out.with("set-cookie", r.device_cookie(&device)),
            Err(_) => return Out::crash("OperationalError"),
        }
    }
    match app.sessions.issue() {
        Ok(token) => out.with("set-cookie", r.cookie(&token, false)),
        Err(e) => unsaved(&e),
    }
}

fn login(app: &App, r: &Req) -> Out {
    let body = match public_post(r) {
        Ok(body) => body,
        Err(out) => return out,
    };
    if app.sessions.mode() == "setup" {
        return Out::error(409, "no password yet; create one first");
    }
    let value = match body.get("password").or_else(|| body.get("pin")) {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(_) => return Out::error(400, "the password must be a string"),
    };
    if !app.sessions.no_auth {
        match password_attempt(app, r, &value) {
            Attempt::Right => {}
            Attempt::Refused(out) => return out,
            Attempt::Wrong => {
                return Out::error(401, &format!("wrong {}", app.sessions.secret_word()));
            }
        }
    }
    signed_in(app, r, json!({"ok": true, "auth": app.sessions.mode()}))
}

fn write_body(app: &App, r: &Req) -> Result<Map<String, Value>, Out> {
    if !r.is_write() {
        return Ok(Map::new());
    }
    if !crate::auth::origin_ok(&r.headers, &app.cfg, true) {
        return Err(Out::error(403, "cross-site request refused"));
    }
    let json_ct = r
        .header("content-type")
        .unwrap_or("")
        .starts_with("application/json");
    match r.body {
        BodyIn::BadLength => return Err(Out::crash("ValueError")),
        BodyIn::Bytes(_) | BodyIn::TooLarge if !json_ct => {
            return Err(Out::error(415, "json only"));
        }
        _ => {}
    }
    parse_body(&r.body).map_err(|e| Out::error(400, &format!("bad body: {e}")))
}

fn api(app: &App, r: &Req) -> Out {
    let mut hub = app.hub();
    let _publication = if r.is_write() {
        match app.sessions.identity.publication_fence() {
            Ok(held) => Some(held),
            Err(_) => return Out::crash("OperationalError"),
        }
    } else { None };
    let Ok(actor) = app.sessions.resolve(r.token().as_deref()) else {
        return Out::error(401, "sign in");
    };
    let access = Access {
        actor,
        channel: Channel::Browser,
    };
    if r.is_write() && !app.sessions.valid_request_token(r.token().as_deref(), r.header(crate::auth::REQUEST_TOKEN_HEADER)) {
        return Out::error(403, crate::auth::REQUEST_TOKEN_ERROR);
    }
    if r.path.starts_with("/api/household") {
        return Out::error(404, "not found");
    }
    if !matches!(
        r.method,
        Method::GET | Method::HEAD | Method::POST | Method::PUT | Method::PATCH | Method::DELETE
    ) { return Out::error(404, "not found"); }
    if r.path == "/api/session" && r.method == Method::GET {
        return Protected::new(Some(Operation::SessionRead), |_, _| {
            match app.sessions.request_token(r.token().as_deref()) {
                Ok(token) => Out::json(200, &json!({"csrf_required":!app.sessions.no_auth,"csrf_token":token})),
                Err(_) => Out::error(401, "sign in"),
            }
        }).run(&mut hub, &access);
    }
    if r.path == "/api/me" && r.method == Method::GET {
        return Protected::new(Some(Operation::Security), |_, access| {
        let o = &access.actor;
        Out::json(200, &json!({"instance_id":o.instance_id,"household_id":o.household_id,"actor_id":o.actor_id,"membership_id":o.membership_id,"role":"owner","sharing_enabled":false}),
        )
        }).run(&mut hub, &access);
    }
    let body = match write_body(app, r) {
        Ok(b) => b,
        Err(o) => return o,
    };
    if let Some(o) = crate::passkey::signed_in(app, &hub, r, &body, &access) {
        return o;
    }
    if hub.refresh().is_err() {
        return Out::crash("OperationalError");
    }
    route(app, &mut hub, r, &body, &access)
}

fn route(app: &App, hub: &mut Hub, r: &Req, body: &Map<String, Value>, access: &Access) -> Out {
    let path = r.path.as_str();
    let m = r.method.as_str();
    if m == "GET" && path == "/api/plugins" {
        return Protected::new(Some(Operation::Security), |hub, _| {
            Out::json(200, &hub.plugins.describe())
        })
        .run(hub, access);
    }
    if m == "GET" {
        if let Some(name) = path.strip_prefix("/api/plugins/") {
            if !hub.plugins.contains("routes", name) {
                return Out::error(404, "no such plugin route");
            }
            let operation = hub.plugins.route_permission(name).map(Operation::Plugin);
            return Protected::new(operation, move |hub, _| {
                let data = match hub.data() {
                Ok(data) => data,
                Err(error) => return fail(error),
            };
            let taxonomy = match views::db::rows(&hub.hub, "SELECT * FROM taxonomy", []) {
                Ok(rows) => rows,
                Err(_) => return Out::crash("OperationalError"),
            };
            let query = Value::Object(
                r.query
                    .iter()
                    .map(|(key, value)| (key.clone(), json!(value)))
                    .collect(),
            );
                match hub.plugins.route(name, &data.d, &taxonomy, &query) {
                Ok(value) => Out::json(200, &value),
                Err(error) => {
                        Out::error(502, &format!("plugin route failed ({})", error.class))
                    }
                }
            })
            .run(hub, access);
        }
    }

    if path == "/api/views" || path.starts_with("/api/views/") {
        return crate::agent::owner_views(hub, r, access);
    }
    if let Some(out) = crate::agent::admin(hub, r, &Value::Object(body.clone()), access) {
        return out;
    }
    if path == "/api/receipts" || path.starts_with("/api/receipts/") {
        if !app.cfg.receipts {
            return Out::error(404, "not found");
        }
        return crate::receipts::route(hub, m, path, &r.query, body, access);
    }
    if m == "GET" && views::select(path).is_some() {
        return Protected::new(Some(Operation::FinancialRead), move |hub, _| {
        let today = match crate::hub::today_fail() {
            Ok(t) => t,
            Err(f) => return fail(f),
        };
        if let Some(rep) = views::get(&hub.ctx(today), path, &r.query)
            .filter(|rep| rep.status != 404 || rep.body != NOT_FOUND)
        {
            let mut o = Out::new(rep.status, rep.body, rep.content_type);
            if rep.content_type == "application/pdf" {
                o = o.with("content-disposition", "inline".into());
            }
            if rep.content_type == "text/csv; charset=utf-8" {
                o = o.with("content-disposition", "attachment; filename=transactions.csv".into(),
                    );
                }
                return o;
            }
            Out::error(404, "not found")
        })
        .run(hub, access);
    }
    if m == "GET" && path == platform::intake::uploads::PATH {
        return Protected::new(Some(Operation::Connections), |_, _| crate::file_upload::status(app, &r.query))
            .run(hub, access);
    }
    if m == "GET" && path == "/api/connections/setup" {
        return Protected::new(Some(Operation::Connections), |hub, _| {
            let id = r.query.iter().find(|(k, _)| k == "id").map_or("", |(_, v)| v.as_str());
            crate::hub::today_fail()
                .and_then(|today| crate::connections::setup_status(&hub.ctx(today), id))
                .map_or_else(fail, |(status, value)| Out::json(status, &value))
        })
        .run(hub, access);
    }
    if let Some(handler) = crate::connections::select(m, path, body) {
        return handler.run(hub, access);
    }
    match crate::writes::select(m, path, &r.query, body) {
        Some(handler) => match r.header("idempotency-key").filter(|key| m == "POST" && !key.is_empty()) {
            Some(key) => handler.run_once(hub, access, key, &format!("{path}\n{}", Value::Object(body.clone()))),
            None => handler.run(hub, access),
        },
        None => Out::error(404, "not found"),
    }
}

pub fn route_template(path: &str) -> String {
    let segs: Vec<&str> = path.split('/').collect();
    let id = |s: &&str| !s.is_empty();
    match segs.as_slice() {
        ["", "api", "receipts", w @ ("upload" | "tokens")] => return format!("/api/receipts/{w}"),
        ["", "api", "files", "upload"] => return "/api/files/upload".into(),
        ["", "api", "receipts", "tokens", t, "revoke"] if id(t) => {
            return "/api/receipts/tokens/:id/revoke".into();
        }
        ["", "api", "receipts", t, w @ ("photo" | "delete")] if id(t) => {
            return format!("/api/receipts/:id/{w}");
        }
        ["", "api", "receipts", t] if id(t) => return "/api/receipts/:id".into(),
        ["", "api", k, t]
            if id(t)
                && matches!(
                    *k,
                    "transactions"
                        | "merchants"
                        | "merchant"
                        | "category"
                        | "folders"
                        | "recurring"
                        | "accounts"
                        | "rules"
                        | "goals"
                        | "milestones"
                        | "plan"
                        | "bills"
                        | "checks"
                        | "taxonomy"
                ) =>
        {
            return format!("/api/{k}/:id");
        }
        ["", "api", "credit", k @ ("steps" | "letters" | "scores"), t] if id(t) => {
            return format!("/api/credit/{k}/:id");
        }
        [
            "",
            "api",
            "push",
            w @ ("subscribe" | "unsubscribe" | "prefs" | "test"),
        ] => return format!("/api/push/{w}"),
        _ => {}
    }
    if path.starts_with("/api/") && path.matches('/').count() <= 2 && !path.contains(char::is_control) {
        path.to_string()
    } else if path.starts_with("/api/") {
        "/api/…".into()
    } else {
        "/…".into()
    }
}
