use crate::auth::{now_f, random_hex};
use hub_store::{config::Config, hubdb};
use rusqlite::{Connection, OpenFlags, OptionalExtension, params};
use std::path::PathBuf;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AccessContext {
    pub instance_id: String,
    pub household_id: String,
    pub actor_id: String,
    pub membership_id: String,
    pub auth_version: i64,
    pub membership_version: i64,
}

#[derive(Clone)]
pub struct Identity {
    hub: PathBuf,
    passkeys: PathBuf,
    pub owner: AccessContext,
}

fn owner(c: &Connection) -> rusqlite::Result<AccessContext> {
    c.query_row("SELECT i.instance_id,i.household_id,i.actor_id,i.membership_id,a.auth_version,m.version
        FROM access_installation i JOIN access_actors a ON a.id=i.actor_id
        JOIN access_memberships m ON m.id=i.membership_id AND m.actor_id=a.id AND m.household_id=i.household_id
        WHERE i.singleton=1 AND a.disabled_at IS NULL AND m.revoked_at IS NULL AND m.role='owner'
        AND (SELECT count(*) FROM access_actors)=1 AND (SELECT count(*) FROM access_memberships)=1", [], |r| {
        Ok(AccessContext { instance_id:r.get(0)?,household_id:r.get(1)?,actor_id:r.get(2)?,membership_id:r.get(3)?,auth_version:r.get(4)?,membership_version:r.get(5)? })
    })
}

pub fn passkey_db(path: &std::path::Path) -> rusqlite::Result<Connection> {
    hubdb::private_file(path).map_err(|e| rusqlite::Error::ToSqlConversionFailure(Box::new(e)))?;
    let c = Connection::open(path)?;
    c.busy_timeout(std::time::Duration::from_secs(5))?;
    c.pragma_update(None, "foreign_keys", true)?;
    c.execute_batch("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS passkeys(
        id INTEGER PRIMARY KEY,credential_id TEXT NOT NULL UNIQUE,public_key TEXT NOT NULL,sign_count INTEGER NOT NULL DEFAULT 0,
        passkey TEXT NOT NULL,label TEXT NOT NULL,created_at TEXT NOT NULL,last_used_at TEXT,revoked_at TEXT);")?;
    Ok(c)
}

/// End every sign-in (password change, `moneyhub sessions revoke-all`, "Sign out everywhere") and
/// forget every known browser, so none of them skips the install-wide wrong-password limit any more.
pub fn revoke_all(c: &Connection, at: i64) -> Result<usize, String> {
    let ended = c
        .execute("UPDATE access_sessions SET revoked_at=? WHERE revoked_at IS NULL", [at])
        .map_err(|e| e.to_string())?;
    c.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [crate::auth::DEVICE_EPOCH_SETTING, random_hex(16).as_str()],
    )
    .map_err(|e| e.to_string())?;
    Ok(ended)
}

/// Delete sign-ins that can never be used again: revoked over a day ago, or past their idle or hard limit.
pub fn prune(c: &Connection, at: i64) -> Result<usize, String> {
    c.execute(
        "DELETE FROM access_sessions WHERE revoked_at<=? OR expires_at<=? OR issued_at<=?",
        params![at - 86400, at, at - LIFETIME],
    )
    .map_err(|e| e.to_string())
}

const LIFETIME: i64 = crate::auth::COOKIE_DAYS * 86400;
const IDLE: i64 = crate::auth::IDLE_DAYS * 86400;

fn binding(o: &AccessContext) -> String {
    format!(
        "1:{}:{}:{}:{}",
        o.instance_id, o.household_id, o.actor_id, o.membership_id
    )
}

impl Identity {
    pub fn publication_fence(&self) -> Result<hub_store::heavylock::Held, String> {
        hub_store::heavylock::hold_file(&self.hub.with_file_name("identity.lock"), true)
            .map_err(|e| e.to_string())
    }

    pub fn prepare(c: &mut Connection, cfg: &Config) -> Result<Self, String> {
        c.pragma_update(None, "foreign_keys", true)
            .map_err(|e| e.to_string())?;
        let _held = hub_store::heavylock::hold_file(&cfg.data_dir.join("identity.lock"), true)
            .map_err(|e| e.to_string())?;
        let tx = c
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
            .map_err(|e| e.to_string())?;
        let exists: bool = tx
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM access_installation)",
                [],
                |r| r.get(0),
            )
            .map_err(|e| e.to_string())?;
        if !exists {
            let (instance, household, actor, member) = (
                random_hex(16),
                random_hex(16),
                random_hex(16),
                random_hex(16),
            );
            tx.execute("INSERT INTO access_actors(id) VALUES(?)", [&actor])
                .map_err(|e| e.to_string())?;
            tx.execute("INSERT INTO access_memberships(id,actor_id,household_id,role) VALUES(?,?,?,'owner')",params![member,actor,household]).map_err(|e|e.to_string())?;
            tx.execute(
                "INSERT INTO access_installation VALUES(1,?,?,?,?,0)",
                params![instance, household, actor, member],
            )
            .map_err(|e| e.to_string())?;
            for (kind, table) in [("agent", "agent_tokens"), ("receipt", "device_tokens")] {
                tx.execute(&format!("INSERT INTO access_grants SELECT ?,t.id,t.token_hash,i.instance_id,i.household_id,i.actor_id,i.membership_id,a.auth_version,m.version FROM {table} t CROSS JOIN access_installation i JOIN access_actors a ON a.id=i.actor_id JOIN access_memberships m ON m.id=i.membership_id"),[kind]).map_err(|e|e.to_string())?;
            }
        }
        let context = owner(&tx).map_err(|e| e.to_string())?;
        let was_ready: bool = tx
            .query_row(
                "SELECT ready FROM access_installation WHERE singleton=1",
                [],
                |r| r.get(0),
            )
            .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;
        let result = Self {
            hub: cfg.hub_db(),
            passkeys: cfg.passkeys_db(),
            owner: context,
        };
        let mut p = passkey_db(&result.passkeys).map_err(|e| e.to_string())?;
        let tx = p
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
            .map_err(|e| e.to_string())?;
        let mut old: Option<String> = tx
            .query_row(
                "SELECT value FROM meta WHERE key='owner_binding'",
                [],
                |r| r.get(0),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        let rebind = old.as_ref().is_some_and(|v| v != &binding(&result.owner))
            || was_ready && old.is_none();
        if rebind {
            let credentials: i64 = tx.query_row("SELECT count(*) FROM passkeys", [], |r| r.get(0))
                .map_err(|e| e.to_string())?;
            if credentials != 0 {
                return Err("passkey identity does not match this installation; restore hub.sqlite and passkeys.sqlite together from a backup made by this version".into());
            }
            tx.execute("DELETE FROM meta WHERE key IN ('owner_binding','owner_actor','owner_instance')", [])
                .map_err(|e| e.to_string())?;
            old = None;
        }
        tx.execute_batch("CREATE TABLE IF NOT EXISTS passkey_owners(credential_id TEXT PRIMARY KEY REFERENCES passkeys(credential_id),actor_id TEXT NOT NULL,instance_id TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS passkey_owner_issue AFTER INSERT ON passkeys BEGIN
            INSERT INTO passkey_owners VALUES(NEW.credential_id,(SELECT value FROM meta WHERE key='owner_actor'),(SELECT value FROM meta WHERE key='owner_instance')); END;").map_err(|e|e.to_string())?;
        if rebind {
            tx.execute("DELETE FROM passkey_owners", []).map_err(|e| e.to_string())?;
        }
        if old.is_none() {
            for (key, value) in [
                ("owner_binding", binding(&result.owner)),
                ("owner_actor", result.owner.actor_id.clone()),
                ("owner_instance", result.owner.instance_id.clone()),
            ] {
                tx.execute("INSERT INTO meta VALUES(?,?)", params![key, value])
                    .map_err(|e| e.to_string())?;
            }
            tx.execute(
                "INSERT INTO passkey_owners SELECT credential_id,?,? FROM passkeys",
                params![result.owner.actor_id, result.owner.instance_id],
            )
            .map_err(|e| e.to_string())?;
        }
        tx.execute(
            "INSERT INTO meta VALUES('owner_ready','1') ON CONFLICT(key) DO UPDATE SET value='1'",
            [],
        )
        .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;
        result.check_passkeys()?;
        c.execute(
            "UPDATE access_installation SET ready=1 WHERE singleton=1",
            [],
        )
        .map_err(|e| e.to_string())?;
        result.ready(c)?;
        Ok(result)
    }

    fn check_passkeys(&self) -> Result<(), String> {
        let p = Connection::open_with_flags(&self.passkeys, OpenFlags::SQLITE_OPEN_READ_ONLY)
            .map_err(|e| e.to_string())?;
        let expected = binding(&self.owner);
        let valid:bool=p.query_row("SELECT
            (SELECT value FROM meta WHERE key='owner_binding')=? AND
            (SELECT value FROM meta WHERE key='owner_ready')='1' AND
            (SELECT value FROM meta WHERE key='owner_actor')=? AND
            (SELECT value FROM meta WHERE key='owner_instance')=? AND
            NOT EXISTS(SELECT 1 FROM passkeys p LEFT JOIN passkey_owners o USING(credential_id) WHERE o.actor_id IS NULL OR o.actor_id<>? OR o.instance_id<>?)",
            params![expected,self.owner.actor_id,self.owner.instance_id,self.owner.actor_id,self.owner.instance_id],|r|r.get(0)).map_err(|e|e.to_string())?;
        if valid {
            Ok(())
        } else {
            Err("passkey identity is not ready".into())
        }
    }

    pub fn connection(&self) -> Result<Connection, String> {
        let c = Connection::open_with_flags(&self.hub, OpenFlags::SQLITE_OPEN_READ_WRITE)
            .map_err(|e| e.to_string())?;
        c.busy_timeout(std::time::Duration::from_secs(5))
            .map_err(|e| e.to_string())?;
        c.pragma_update(None, "foreign_keys", true)
            .map_err(|e| e.to_string())?;
        Ok(c)
    }

    pub fn ready(&self, c: &Connection) -> Result<AccessContext, String> {
        let current = owner(c).map_err(|e| e.to_string())?;
        let ready: bool = c
            .query_row(
                "SELECT ready FROM access_installation WHERE singleton=1",
                [],
                |r| r.get(0),
            )
            .map_err(|e| e.to_string())?;
        if !ready || current != self.owner {
            return Err("owner identity is not ready".into());
        }
        self.check_passkeys()?;
        Ok(current)
    }

    pub fn grant(
        &self,
        c: &Connection,
        kind: &str,
        id: i64,
        hash: &str,
    ) -> Result<AccessContext, String> {
        let o = self.ready(c)?;
        let ok:bool=c.query_row("SELECT EXISTS(SELECT 1 FROM access_grants WHERE kind=? AND token_id=? AND token_hash=? AND instance_id=? AND household_id=? AND actor_id=? AND membership_id=? AND auth_version=? AND membership_version=?)",
            params![kind,id,hash,o.instance_id,o.household_id,o.actor_id,o.membership_id,o.auth_version,o.membership_version],|r|r.get(0)).map_err(|e|e.to_string())?;
        if ok {
            Ok(o)
        } else {
            Err("grant is not bound to this owner".into())
        }
    }

    pub fn issue(&self) -> Result<String, String> {
        self.issue_at(now_f() as i64)
    }

    fn issue_at(&self, at: i64) -> Result<String, String> {
        let c = self.connection()?;
        let o = self.ready(&c)?;
        let raw = format!("mh2_{}", random_hex(32));
        c.execute(
            "INSERT INTO access_sessions VALUES(?,?,?,?,?,?,?,?,?,NULL)",
            params![
                platform::hash(&raw),
                o.instance_id,
                o.household_id,
                o.actor_id,
                o.membership_id,
                o.auth_version,
                o.membership_version,
                at,
                at + IDLE.min(LIFETIME)
            ],
        )
        .map_err(|e| e.to_string())?;
        Ok(raw)
    }

    pub fn resolve(&self, raw: &str) -> Result<AccessContext, String> {
        self.resolve_at(raw, now_f() as i64)
    }

    /// A session is valid until it goes `IDLE_DAYS` unused or reaches `COOKIE_DAYS` since sign-in.
    /// Each use pushes the idle limit forward (written at most hourly).
    fn resolve_at(&self, raw: &str, at: i64) -> Result<AccessContext, String> {
        if raw.len() != 68
            || !raw.starts_with("mh2_")
            || !raw.as_bytes()[4..].iter().all(u8::is_ascii_hexdigit)
        {
            return Err("invalid session".into());
        }
        let c = self.connection()?;
        let o = self.ready(&c)?;
        let hash = platform::hash(raw);
        let ok:bool=c.query_row("SELECT EXISTS(SELECT 1 FROM access_sessions WHERE token_hash=? AND instance_id=? AND household_id=? AND actor_id=? AND membership_id=? AND auth_version=? AND membership_version=? AND issued_at<=? AND issued_at>? AND expires_at>? AND revoked_at IS NULL)",params![hash,o.instance_id,o.household_id,o.actor_id,o.membership_id,o.auth_version,o.membership_version,at,at-LIFETIME,at],|r|r.get(0)).map_err(|e|e.to_string())?;
        if ok {
            // A full disk or a busy store must not sign anyone out: the session is good, only its new limit isn't saved.
            let _ = c.execute(
                "UPDATE access_sessions SET expires_at=min(issued_at+?1,?2+?3) WHERE token_hash=?4 AND revoked_at IS NULL
                 AND (expires_at<min(issued_at+?1,?2+?3)-3600 OR expires_at>min(issued_at+?1,?2+?3))",
                params![LIFETIME, at, IDLE, hash],
            );
            Ok(o)
        } else {
            Err("invalid session".into())
        }
    }

    pub fn logout(&self, raw: Option<&str>) -> Result<(), String> {
        let c = self.connection()?;
        self.ready(&c)?;
        if let Some(raw) = raw {
            c.execute(
                "UPDATE access_sessions SET revoked_at=coalesce(revoked_at,?) WHERE token_hash=?",
                params![now_f() as i64, platform::hash(raw)],
            )
            .map_err(|e| e.to_string())?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Scratch(PathBuf);
    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn installation() -> (Scratch, Identity, Config) {
        let dir = std::env::temp_dir().join(format!("plainbook-identity-{}", random_hex(8)));
        hubdb::private_dir(&dir).unwrap();
        let cfg = Config {
            money_db: dir.join("bank.sqlite"), data_dir: dir.clone(), pin: None,
            password: Some("synthetic owner password".into()), password_hash: None, origins: vec![],
            trusted_proxy: false, trusted_proxy_from: vec![], bank_source: None, notifier: "none".into(),
            plugins: String::new(), agent_rate: 60, agent_audit_days: 365, intake_max_mb: 25, no_auth: false,
            bind: "127.0.0.1".into(), port: 8151, link_helper_env: None, receipts: false, receipts_min_free_mb: 0,
            statements: dir.join("s.jsonl"), stale_hours: 36.0, rp_id: None, origin: None, demo: false,
        };
        let mut c = hubdb::open(&cfg.hub_db(), true).unwrap();
        let identity = Identity::prepare(&mut c, &cfg).unwrap();
        (Scratch(dir), identity, cfg)
    }

    const DAY: i64 = 86400;

    #[test]
    fn sessions_end_after_thirty_idle_days_or_ninety_in_all() {
        let (_dir, id, _) = installation();
        let t = 1_900_000_000;
        let idle = id.issue_at(t).unwrap();
        assert!(id.resolve_at(&idle, t + 29 * DAY).is_ok());
        assert!(id.resolve_at(&idle, t + 58 * DAY).is_ok(), "each use moves the idle limit");
        assert!(id.resolve_at(&idle, t + 89 * DAY).is_err(), "31 days without use");
        let busy = id.issue_at(t).unwrap();
        for day in (10..=80).step_by(10) {
            assert!(id.resolve_at(&busy, t + day * DAY).is_ok(), "day {day}");
        }
        assert!(id.resolve_at(&busy, t + 89 * DAY).is_ok());
        assert!(id.resolve_at(&busy, t + 90 * DAY).is_err(), "the hard limit holds even with daily use");
    }

    #[test]
    fn a_session_that_cannot_be_renewed_still_reads() {
        let (_dir, id, _) = installation();
        let t = 1_900_000_000;
        let raw = id.issue_at(t).unwrap();
        let c = id.connection().unwrap();
        c.execute_batch("CREATE TRIGGER disk_full BEFORE UPDATE ON access_sessions BEGIN SELECT RAISE(ABORT,'database or disk is full'); END").unwrap();
        assert!(id.resolve_at(&raw, t + 7200).is_ok());
        assert!(id.resolve_at(&raw, t + 31 * DAY).is_err(), "it still ends");
    }

    #[test]
    fn sessions_from_older_versions_get_the_new_limits() {
        let (_dir, id, _) = installation();
        let t = 1_900_000_000;
        let old = id.issue_at(t).unwrap();
        let c = id.connection().unwrap();
        c.execute("UPDATE access_sessions SET expires_at=?", [t + 400 * DAY]).unwrap();
        assert!(id.resolve_at(&old, t + DAY).is_ok());
        let expires: i64 = c.query_row("SELECT expires_at FROM access_sessions", [], |r| r.get(0)).unwrap();
        assert_eq!(expires, t + 31 * DAY);
        assert!(id.resolve_at(&old, t + 33 * DAY).is_err());
    }

    #[test]
    fn revoke_all_and_prune() {
        let (_dir, id, _) = installation();
        let t = now_f() as i64;
        let a = id.issue_at(t).unwrap();
        let b = id.issue_at(t).unwrap();
        let c = id.connection().unwrap();
        assert_eq!(revoke_all(&c, t).unwrap(), 2);
        assert!(id.resolve(&a).is_err() && id.resolve(&b).is_err());
        let fresh = id.issue().unwrap();
        assert_eq!(prune(&c, t + 10).unwrap(), 0, "revoked rows stay a day");
        assert_eq!(prune(&c, t + DAY + 1).unwrap(), 2);
        assert!(id.resolve(&fresh).is_ok());
        assert_eq!(prune(&c, t + 31 * DAY).unwrap(), 1, "past its idle limit");
    }

    #[test]
    fn known_device_cookies_are_signed_expire_and_end_with_revoke_all_or_a_password_change() {
        let (_dir, id, cfg) = installation();
        let c = id.connection().unwrap();
        let sessions = crate::auth::Sessions::new(vec![7u8; 32], &cfg, id.clone()).unwrap();
        let t = 1_900_000_000;
        let device = sessions.device_token_at(&c, t).unwrap();
        assert!(sessions.known_device_at(&c, Some(&device), t + 1));
        assert!(sessions.known_device_at(&c, Some(&device), t + 399 * DAY));
        assert!(!sessions.known_device_at(&c, Some(&device), t + 401 * DAY), "it expires");
        assert!(!sessions.known_device_at(&c, None, t));
        let (head, tag) = device.rsplit_once('.').unwrap();
        let nonce = head.split_once('.').unwrap().1;
        assert!(!sessions.known_device_at(&c, Some(&format!("{}.{nonce}.{tag}", t + 100)), t + 200), "the issue time is signed");
        assert!(!sessions.known_device_at(&c, Some(&format!("{head}.AAAA")), t + 1));
        assert!(!sessions.known_device_at(&c, Some(&format!("{device}.x")), t + 1));
        let other_key = crate::auth::Sessions::new(vec![8u8; 32], &cfg, id.clone()).unwrap();
        assert!(!other_key.known_device_at(&c, Some(&device), t + 1), "signed with session.key");
        revoke_all(&c, t + 2).unwrap();
        assert!(!sessions.known_device_at(&c, Some(&device), t + 3), "revoke-all forgets known browsers");
        let again = sessions.device_token_at(&c, t + 3).unwrap();
        assert!(sessions.known_device_at(&c, Some(&again), t + 4));
        let other = Config { password: Some("a different password".into()), ..cfg.clone() };
        assert!(crate::auth::settle_credential(&c, "password", &other).unwrap().1);
        assert!(!sessions.known_device_at(&c, Some(&again), t + 5), "so does a password change");
    }

    #[test]
    fn a_changed_password_ends_every_session() {
        let (_dir, id, cfg) = installation();
        let c = id.connection().unwrap();
        let (v1, changed) = crate::auth::settle_credential(&c, "password", &cfg).unwrap();
        assert!(!changed, "the first fingerprint ends nothing");
        let kept = id.issue().unwrap();
        let (v2, changed) = crate::auth::settle_credential(&c, "password", &cfg).unwrap();
        assert!(!changed);
        assert_eq!(v1, v2, "the saved verifier is reused");
        assert!(id.resolve(&kept).is_ok());
        let other = Config { password: Some("a different password".into()), ..cfg.clone() };
        let (_, changed) = crate::auth::settle_credential(&c, "password", &other).unwrap();
        assert!(changed);
        assert!(id.resolve(&kept).is_err());
        let next = id.issue().unwrap();
        let salt = base64::Engine::encode(&base64::engine::general_purpose::STANDARD, b"0123456789abcdef");
        let hashed = Config { password_hash: Some(format!("scrypt$16384$8$1${salt}$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")), ..other };
        assert!(crate::auth::settle_credential(&c, "password", &hashed).unwrap().1);
        assert!(id.resolve(&next).is_err());
        let off = id.issue().unwrap();
        assert!(crate::auth::settle_credential(&c, "off", &cfg).unwrap().1, "switching sign-in off counts too");
        assert!(id.resolve(&off).is_err());
        let weak = Config { password_hash: Some(format!("scrypt$4096$8$1${salt}$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")), ..cfg };
        assert!(crate::auth::settle_credential(&c, "password", &weak).unwrap_err().contains("16384"));
    }
}
