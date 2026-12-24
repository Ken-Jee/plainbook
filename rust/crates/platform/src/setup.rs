//! The sealed setup channel. The sync helper keeps a P-256 keypair (stored encrypted with the bank
//! key) and publishes its public half and a short-lived nonce in `helper.json`, in a folder only it
//! writes (`views::status::helper_dir`). The browser seals bank settings and the nonce to it (ECDH,
//! HKDF-SHA256, AES-256-GCM: what WebCrypto offers), the web server only relays the sealed blob as
//! `link/setup-<id>.json`, and the helper opens, checks and stores it encrypted in `bank.sqlite`
//! (`source_settings`), then answers in `link/setup-<id>.result.json`. Which sources were set up, and
//! the proof needed to replace them, live in the helper's own folder (`bank_key::state_dir`), so a
//! process that can write the bank data can't reset them.
use crate::{
    Result,
    bank::Store,
    bank_key,
    credentials::{TokenCipher, mac, same},
    key_copy,
    link_job::{read_json, write_json},
    pairing,
    net, simplefin_source,
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B64};
use hub_store::{config::Config, heavylock, hubdb};
use openssl::{
    bn::BigNumContext,
    derive::Deriver,
    ec::{EcGroup, EcKey, EcPoint, PointConversionForm},
    nid::Nid,
    pkey::{HasPublic, PKey, Private, Public},
    symm::{Cipher, decrypt_aead, encrypt_aead},
};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};
use views::py::Get;

/// Sources whose keys the app can hand the helper.
pub const KINDS: &[&str] = &["simplefin", "plaid"];
/// Requests about the bank key itself, beside bank settings: lock a copy of it, or bring one back.
pub const KEY_REQUESTS: &[&str] = &["key-copy", "key-restore"];
/// Failed bank key requests allowed per `RESTORE_WINDOW` before the helper waits.
pub const RESTORE_TRIES: usize = 5;
const RESTORE_WINDOW: Duration = Duration::from_secs(900);
const MISSING: &str = "the bank key is missing: bring back your saved copy first";
const WRONG_SECRET: &str = "That code didn't open your bank key. Check it and try again.";
const NOT_CURRENT: &str = "That isn't your current recovery code.";
/// The largest sealed plaintext accepted, in bytes.
pub const MAX_PLAIN: usize = 4096;
const INFO: &[u8] = b"plainbook setup v1";
const BEAT: Duration = Duration::from_secs(30);
const BAD: &str = "the sealed keys are malformed";
const DAMAGED: &str = "saved bank settings are damaged";
/// Setup requests answered per tick; the rest wait for the next one.
const MAX_PER_TICK: usize = 4;
/// Setup requests the web server lets wait at once.
pub const MAX_PENDING: usize = 8;
const NONCE_TTL: Duration = Duration::from_secs(600);
const RESULT_TTL: Duration = Duration::from_secs(600);
const TAMPERED: &str = "the sync helper's published key was changed by something else, so nothing was saved; try again, and \
    if this keeps happening, check what else can write the helper's folder";
const STALE: &str = "these keys were locked for an earlier session of the sync helper; reload the page and try again";

fn ossl(e: openssl::error::ErrorStack) -> String {
    e.to_string()
}

fn group() -> Result<EcGroup> {
    EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).map_err(ossl)
}

fn raw<T: HasPublic>(key: &EcKey<T>) -> Result<Vec<u8>> {
    let mut ctx = BigNumContext::new().map_err(ossl)?;
    let group = group()?;
    key.public_key().to_bytes(&group, PointConversionForm::UNCOMPRESSED, &mut ctx).map_err(ossl)
}

fn point(raw: &[u8]) -> Result<PKey<Public>> {
    let group = group()?;
    let mut ctx = BigNumContext::new().map_err(ossl)?;
    let point = EcPoint::from_bytes(&group, raw, &mut ctx).map_err(|_| BAD)?;
    let key = EcKey::from_public_key(&group, &point).map_err(|_| BAD)?;
    key.check_key().map_err(|_| BAD)?;
    PKey::from_ec_key(key).map_err(ossl)
}

/// The key both sides derive: HKDF-SHA256 over the ECDH secret, salted with both public keys.
fn derive(mine: &PKey<Private>, peer: &PKey<Public>, salt: &[u8]) -> Result<Vec<u8>> {
    let mut deriver = Deriver::new(mine).map_err(ossl)?;
    deriver.set_peer(peer).map_err(ossl)?;
    let prk = mac(salt, &deriver.derive_to_vec().map_err(ossl)?)?;
    Ok(mac(&prk, &[INFO, &[1]].concat())?[..32].to_vec())
}

fn fresh_key() -> Result<PKey<Private>> {
    let group = group()?;
    PKey::from_ec_key(EcKey::generate(&group).map_err(ossl)?).map_err(ossl)
}

/// The helper's public key as WebCrypto imports it: the uncompressed point, base64url.
pub fn public_key(key: &PKey<Private>) -> Result<String> {
    Ok(B64.encode(raw(&key.ec_key().map_err(ossl)?)?))
}

/// Seals `plain` to the helper's public key, as the browser does.
pub fn seal(public: &str, plain: &str) -> Result<Value> {
    let them = B64.decode(public).map_err(|_| "the sync helper's key is malformed")?;
    let eph = fresh_key()?;
    let epk = raw(&eph.ec_key().map_err(ossl)?)?;
    let key = derive(&eph, &point(&them)?, &[&epk[..], &them].concat())?;
    let mut iv = [0u8; 12];
    getrandom::fill(&mut iv).map_err(|_| "random source unavailable")?;
    let mut tag = [0u8; 16];
    let mut ct = encrypt_aead(Cipher::aes_256_gcm(), &key, Some(&iv), &[], plain.as_bytes(), &mut tag).map_err(ossl)?;
    ct.extend_from_slice(&tag);
    Ok(json!({"v": 1, "epk": B64.encode(epk), "iv": B64.encode(iv), "ct": B64.encode(ct)}))
}

/// Checks a sealed blob's shape without opening it: what the web server can see. Errors carry an HTTP status.
pub fn check(sealed: &Value) -> std::result::Result<(), (u16, &'static str)> {
    let fields = sealed.as_object().filter(|o| o.len() == 4 && sealed.at("v") == &json!(1)).ok_or((400, BAD))?;
    let get = |name: &str| fields.get(name).and_then(Value::as_str).ok_or((400, BAD));
    if get("ct")?.len() > (MAX_PLAIN + 16) * 4 / 3 + 4 {
        return Err((413, "the sealed keys are too large"));
    }
    let bytes = |name: &str| B64.decode(get(name)?).map_err(|_| (400, BAD));
    let (epk, iv, ct) = (bytes("epk")?, bytes("iv")?, bytes("ct")?);
    if epk.len() != 65 || epk[0] != 4 || iv.len() != 12 || ct.len() < 17 {
        return Err((400, BAD));
    }
    Ok(())
}

/// Opens a sealed blob with the helper's private key; the plaintext must be a JSON object.
pub fn open(key: &PKey<Private>, sealed: &Value) -> Result<Value> {
    check(sealed).map_err(|e| e.1.to_string())?;
    let bytes = |name: &str| B64.decode(sealed.s(name)).unwrap_or_default();
    let (epk, iv, ct) = (bytes("epk"), bytes("iv"), bytes("ct"));
    let mine = raw(&key.ec_key().map_err(ossl)?)?;
    let aes = derive(key, &point(&epk)?, &[&epk[..], &mine].concat())?;
    let (body, tag) = ct.split_at(ct.len() - 16);
    let plain = decrypt_aead(Cipher::aes_256_gcm(), &aes, Some(&iv), &[], body, tag)
        .map_err(|_| "the sealed keys could not be opened; reload the page and try again")?;
    serde_json::from_slice::<Value>(&plain).ok().filter(Value::is_object).ok_or_else(|| BAD.to_string())
}

/// Settings saved in the app, decrypted with the bank key.
pub fn load(store: &Store, cipher: &TokenCipher, id: &str) -> Result<Option<Value>> {
    let Ok(blob) = store.db.query_row("SELECT secret FROM source_settings WHERE id=?", [id], |r| r.get::<_, String>(0)) else {
        return Ok(None);
    };
    let value: Value = serde_json::from_str(&cipher.decrypt(&blob)?).map_err(|_| DAMAGED)?;
    // Each row names itself inside the encryption, so a row copied over another one is refused.
    if value.at("row").as_str() != Some(id) {
        return Err(DAMAGED.into());
    }
    Ok(Some(value))
}

pub fn save(store: &Store, cipher: &TokenCipher, id: &str, kind: &str, value: &Value) -> Result<()> {
    let mut value = value.clone();
    value["row"] = json!(id);
    store
        .db
        .execute(
            "INSERT INTO source_settings(id,kind,secret,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,secret=excluded.secret,updated_at=excluded.updated_at",
            rusqlite::params![id, kind, cipher.encrypt(&value.to_string())?, crate::now()],
        )
        .map_err(|e| e.to_string())?;
    Ok(())
}

fn marks_file() -> PathBuf {
    bank_key::state_dir().join("sources.json")
}

/// The sources set up in the app, as the helper's own folder records them, with the proof needed to
/// replace each. The bank data can't vouch for this: the web process can write that file.
pub fn marks() -> serde_json::Map<String, Value> {
    read_json(&marks_file()).and_then(|v| v.as_object().cloned()).unwrap_or_default()
}

/// Removes saved settings and their mark (`moneyhub bank-settings --forget`); true when there were some.
pub fn forget(path: &Path, kind: &str) -> Result<bool> {
    let mut marks = marks();
    let marked = marks.remove(kind).is_some();
    if marked {
        write_json(&marks_file(), &Value::Object(marks))?;
    }
    let store = Store::open(path)?;
    Ok(store.db.execute("DELETE FROM source_settings WHERE id=?", [kind]).map_err(|e| e.to_string())? > 0 || marked)
}

/// The sources with settings saved in the app, without opening them.
pub fn stored_kinds(path: &Path) -> Vec<String> {
    hub_store::source::mend(path);
    let Ok(db) = rusqlite::Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return vec![];
    };
    let Ok(mut st) = db.prepare("SELECT kind FROM source_settings WHERE kind!='helper' ORDER BY kind") else {
        return vec![];
    };
    st.query_map([], |r| r.get::<_, String>(0)).map(|rows| rows.flatten().collect()).unwrap_or_default()
}

fn set(name: &str) -> bool {
    [name.to_string(), format!("{name}_FILE")].iter().any(|n| std::env::var_os(n).is_some_and(|v| !v.is_empty()))
}

/// Whether the sync process's own settings name this source. Those win over the app's.
pub fn env_kind(kind: &str) -> bool {
    std::env::var("MONEYHUB_BANK_SOURCE").is_ok_and(|v| v == kind)
        || match kind {
            "plaid" => set("PLAID_CLIENT_ID") || set("PLAID_SECRET"),
            "simplefin" => set("MONEYHUB_SIMPLEFIN_ACCESS_URL") || set("MONEYHUB_SIMPLEFIN_SETUP_TOKEN"),
            _ => false,
        }
}

fn helper_key(store: &Store, cipher: &TokenCipher) -> Result<PKey<Private>> {
    if let Ok(Some(saved)) = load(store, cipher, "helper")
        && let Ok(key) = PKey::private_key_from_pem(saved.s("pem").as_bytes())
    {
        return Ok(key);
    }
    let key = fresh_key()?;
    let pem = String::from_utf8(key.private_key_to_pem_pkcs8().map_err(ossl)?).map_err(|e| e.to_string())?;
    save(store, cipher, "helper", "helper", &json!({"pem": pem}))?;
    Ok(key)
}

fn text<'a>(plain: &'a Value, name: &str, max: usize) -> Result<&'a str> {
    plain
        .at(name)
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty() && s.len() <= max && !s.chars().any(char::is_whitespace))
        .ok_or_else(|| format!("{name} is missing or malformed"))
}

/// The field holding the secret the owner must give again to replace saved settings.
fn secret_field(kind: &str) -> &'static str {
    if kind == "simplefin" { "setup_token" } else { "secret" }
}

/// Checks what the browser sealed and turns it into what is stored.
fn settings(kind: &str, plain: &Value) -> Result<Value> {
    match kind {
        "simplefin" => {
            let token = text(plain, "setup_token", 4096)?;
            let claim = simplefin_source::decode_token(token)?;
            let access = net::simplefin_claim(&claim).map_err(|_| {
                "SimpleFIN did not accept that setup token. A setup token works once: make a new one and try again."
            })?;
            Ok(json!({"access_url": access}))
        }
        "plaid" => {
            let client = text(plain, "client_id", 24)?;
            let secret = text(plain, "secret", 200)?;
            let env = plain.s("env");
            let redirect = plain.at("redirect_uri").as_str().unwrap_or("");
            if !regex::Regex::new(r"\A[0-9a-f]{24}\z").unwrap().is_match(client) {
                return Err("the Plaid client ID is the 24-character ID on your Plaid dashboard".into());
            }
            if !["sandbox", "production"].contains(&env) {
                return Err("choose sandbox or production".into());
            }
            if !redirect.is_empty()
                && !regex::Regex::new(r"\Ahttps://[a-z0-9.-]+(:[0-9]{2,5})?/[A-Za-z0-9/_.-]*\z").unwrap().is_match(redirect)
            {
                return Err("Plaid needs an https address for the redirect".into());
            }
            Ok(json!({"client_id": client, "secret": secret, "env": env, "redirect_uri": redirect}))
        }
        _ => Err("unknown source".into()),
    }
}

fn setup_id(name: &str) -> Option<&str> {
    name.strip_prefix("setup-")?
        .strip_suffix(".json")
        .filter(|id| id.len() == 32 && id.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// Refuses to start when the helper can't write its own folder: a setup must not spend a SimpleFIN
/// token it then can't record.
fn probe(folder: &Path) -> Result<()> {
    let file = folder.join(format!(".probe-{}", crate::random_token("")?));
    write_json(&file, &json!({}))
        .and_then(|()| std::fs::remove_file(&file).map_err(|e| e.to_string()))
        .map_err(|e| format!("the sync helper can't write its own folder {} ({e}); it records there which sources were set up", folder.display()))
}

pub struct Helper {
    key: PKey<Private>,
    public_key: String,
    /// The bank key, its cipher, proof key and fingerprint; none while it is missing (`restoring`).
    raw: Option<String>,
    cipher: Option<TokenCipher>,
    proof_key: Vec<u8>,
    fingerprint: Option<String>,
    pub restoring: bool,
    tries: Vec<Instant>,
    cfg: Config,
    dir: PathBuf,
    public: PathBuf,
    nonces: Vec<(String, Instant)>,
    beat: Option<Instant>,
}

impl Helper {
    /// Makes the bank key and keypair on first start, clears leftover requests and writes the heartbeat.
    pub fn start(cfg: &Config) -> Result<Self> {
        let public = views::status::helper_dir();
        bank_key::refuse_inside(&public, &cfg.data_dir, "MONEYHUB_HELPER_DIR")?;
        bank_key::refuse_inside(&bank_key::state_dir(), &cfg.data_dir, "MONEYHUB_SYNC_STATE_DIR")?;
        probe(&bank_key::state_dir())?;
        let dir = cfg.data_dir.join("link");
        for folder in [&dir, &public] {
            hubdb::private_dir(folder).map_err(|e| e.to_string())?;
        }
        for entry in std::fs::read_dir(&dir).map_err(|e| e.to_string())?.flatten() {
            if entry.file_name().to_str().is_some_and(|n| n.starts_with("setup-") || n.starts_with(".claimed-")) {
                let _ = std::fs::remove_file(entry.path());
            }
        }
        let mut helper = Self {
            public_key: String::new(),
            key: fresh_key()?,
            raw: None,
            cipher: None,
            proof_key: vec![],
            fingerprint: None,
            restoring: false,
            tries: vec![],
            cfg: cfg.clone(),
            dir,
            public,
            nonces: vec![],
            beat: None,
        };
        helper.open_key()?;
        if helper.recorded_code().is_none() {
            println!("{}", pairing::banner(&pairing::make_code()?));
        }
        helper.heartbeat()?;
        Ok(helper)
    }

    /// Opens the bank key, or, when it is missing but the bank data needs it, waits for a saved copy: the keypair
    /// is then made for this session only, since there is no bank key to keep it under.
    fn open_key(&mut self) -> Result<()> {
        self.restoring = bank_key::missing(&self.cfg.money_db);
        if self.restoring {
            (self.raw, self.cipher, self.proof_key, self.fingerprint) = (None, None, vec![], None);
            self.key = fresh_key()?;
            println!("setup: {}", bank_key::stop_missing(&bank_key::key_file()));
        } else {
            bank_key::ensure(&self.cfg.money_db)?;
            let raw = bank_key::load()?.ok_or("no bank key")?.trim().to_string();
            let cipher = TokenCipher::new(&raw)?;
            self.key = {
                let store = Store::open(&self.cfg.money_db)?;
                let _held = heavylock::hold(&self.cfg.data_dir, true).map_err(|e| e.to_string())?;
                key_copy::drop_others(&store.db)?;
                helper_key(&store, &cipher)?
            };
            self.proof_key = raw.as_bytes().to_vec();
            self.fingerprint = Some(bank_key::fingerprint(&raw));
            (self.raw, self.cipher) = (Some(raw), Some(cipher));
        }
        self.public_key = public_key(&self.key)?;
        Ok(())
    }

    /// The hash of the recovery code copy this helper made, from its own record: proven under the bank key, or
    /// (restoring, with no key to prove it) as found.
    fn recorded_code(&self) -> Option<String> {
        pairing::load(Some(self.proof_key.as_slice())).filter(|r| r.trusted || self.restoring).and_then(|r| r.code)
    }

    /// When the recovery code copy was saved, if there is one the helper made (a copy planted in the bank data is
    /// neither listed nor counted as saved). While the key is missing, any copy is listed: a restore checks it.
    fn code_at(&self) -> Option<String> {
        hub_store::source::mend(&self.cfg.money_db);
        let db = rusqlite::Connection::open_with_flags(&self.cfg.money_db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
        let found = key_copy::row(&db)?;
        let made = self.restoring
            || (self.recorded_code().as_deref() == Some(found.hash.as_str()) && self.fingerprint.as_deref() == Some(found.fingerprint.as_str()));
        made.then_some(found.at)
    }

    /// Publishes the public key, a fresh nonce and which sources are set up. Nonces stay usable for
    /// `NONCE_TTL`, once each.
    pub fn heartbeat(&mut self) -> Result<()> {
        let marks = marks();
        let sources: serde_json::Map<String, Value> = KINDS
            .iter()
            .map(|k| {
                let how = if env_kind(k) { json!("env") } else if marks.contains_key(*k) { json!("app") } else { Value::Null };
                (k.to_string(), how)
            })
            .collect();
        self.nonces.retain(|(_, at)| at.elapsed() < NONCE_TTL);
        let nonce = crate::random_token("")?;
        self.nonces.push((nonce.clone(), Instant::now()));
        let mut bank_key = if self.restoring { json!({"missing": true}) } else { json!({"fingerprint": self.fingerprint}) };
        bank_key["docker"] = json!(Path::new("/.dockerenv").exists());
        bank_key["code_at"] = json!(self.code_at());
        write_json(
            &self.public.join("helper.json"),
            &json!({"version": 1, "heartbeat_at": crate::now(), "public_key": self.public_key, "nonce": nonce, "sources": sources,
                "bank_key": bank_key}),
        )?;
        self.beat = Some(Instant::now());
        Ok(())
    }

    fn take_nonce(&mut self, nonce: &str) -> bool {
        self.nonces.retain(|(_, at)| at.elapsed() < NONCE_TTL);
        let found = self.nonces.iter().position(|(n, _)| !nonce.is_empty() && same(n.as_bytes(), nonce.as_bytes()));
        found.map(|i| self.nonces.remove(i)).is_some()
    }

    fn proof(&self, kind: &str, secret: &str) -> Result<String> {
        Ok(mac(&self.proof_key, format!("{kind}:{secret}").as_bytes())?.iter().map(|b| format!("{b:02x}")).collect())
    }

    /// Answers up to `MAX_PER_TICK` waiting setup requests, drops old results and keeps the heartbeat
    /// fresh. Refuses every request while the published file doesn't carry this helper's key. Returns
    /// the sources just set up.
    pub fn tick(&mut self) -> Result<Vec<String>> {
        let published = read_json(&self.public.join("helper.json"));
        let tampered = published.is_none_or(|f| f.s("public_key") != self.public_key);
        if tampered {
            eprintln!("setup: {} no longer carries this helper's key; refusing setup requests and publishing it again",
                self.public.join("helper.json").display());
        }
        let mut names = vec![];
        for entry in std::fs::read_dir(&self.dir).map_err(|e| e.to_string())?.flatten() {
            let Some(name) = entry.file_name().to_str().map(str::to_string) else { continue };
            if setup_id(&name).is_some() {
                names.push(name);
            } else if name.starts_with("setup-")
                && name.ends_with(".result.json")
                && entry.metadata().and_then(|m| m.modified()).is_ok_and(|t| t.elapsed().is_ok_and(|age| age > RESULT_TTL))
            {
                let _ = std::fs::remove_file(entry.path());
            }
        }
        names.sort();
        let (mut done, mut taken) = (vec![], 0);
        for name in names {
            if taken == MAX_PER_TICK {
                break;
            }
            let id = setup_id(&name).unwrap_or_default().to_string();
            let claimed = self.dir.join(format!(".claimed-{id}"));
            // Gone, or something in the way: skip it and answer the rest.
            if std::fs::rename(self.dir.join(&name), &claimed).is_err() {
                continue;
            }
            taken += 1;
            let request = read_json(&claimed);
            let source = request.as_ref().map(|r| r.s("source").to_string()).unwrap_or_default();
            let outcome = match request {
                _ if tampered => Err(TAMPERED.to_string()),
                Some(r) => self.apply(&r),
                None => Err(BAD.to_string()),
            };
            let result = match &outcome {
                Ok(()) => json!({"id": id, "source": source, "state": "done", "error": null}),
                Err(e) => json!({"id": id, "source": source, "state": "failed", "error": e.chars().take(200).collect::<String>()}),
            };
            if let Err(e) = write_json(&self.dir.join(format!("setup-{id}.result.json")), &result) {
                eprintln!("setup: no answer written for {id} ({e})");
            }
            let _ = std::fs::remove_file(&claimed);
            if outcome.is_ok() && KINDS.contains(&source.as_str()) {
                done.push(source);
            }
            self.beat = None;
        }
        if tampered || self.beat.is_none_or(|at| at.elapsed() >= BEAT) {
            self.heartbeat()?;
        }
        Ok(done)
    }

    fn apply(&mut self, request: &Value) -> Result<()> {
        let kind = request.s("source");
        if !KINDS.contains(&kind) && !KEY_REQUESTS.contains(&kind) {
            return Err("unknown source".into());
        }
        if KEY_REQUESTS.contains(&kind) {
            self.tries.retain(|at| at.elapsed() < RESTORE_WINDOW);
            if self.tries.len() >= RESTORE_TRIES {
                return Err("Too many tries. Wait 15 minutes, then try again.".into());
            }
        }
        let opened = open(&self.key, request.at("sealed")).and_then(|plain| {
            if plain.s("source") != kind {
                return Err("the sealed keys are for another source".to_string());
            }
            if !self.take_nonce(plain.s("nonce")) {
                return Err(STALE.into());
            }
            Ok(plain)
        });
        if KEY_REQUESTS.contains(&kind) {
            let done = opened.and_then(|plain| match kind {
                "key-restore" => self.restore(&plain),
                _ if self.restoring => Err(MISSING.into()),
                _ => self.copy(&plain),
            });
            // Every failed bank key request counts as a try, as in Python.
            if done.is_err() {
                self.tries.push(Instant::now());
            }
            return done;
        }
        let plain = opened?;
        if self.restoring {
            return Err(MISSING.into());
        }
        let cipher = self.cipher.as_ref().ok_or(MISSING)?;
        if env_kind(kind) {
            return Err("set by server settings".into());
        }
        let mut marks = marks();
        let old = marks.get(kind).cloned();
        if let Some(mark) = &old {
            let given = plain.at("current").as_str().map(str::trim).unwrap_or("");
            let mine = self.proof(kind, given)?;
            let known = [mark.s("proof"), mark.s("pending")].into_iter().filter(|p| !p.is_empty()).any(|p| same(mine.as_bytes(), p.as_bytes()));
            if given.is_empty() || !known {
                return Err("to replace saved keys, enter the current ones too".into());
            }
        }
        let proof = self.proof(kind, text(&plain, secret_field(kind), 4096)?)?;
        // The new proof is recorded as pending before anything is claimed or saved: if the record can't
        // be written, nothing is spent; if a later write fails, the record still accepts the keys saved.
        let mut pending = old.clone().filter(Value::is_object).unwrap_or_else(|| json!({}));
        pending["pending"] = json!(proof);
        marks.insert(kind.into(), pending);
        write_json(&marks_file(), &Value::Object(marks))?;
        let saved = settings(kind, &plain).and_then(|value| {
            let store = Store::open(&self.cfg.money_db)?;
            let _held = heavylock::hold(&self.cfg.data_dir, true).map_err(|e| e.to_string())?;
            save(&store, cipher, kind, kind, &value)
        });
        let mut marks = self::marks();
        match saved {
            Ok(()) => {
                marks.insert(kind.into(), json!({"proof": proof, "at": crate::now()}));
                if let Err(e) = write_json(&marks_file(), &Value::Object(marks)) {
                    eprintln!("setup: {kind} saved; its record still lists the new keys as pending ({e})");
                }
                Ok(())
            }
            Err(e) => {
                match old {
                    Some(mark) => marks.insert(kind.into(), mark),
                    None => marks.remove(kind),
                };
                let _ = write_json(&marks_file(), &Value::Object(marks));
                Err(e)
            }
        }
    }

    /// Locks a copy of the bank key under a new recovery code. The owner shows it is them first: with the current
    /// code when the helper's record says there is one, or else with the pairing code from the helper's log.
    fn copy(&self, plain: &Value) -> Result<()> {
        let owner = key_copy::secret(plain.at("secret"))?;
        let (raw, fingerprint) = (self.raw.as_deref().ok_or(MISSING)?, self.fingerprint.as_deref().ok_or(MISSING)?);
        let recorded = self.recorded_code();
        let store = Store::open(&self.cfg.money_db)?;
        let _held = heavylock::hold(&self.cfg.data_dir, true).map_err(|e| e.to_string())?;
        let used_code = match recorded {
            Some(hash) if !plain.s("current").is_empty() => {
                let again = key_copy::row(&store.db)
                    .filter(|old| old.hash == hash)
                    .and_then(|old| key_copy::secret(plain.at("current")).ok().and_then(|o| key_copy::unwrap(&old.blob, &o, fingerprint)));
                if again.as_deref() != Some(raw) {
                    return Err(NOT_CURRENT.into());
                }
                false
            }
            _ => {
                pairing::take_code(plain.s("pairing"))?;
                true
            }
        };
        let blob = key_copy::wrap(raw, &owner, fingerprint)?;
        pairing::store(&self.proof_key, &pairing::blob_hash(&blob))?;
        key_copy::save(&store.db, fingerprint, &blob, &crate::now())?;
        if used_code {
            pairing::clear_code();
        }
        Ok(())
    }

    /// Brings the bank key back from the recovery code copy. With the helper's record still in its folder, the code
    /// alone does it, and only for the key the record was written under, so a key planted in the bank data is never
    /// adopted. With no record (its own folder was lost too), the pairing code from its log is needed as well. The
    /// key must also open the copy and then the bank data.
    fn restore(&mut self, plain: &Value) -> Result<()> {
        if !self.restoring {
            return Err("the bank key is here already; nothing to bring back".into());
        }
        let found = Store::open(&self.cfg.money_db).ok().and_then(|store| key_copy::row(&store.db)).ok_or("no saved copy")?;
        let recorded = pairing::load(None).is_some_and(|r| r.code.is_some());
        if !recorded {
            pairing::take_code(plain.s("pairing"))?;
        }
        let owner = key_copy::secret(plain.at("secret"))?;
        let fingerprint = &found.fingerprint;
        let key = key_copy::unwrap(&found.blob, &owner, fingerprint)
            .filter(|key| bank_key::fingerprint(key) == *fingerprint && self.opens(key))
            .ok_or(WRONG_SECRET)?;
        if recorded && !pairing::load(Some(key.as_bytes())).is_some_and(|r| r.trusted) {
            return Err("That copy isn't of the bank key this sync helper had. Nothing was changed.".into());
        }
        // The record goes first: if the key file then can't be written, a retry with the code alone still works.
        pairing::store(key.as_bytes(), &found.hash)?;
        let opened = bank_key::write_restored(&self.cfg.data_dir, &key).and_then(|_| {
            if !recorded {
                pairing::clear_code();
            }
            println!("setup: the bank key was brought back from a saved copy (fingerprint {fingerprint}); check it matches the fingerprint you saved");
            self.tries.clear();
            self.nonces.clear();
            self.open_key()
        });
        if let Err(e) = opened {
            // The key file may be written: start again clean rather than run half-open (and don't count a failed try).
            println!("setup: STOP: the bank key was brought back but couldn't be opened ({e}); restarting");
            std::process::exit(3);
        }
        Ok(())
    }

    /// Whether this key opens the bank data's locked rows (a copy from another installation doesn't).
    fn opens(&self, key: &str) -> bool {
        let Ok(cipher) = TokenCipher::new(key) else { return false };
        hub_store::source::mend(&self.cfg.money_db);
        let Ok(db) = rusqlite::Connection::open_with_flags(&self.cfg.money_db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY) else {
            return false;
        };
        let blobs: Vec<String> = db
            .prepare("SELECT secret FROM source_settings UNION ALL SELECT token_item FROM items WHERE token_item LIKE 'fernet:%' LIMIT 4")
            .and_then(|mut st| st.query_map([], |r| r.get::<_, String>(0)).map(|rows| rows.flatten().collect()))
            .unwrap_or_default();
        blobs.is_empty() || blobs.iter().any(|b| cipher.decrypt(b).is_ok())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sealed_blobs_open_only_with_the_helper_key() {
        let key = fresh_key().unwrap();
        let blob = seal(&public_key(&key).unwrap(), r#"{"source":"plaid","secret":"s"}"#).unwrap();
        assert!(check(&blob).is_ok());
        assert_eq!(open(&key, &blob).unwrap().s("secret"), "s");
        assert!(open(&fresh_key().unwrap(), &blob).unwrap_err().contains("could not be opened"));
        let mut bent = blob.clone();
        bent["ct"] = json!(B64.encode([0u8; 40]));
        assert!(open(&key, &bent).is_err());
        for bad in [json!({}), json!({"v": 2, "epk": "", "iv": "", "ct": ""}), json!("x")] {
            assert_eq!(check(&bad), Err((400, BAD)));
        }
        let mut big = blob.clone();
        big["ct"] = json!("A".repeat(8000));
        assert_eq!(check(&big).unwrap_err().0, 413);
    }

    #[test]
    fn blobs_sealed_by_the_browser_and_python_open_here() {
        let vectors: Value = serde_json::from_str(include_str!("../../../../tests/data/sealed-vectors.json")).unwrap();
        let key = PKey::private_key_from_pem(vectors.s("private_pem").as_bytes()).unwrap();
        assert_eq!(public_key(&key).unwrap(), vectors.s("public_key"));
        for case in vectors.at("cases").as_array().unwrap() {
            assert_eq!(open(&key, case.at("sealed")).unwrap(), case["plain"], "{}", case.s("by"));
        }
    }

    #[test]
    fn a_saved_row_opens_only_under_its_own_id() {
        let dir = std::env::temp_dir().join(format!("setup-rows-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let store = Store::open(&dir.join("bank.sqlite")).unwrap();
        let cipher = TokenCipher::new(&format!("{}=", "A".repeat(43))).unwrap();
        save(&store, &cipher, "plaid", "plaid", &json!({"secret": "s"})).unwrap();
        assert_eq!(load(&store, &cipher, "plaid").unwrap().unwrap().s("secret"), "s");
        store.db.execute("INSERT INTO source_settings(id,kind,secret,updated_at) SELECT 'simplefin','simplefin',secret,updated_at FROM source_settings WHERE id='plaid'", []).unwrap();
        assert_eq!(load(&store, &cipher, "simplefin").unwrap_err(), DAMAGED);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn plaid_settings_are_checked_before_they_are_kept() {
        let ok = json!({"client_id": "0123456789abcdef01234567", "secret": "sandbox-secret", "env": "sandbox", "redirect_uri": "https://hub.example/connect"});
        assert_eq!(settings("plaid", &ok).unwrap(), json!({"client_id": "0123456789abcdef01234567", "secret": "sandbox-secret",
            "env": "sandbox", "redirect_uri": "https://hub.example/connect"}));
        for (field, value) in [("client_id", "short"), ("env", "development"), ("redirect_uri", "http://hub.example/connect"), ("secret", "has space")] {
            let mut bad = ok.clone();
            bad[field] = json!(value);
            assert!(settings("plaid", &bad).is_err(), "{field}");
        }
    }
}
