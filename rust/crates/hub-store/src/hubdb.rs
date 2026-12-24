use rusqlite::{Connection, OpenFlags, params};
use serde_json::Value;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;

pub use views::db::{Row, get_setting, rows};

pub const SCHEMA: std::ops::RangeInclusive<i64> = 1..=crate::migrations::MIGRATIONS.len() as i64;

pub fn private_dir(dir: &Path) -> std::io::Result<()> {
    std::fs::DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))
}

pub fn private_file(p: &Path) -> std::io::Result<()> {
    std::fs::OpenOptions::new().read(true).write(true).create(true).truncate(false).mode(0o600).open(p)?;
    std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o600))
}

fn versions(conn: &Connection) -> Result<Vec<i64>, String> {
    let has: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations')", [], |r| r.get(0),
    ).map_err(|e| e.to_string())?;
    if !has {
        return Ok(vec![]);
    }
    let mut st = conn.prepare("SELECT version FROM schema_migrations ORDER BY version").map_err(|e| e.to_string())?;
    st.query_map([], |r| r.get(0)).and_then(Iterator::collect).map_err(|e| e.to_string())
}

fn known(conn: &Connection, have: &[i64]) -> Result<(), String> {
    if let Some(v) = have.iter().find(|v| !SCHEMA.contains(v)) {
        return Err(format!("This data was last used by a newer Plainbook (app store schema version {v}; this program knows up to {}). Update Plainbook, or restore the backup made before the update: look for \"before-v\" in the backups folder. See \"Go back to the older version\" in docs/install.md.", SCHEMA.end()));
    }
    if have != (1..=have.len() as i64).collect::<Vec<_>>() {
        return Err("app store schema history has gaps; restore a validated backup".into());
    }
    if have.is_empty() {
        return Ok(());
    }
    let mut stmt = conn.prepare("SELECT version, name FROM schema_migrations ORDER BY version").map_err(|e| e.to_string())?;
    let names = stmt.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Option<String>>(1)?))).map_err(|e| e.to_string())?;
    for row in names {
        let (version, name) = row.map_err(|e| e.to_string())?;
        let expected = crate::migrations::MIGRATIONS.iter().find(|m| m.0 == version).expect("known version").1;
        if name.as_deref() != Some(expected) {
            return Err(format!("app store migration {version} does not match this schema family"));
        }
    }
    Ok(())
}

/// What a failed open means for the owner, with the system's own words kept.
pub fn explain(path: &Path, error: &str) -> String {
    let error = error.trim_end_matches('.');
    let lower = error.to_lowercase();
    let has = |words: &[&str]| words.iter().any(|w| lower.contains(w));
    if has(&["malformed", "not a database"]) {
        return format!("{} is damaged ({error}). Keep the file, then restore your newest backup.", path.display());
    }
    if has(&["permission denied", "readonly", "read-only", "unable to open", "operation not permitted"]) {
        return format!("Plainbook can't use {} ({error}). The user that runs Plainbook must own the data folder and be able to write to it.", path.display());
    }
    // SQLite calls a disk with nothing left at all an I/O error.
    let full = |path: &Path| path.parent().and_then(free_bytes).is_some_and(|bytes| bytes < 1 << 20);
    if has(&["no space", "disk is full"]) || has(&["disk i/o error"]) && full(path) {
        return format!("The disk with {} is full ({error}). Free some space, then try again.", path.display());
    }
    error.to_string()
}

pub fn free_bytes(dir: &Path) -> Option<u64> {
    use std::os::unix::ffi::OsStrExt;
    let path = std::ffi::CString::new(dir.as_os_str().as_bytes()).ok()?;
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    (unsafe { libc::statvfs(path.as_ptr(), &mut stat) } == 0).then(|| stat.f_bavail as u64 * stat.f_frsize as u64)
}

/// The newest upgrade this store has had (0 for a store without a version), and one of its settings.
pub fn version(path: &Path, key: &str) -> Result<(i64, Option<String>), String> {
    let read = || -> Result<(i64, Option<String>), String> {
        let c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE).map_err(|e| e.to_string())?;
        c.busy_timeout(std::time::Duration::from_secs(5)).map_err(|e| e.to_string())?;
        let have = versions(&c)?.last().copied().unwrap_or(0);
        Ok((have, if have > 0 { get_setting(&c, key).map_err(|e| e.to_string())? } else { None }))
    };
    read().map_err(|e| explain(path, &e))
}

pub fn now() -> String {
    views::dt::Dt::now_utc().drop_micros().isoformat()
}

fn complete(have: &[i64]) -> bool {
    SCHEMA.clone().all(|v| have.contains(&v)) && have.iter().all(|v| SCHEMA.contains(v))
}

pub fn open(path: &Path, migrate: bool) -> Result<Connection, String> {
    open_target(path, migrate, None, false)
}

pub fn open_target(path: &Path, migrate: bool, target: Option<i64>, baseline: bool) -> Result<Connection, String> {
    open_inner(path,migrate,target,baseline,true)
}

pub fn migrate_locked(path:&Path,target:Option<i64>,baseline:bool,_held:&crate::heavylock::Held)->Result<Connection,String>{
    open_inner(path,true,target,baseline,false)
}

fn open_inner(path:&Path,migrate:bool,target:Option<i64>,baseline:bool,lock:bool)->Result<Connection,String>{
    open_checked(path,migrate,target,baseline,lock).map_err(|e|explain(path,&e))
}

fn open_checked(path:&Path,migrate:bool,target:Option<i64>,baseline:bool,lock:bool)->Result<Connection,String>{
    if let Some(data) = path.parent() {
        crate::heavylock::refuse_unfinished_restore(data).map_err(|error| error.to_string())?;
    }
    unsafe { libc::umask(0o077) };
    let dir = path.parent().unwrap_or(Path::new("."));
    private_dir(dir).map_err(|e| e.to_string())?;
    if !migrate && !path.exists() {
        return Err("app store missing; run `plainbook migrate` first".into());
    }
    let _lock = if migrate && lock {
        Some(crate::heavylock::hold_file(&path.with_file_name(format!("{}.lock", path.file_name().unwrap_or_default().to_string_lossy())), true)
            .map_err(|e| e.to_string())?)
    } else { None };
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX
        | if migrate { OpenFlags::SQLITE_OPEN_CREATE } else { OpenFlags::empty() };
    private_file(path).map_err(|e| e.to_string())?;
    let mut c = Connection::open_with_flags(path, flags).map_err(|e| e.to_string())?;
    c.busy_timeout(std::time::Duration::from_secs(5)).map_err(|e| e.to_string())?;
    let mut have = versions(&c)?;
    known(&c, &have)?;
    if have.is_empty() && views::db::has_table(&c,"settings").map_err(|e|e.to_string())? && !baseline {
        return Err("this store has tables but no schema version: back it up, then run `migrate --baseline`".into());
    }
    if baseline {
        if !have.is_empty() {return Err("this store already records its schema version".into());}
        if !views::db::has_table(&c,"settings").map_err(|e|e.to_string())? {return Err("no Plainbook store here: nothing to stamp".into());}
    }
    if !migrate && !complete(&have) {
        return Err(format!("app store schema versions {have:?}; run `plainbook migrate` first"));
    }
    c.pragma_update(None, "journal_mode", "WAL").map_err(|e| e.to_string())?;
    if migrate {
        c.execute_batch("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")
            .map_err(|e| e.to_string())?;
        if baseline {
            let tx=c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate).map_err(|e|e.to_string())?;
            tx.execute("INSERT INTO schema_migrations VALUES(1,?,?)",params![crate::migrations::MIGRATIONS[0].1,now()]).map_err(|e|e.to_string())?;
            tx.commit().map_err(|e|e.to_string())?;
            have.push(1);
        }
        for &(version, name, sql) in crate::migrations::MIGRATIONS {
            if target.is_some_and(|stop| version>stop) {continue;}
            if have.contains(&version) { continue; }
            let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate).map_err(|e| e.to_string())?;
            tx.execute_batch(sql).map_err(|e| format!("migration {version}: {e}"))?;
            tx.execute("INSERT INTO schema_migrations VALUES(?,?,?)", params![version, name, now()]).map_err(|e| e.to_string())?;
            tx.commit().map_err(|e| e.to_string())?;
        }
    }
    Ok(c)
}

pub fn migrate_only(path: &Path) -> Result<Vec<i64>, String> {
    let c = open(path, true)?;
    versions(&c)
}

pub fn set_setting(conn: &Connection, key: &str, value: &str) -> rusqlite::Result<()> {
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        params![key, value],
    )
    .map(|_| ())
}

pub fn seed_taxonomy(conn: &Connection) -> rusqlite::Result<usize> {
    let have: std::collections::HashSet<String> =
        conn.prepare("SELECT id FROM taxonomy")?.query_map([], |r| r.get(0))?.collect::<Result<_, _>>()?;
    let stamp = now();
    let mut n = 0;
    for (k, (nid, parent, label, role)) in views::tax::DEFAULT_NODES.iter().enumerate() {
        if have.contains(*nid) {
            continue;
        }
        conn.execute(
            "INSERT INTO taxonomy(id, parent_id, label, role, sort, source, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            params![nid, parent, label, role, k as i64, "default", stamp, stamp],
        )?;
        n += 1;
    }
    Ok(n)
}

const STARTERS: [(&str, &str, &[&str]); 2] =
    [("ai", "AI", &["subscriptions.tech.ai"]), ("house", "House", &["rent", "utilities", "household", "shopping.home"])];
const STARTERS_SETTING: &str = "folders.starters_seeded";
const VIEWER: i64 = 1;

pub fn seed_starters(conn: &Connection) -> rusqlite::Result<usize> {
    if get_setting(conn, STARTERS_SETTING)?.is_some_and(|v| !v.is_empty()) {
        return Ok(0);
    }
    if conn.query_row("SELECT 1 FROM taxonomy LIMIT 1", [], |_| Ok(())).is_err() {
        seed_taxonomy(conn)?;
    }
    let tax = views::tax::Taxonomy::load(conn)?;
    let stamp = now();
    let tx = conn.unchecked_transaction()?;
    let mut sort: i64 = tx.query_row("SELECT coalesce(max(sort), 0) FROM folders WHERE owner_id=?", [VIEWER], |r| r.get(0))?;
    let mut made = 0;
    for (slug, name, cats) in STARTERS {
        if tx.query_row("SELECT 1 FROM folders WHERE owner_id=? AND slug=?", params![VIEWER, slug], |_| Ok(())).is_ok() {
            continue;
        }
        sort += 1;
        tx.execute(
            "INSERT INTO folders(owner_id, visibility, slug, name, sort, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            params![VIEWER, "private", slug, name, sort, stamp, stamp],
        )?;
        let fid = tx.last_insert_rowid();
        let mut refs: Vec<String> = vec![];
        for r in cats.iter().filter_map(|c| views::folders::resolve_category(&tax, c)) {
            if !refs.contains(&r) {
                refs.push(r);
            }
        }
        for r in refs {
            tx.execute(
                "INSERT INTO folder_members(folder_id, kind, ref, mode, created_at, created_by) VALUES(?,?,?,?,?,?)",
                params![fid, "category", r, "in", stamp, "starter"],
            )?;
        }
        made += 1;
    }
    set_setting(&tx, STARTERS_SETTING, &stamp)?;
    tx.commit()?;
    Ok(made)
}

pub fn status(path: &Path) -> Result<Value,String> {
    let wal=path.with_file_name(format!("{}-wal",path.file_name().unwrap_or_default().to_string_lossy()));
    let c=if std::fs::metadata(&wal).is_ok_and(|m|m.len()>0) {
        let shm=path.with_file_name(format!("{}-shm",path.file_name().unwrap_or_default().to_string_lossy()));
        if !shm.exists(){return Err("status needs the existing WAL index; checkpoint with the owning app first".into());}
        Connection::open_with_flags(path,OpenFlags::SQLITE_OPEN_READ_ONLY)
    } else {
        let mut uri=String::from("file:");
        use std::os::unix::ffi::OsStrExt;
        for &b in path.as_os_str().as_bytes(){
            if b.is_ascii_alphanumeric() || b"/._-".contains(&b){uri.push(b as char)}else{uri.push_str(&format!("%{b:02X}"));}
        }
        uri.push_str("?mode=ro&immutable=1");
        Connection::open_with_flags(uri,OpenFlags::SQLITE_OPEN_READ_ONLY|OpenFlags::SQLITE_OPEN_URI)
    }.map_err(|e|e.to_string())?;
    let have=versions(&c)?;
    known(&c,&have)?;
    let pending:Vec<Value>=crate::migrations::MIGRATIONS.iter().filter(|m|!have.contains(&m.0)).map(|m|serde_json::json!({"version":m.0,"name":m.1})).collect();
    Ok(serde_json::json!({"version":have.last().copied().unwrap_or(0),"head":SCHEMA.end(),"pending":pending}))
}
