use crate::auth::now_f;
use crate::auth::lock;
use crate::http::{App, Out, Req, parse_body};
use hub_store::config::Config;
use hub_store::hubdb::now;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use std::collections::HashMap;
use std::path::Path;
use std::sync::Mutex;
use webauthn_rs::prelude::{
    Passkey, PasskeyAuthentication, PasskeyRegistration, PublicKeyCredential, RegisterPublicKeyCredential, Url, Uuid, Webauthn,
    WebauthnBuilder,
};

const CHALLENGE_S: f64 = 120.0;
const PIN_FRESH_S: f64 = 300.0;
/// Pending sign-ins and registrations are kept in separate pools, so a flood of anonymous sign-in
/// starts cannot push out the owner's registration.
const MAX_SIGN_INS: usize = 256;
const MAX_REGISTRATIONS: usize = 16;
/// Anonymous sign-in starts allowed per address (IPv6 /64) per minute.
const STARTS_PER_MINUTE: usize = 10;
const LABEL_MAX: usize = 40;

pub fn b64url(b: &[u8]) -> String {
    const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut s = String::with_capacity(b.len() * 4 / 3 + 3);
    for c in b.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for i in 0..=c.len() {
            s.push(A[(n >> (18 - 6 * i) & 63) as usize] as char);
        }
    }
    s
}

enum Pending {
    Register { state: PasskeyRegistration, label: String, session: String, at: f64 },
    SignIn { state: PasskeyAuthentication, at: f64 },
}

impl Pending {
    fn at(&self) -> f64 {
        match self {
            Pending::Register { at, .. } | Pending::SignIn { at, .. } => *at,
        }
    }
}

struct On {
    wa: Webauthn,
    db: Mutex<Connection>,
}

pub struct Passkeys {
    on: Option<On>,
    sign_ins: Mutex<HashMap<String, Pending>>,
    registrations: Mutex<HashMap<String, Pending>>,
    starts: crate::auth::Limiter,
    pin_at: Mutex<HashMap<String, f64>>,
}

fn origin_ok(u: &Url) -> bool {
    u.scheme() == "https" || (u.scheme() == "http" && u.host_str() == Some("localhost"))
}

fn open_db(p: &Path) -> rusqlite::Result<Connection> {
    crate::identity::passkey_db(p)
}

impl Passkeys {
    pub fn new(cfg: &Config) -> Result<Passkeys, String> {
        let on = match (&cfg.rp_id, &cfg.origin) {
            (Some(rp), Some(origin)) => {
                let url = Url::parse(origin).map_err(|e| format!("MONEYHUB_ORIGIN: {e}"))?;
                if !origin_ok(&url) {
                    return Err("MONEYHUB_ORIGIN must be https (passkeys need a secure origin)".into());
                }
                let wa = WebauthnBuilder::new(rp, &url)
                    .and_then(|b| b.rp_name("Plainbook").build())
                    .map_err(|_| "MONEYHUB_RP_ID must be the origin's host or a parent domain of it".to_string())?;
                let db = open_db(&cfg.passkeys_db()).map_err(|e| format!("passkeys store: {e}"))?;
                Some(On { wa, db: Mutex::new(db) })
            }
            _ => None,
        };
        Ok(Passkeys {
            on,
            sign_ins: Mutex::new(HashMap::new()),
            registrations: Mutex::new(HashMap::new()),
            starts: crate::auth::Limiter::new(STARTS_PER_MINUTE, 60.0),
            pin_at: Mutex::new(HashMap::new()),
        })
    }

    fn pool(&self, p: &Pending) -> (&Mutex<HashMap<String, Pending>>, usize) {
        match p {
            Pending::SignIn { .. } => (&self.sign_ins, MAX_SIGN_INS),
            Pending::Register { .. } => (&self.registrations, MAX_REGISTRATIONS),
        }
    }

    fn put(&self, p: Pending) -> String {
        let (pool, max) = self.pool(&p);
        let mut m = lock(pool);
        let now = now_f();
        m.retain(|_, v| now - v.at() < CHALLENGE_S);
        if m.len() >= max
            && let Some(oldest) = m.iter().min_by(|a, b| a.1.at().total_cmp(&b.1.at())).map(|(k, _)| k.clone())
        {
            m.remove(&oldest);
        }
        let id = crate::auth::random_hex(16);
        m.insert(id.clone(), p);
        id
    }

    fn take(&self, pool: &Mutex<HashMap<String, Pending>>, id: &str) -> Option<Pending> {
        lock(pool).remove(id).filter(|p| now_f() - p.at() < CHALLENGE_S)
    }

    fn pin_fresh(&self, session: &str) -> bool {
        lock(&self.pin_at).get(session).is_some_and(|t| now_f() - t < PIN_FRESH_S)
    }
}

fn active(db: &Connection) -> rusqlite::Result<Vec<(i64, Passkey)>> {
    let mut st = db.prepare("SELECT id, passkey FROM passkeys WHERE revoked_at IS NULL ORDER BY id")?;
    let rows = st.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?;
    Ok(rows.filter_map(Result::ok).filter_map(|(id, j)| serde_json::from_str(&j).ok().map(|p| (id, p))).collect())
}

const ITEM: &str = "SELECT id, label, created_at, last_used_at, revoked_at FROM passkeys";

fn item_json(r: &rusqlite::Row) -> rusqlite::Result<Value> {
    Ok(json!({"id": r.get::<_, i64>(0)?, "label": r.get::<_, String>(1)?, "created_at": r.get::<_, String>(2)?,
        "last_used_at": r.get::<_, Option<String>>(3)?, "revoked_at": r.get::<_, Option<String>>(4)?}))
}

fn item(db: &Connection, id: i64) -> rusqlite::Result<Option<Value>> {
    db.query_row(&format!("{ITEM} WHERE id=?"), [id], item_json).optional()
}

fn items(db: &Connection) -> rusqlite::Result<Vec<Value>> {
    db.prepare(&format!("{ITEM} WHERE revoked_at IS NULL ORDER BY id"))?.query_map([], item_json)?.collect()
}

fn user_id(db: &Connection) -> rusqlite::Result<Uuid> {
    if let Some(v) = db.query_row("SELECT value FROM meta WHERE key='user_id'", [], |r| r.get::<_, String>(0)).optional()?
        && let Ok(u) = Uuid::parse_str(&v)
    {
        return Ok(u);
    }
    let u = Uuid::new_v4();
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('user_id', ?)", [u.to_string()])?;
    Ok(u)
}

fn store_err(_: rusqlite::Error) -> Out {
    Out::error(500, "server error (OperationalError)")
}

fn as_value<T: serde::Serialize>(v: &T) -> Value {
    serde_json::to_value(v).unwrap_or(Value::Null)
}

fn label_of(body: &Map<String, Value>) -> Result<String, Out> {
    let raw = body.get("label").and_then(Value::as_str).map(str::trim).unwrap_or("");
    if raw.is_empty() {
        return Err(Out::error(400, "label required"));
    }
    Ok(raw.chars().take(LABEL_MAX).collect())
}

fn sub(r: &Req) -> Option<&str> {
    let p = r.path.strip_prefix("/api/passkeys")?;
    (p.is_empty() || p.starts_with('/')).then_some(p)
}

pub fn public(app: &App, r: &Req) -> Option<Out> {
    let p = sub(r)?;
    let _publication = if r.method == axum::http::Method::POST
        && matches!(p, "/login/start" | "/login/finish") {
        match app.sessions.identity.publication_fence() {
            Ok(held) => Some(held),
            Err(_) => return Some(Out::crash("OperationalError")),
        }
    } else { None };
    if app.sessions.identity.connection().and_then(|c| app.sessions.identity.ready(&c)).is_err() { return Some(Out::crash("OperationalError")); }
    Some(match (r.method.as_str(), p) {
        ("GET", "/status") => {
            let registered = app.passkeys.on.as_ref().is_some_and(|on| active(&lock(&on.db)).is_ok_and(|a| !a.is_empty()));
            Out::json(200, &json!({"enabled": app.passkeys.on.is_some(), "registered": registered}))
        }
        ("POST", "/login/start") => sign_in_start(app, r),
        ("POST", "/login/finish") => match parse_body(&r.body) {
            Ok(body) => sign_in_finish(app, r, &body),
            Err(e) => Out::error(400, &format!("bad body: {e}")),
        },
        _ => return None,
    })
}

pub fn signed_in(app: &App, hub: &crate::hub::Hub, r: &Req, body: &Map<String, Value>, access: &crate::permission::Access) -> Option<Out> {
    let p = sub(r)?;
    if app.sessions.identity.connection().and_then(|c| app.sessions.identity.ready(&c)).is_err() { return Some(Out::crash("OperationalError")); }
    Some(match (r.method.as_str(), p) {
        ("GET", "") => secured(hub, access, || list(app, r)),
        ("POST", "/pin") => secured(hub, access, || confirm_pin(app, r, body)),
        ("POST", "/register/start") => secured(hub, access, || register_start(app, r, body)),
        ("POST", "/register/finish") => secured(hub, access, || register_finish(app, r, body)),
        ("POST", p) if p.ends_with("/revoke") => secured(hub, access, || revoke(app, p.trim_start_matches('/').trim_end_matches("/revoke"))),
        _ => Out::error(404, "not found"),
    })
}

fn secured(hub: &crate::hub::Hub, access: &crate::permission::Access, handler: impl FnOnce() -> Out) -> Out {
    if let Err(out) = access.check(hub, Some(crate::permission::Operation::Security)) { return out; }
    handler()
}

fn disabled() -> Out {
    Out::error(404, "passkeys are not set up on this server")
}

/// The browser needs the registered credential ids (allowCredentials) because passkeys here are not
/// required to be discoverable; the ids are opaque and grant nothing without the device.
fn sign_in_start(app: &App, r: &Req) -> Out {
    let Some(on) = &app.passkeys.on else { return disabled() };
    if !app.passkeys.starts.allow(&r.ip) {
        return Out::error(429, "too many attempts; wait a minute").with("retry-after", "60".into());
    }
    let creds: Vec<Passkey> = match active(&lock(&on.db)) {
        Ok(a) => a.into_iter().map(|(_, p)| p).collect(),
        Err(e) => return store_err(e),
    };
    if creds.is_empty() {
        return Out::error(404, "no passkey registered");
    }
    let Ok((rcr, state)) = on.wa.start_passkey_authentication(&creds) else { return Out::error(500, "server error (WebauthnError)") };
    let id = app.passkeys.put(Pending::SignIn { state, at: now_f() });
    Out::json(200, &json!({"id": id, "publicKey": as_value(&rcr.public_key)}))
}

fn sign_in_finish(app: &App, r: &Req, body: &Map<String, Value>) -> Out {
    let Some(on) = &app.passkeys.on else { return disabled() };
    if app.limiter.blocked(&r.ip) {
        return Out::error(429, "too many attempts; wait a minute");
    }
    let refuse = || {
        app.limiter.hit(&r.ip);
        Out::error(401, "passkey not accepted")
    };
    let id = body.get("id").and_then(Value::as_str).unwrap_or("");
    let Some(Pending::SignIn { state, .. }) = app.passkeys.take(&app.passkeys.sign_ins, id) else { return refuse() };
    let Some(cred) = body.get("credential").and_then(|c| PublicKeyCredential::deserialize(c).ok()) else {
        return refuse();
    };
    let Ok(res) = on.wa.finish_passkey_authentication(&cred, &state) else { return refuse() };
    let db = lock(&on.db);
    let Ok(all) = active(&db) else { return refuse() };
    let Some((pid, mut pk)) = all.into_iter().find(|(_, p)| p.cred_id() == res.cred_id()) else { return refuse() };
    pk.update_credential(&res);
    let stored = db.execute(
        "UPDATE passkeys SET passkey=?, sign_count=?, last_used_at=? WHERE id=? AND revoked_at IS NULL",
        params![serde_json::to_string(&pk).unwrap_or_default(), res.counter() as i64, now(), pid],
    );
    if !matches!(stored, Ok(1)) {
        return refuse();
    }
    match app.sessions.issue() {
        Ok(token) => Out::json(200, &json!({"ok": true})).with("set-cookie", r.cookie(&token, false)),
        Err(_) => Out::crash("OperationalError"),
    }
}

fn list(app: &App, r: &Req) -> Out {
    let fresh = r.token().is_some_and(|t| app.passkeys.pin_fresh(&t));
    let Some(on) = &app.passkeys.on else { return Out::json(200, &json!({"enabled": false, "items": [], "pin_fresh": fresh})) };
    match items(&lock(&on.db)) {
        Ok(items) => Out::json(200, &json!({"enabled": true, "items": items, "pin_fresh": fresh})),
        Err(e) => store_err(e),
    }
}

fn confirm_pin(app: &App, r: &Req, body: &Map<String, Value>) -> Out {
    let Some(token) = r.token().filter(|t| app.sessions.valid(Some(t)) && !app.sessions.no_auth) else {
        return Out::error(403, &format!("sign in with your {} first", app.sessions.secret_word()));
    };
    let pin = body.get("pin").and_then(Value::as_str).unwrap_or("");
    match crate::http::password_attempt(app, r, pin) {
        crate::http::Attempt::Right => {}
        crate::http::Attempt::Wrong => return Out::error(403, &format!("wrong {}", app.sessions.secret_word())),
        crate::http::Attempt::Refused(out) => return out,
    }
    let mut fresh = lock(&app.passkeys.pin_at);
    fresh.retain(|_, t| now_f() - *t < PIN_FRESH_S);
    fresh.insert(token, now_f());
    Out::json(200, &json!({"ok": true, "fresh_for_s": PIN_FRESH_S as i64}))
}

fn register_start(app: &App, r: &Req, body: &Map<String, Value>) -> Out {
    let Some(on) = &app.passkeys.on else { return disabled() };
    let Some(session) = r.token().filter(|t| app.passkeys.pin_fresh(t)) else {
        let error = format!("enter your {} again first", app.sessions.secret_word());
        return Out::json(403, &json!({"error": error, "pin_required": true}));
    };
    let label = match label_of(body) {
        Ok(l) => l,
        Err(o) => return o,
    };
    let db = lock(&on.db);
    let (uid, exclude) = match (user_id(&db), active(&db)) {
        (Ok(u), Ok(a)) => (u, a.iter().map(|(_, p)| p.cred_id().clone()).collect::<Vec<_>>()),
        (Err(e), _) | (_, Err(e)) => return store_err(e),
    };
    drop(db);
    let Ok((ccr, state)) = on.wa.start_passkey_registration(uid, "user", "Plainbook", Some(exclude)) else {
        return Out::error(500, "server error (WebauthnError)");
    };
    let mut opts = as_value(&ccr.public_key);
    opts["authenticatorSelection"] =
        json!({"authenticatorAttachment": "platform", "residentKey": "preferred", "requireResidentKey": false, "userVerification": "required"});
    let id = app.passkeys.put(Pending::Register { state, label, session, at: now_f() });
    Out::json(200, &json!({"id": id, "publicKey": opts}))
}

fn register_finish(app: &App, r: &Req, body: &Map<String, Value>) -> Out {
    let Some(on) = &app.passkeys.on else { return disabled() };
    let id = body.get("id").and_then(Value::as_str).unwrap_or("");
    let Some(Pending::Register { state, label, session, .. }) = app.passkeys.take(&app.passkeys.registrations, id) else {
        return Out::error(400, "this passkey request expired; start again");
    };
    if r.token().as_deref() != Some(session.as_str()) {
        return Out::error(403, "start again from this session");
    }
    let Some(cred) = body.get("credential").and_then(|c| RegisterPublicKeyCredential::deserialize(c).ok()) else {
        return Out::error(400, "bad credential");
    };
    let Ok(pk) = on.wa.finish_passkey_registration(&cred, &state) else { return Out::error(400, "the passkey was not accepted") };
    let db = lock(&on.db);
    let cid = b64url(pk.cred_id().as_ref());
    let stamp = now();
    let ins = db.execute(
        "INSERT INTO passkeys(credential_id, public_key, sign_count, passkey, label, created_at) VALUES(?,?,?,?,?,?)",
        params![cid, as_value(pk.get_public_key()).to_string(), 0, serde_json::to_string(&pk).unwrap_or_default(), label, stamp],
    );
    match ins {
        Ok(_) => match item(&db, db.last_insert_rowid()) {
            Ok(Some(v)) => Out::json(201, &v),
            Ok(None) => Out::error(500, "server error (OperationalError)"),
            Err(e) => store_err(e),
        },
        Err(rusqlite::Error::SqliteFailure(e, _)) if e.code == rusqlite::ErrorCode::ConstraintViolation => {
            Out::error(409, "this passkey is already registered")
        }
        Err(e) => store_err(e),
    }
}

fn revoke(app: &App, id: &str) -> Out {
    let Some(on) = &app.passkeys.on else { return disabled() };
    let Some(id) = id.parse::<i64>().ok().filter(|_| !id.is_empty() && id.bytes().all(|b| b.is_ascii_digit())) else {
        return Out::error(404, "no such passkey");
    };
    let db = lock(&on.db);
    if let Err(e) = db.execute("UPDATE passkeys SET revoked_at=coalesce(revoked_at, ?) WHERE id=?", params![now(), id]) {
        return store_err(e);
    }
    match item(&db, id) {
        Ok(Some(v)) => Out::json(200, &v),
        Ok(None) => Out::error(404, "no such passkey"),
        Err(e) => store_err(e),
    }
}
