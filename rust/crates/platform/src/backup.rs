use crate::Result;
use chrono::{Datelike, NaiveDateTime};
use flate2::{Compression, read::GzDecoder, write::GzEncoder};
use rusqlite::Connection;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    io::Read,
    os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt},
    path::{Component, Path, PathBuf},
};
use views::py::Get;
const STORES: &[&str] = &["hub.sqlite", "bank.sqlite", "passkeys.sqlite"];
const FILES: &[&str] = &[
    "bill-statements.jsonl",
    "session.key",
    "receipts-request",
    "sync-request",
    "schedule.json",
];
const KEPT_DIRS: &[&str] = &["receipts", "intake", "logos"];
const DIRS: &[&str] = &["receipts", "receipts-inbox", "intake", "logos", crate::intake::uploads::INBOX];
const MAX_MANIFEST: u64 = 16 * 1024 * 1024;
const SIDECARS: [&str; 3] = ["-wal", "-shm", "-journal"];
const SETUP_CODE: &str = "setup-code.json";
const JOURNAL: &str = "restore-journal.json";
pub(crate) const BUSY: &str = "background job active; retry checkpoint after it finishes";
const TAKEN: &str = "backup already exists";
const DAY: std::time::Duration = std::time::Duration::from_secs(86400);

fn manifest_bytes(manifest: &Value, limit: u64) -> Result<Vec<u8>> {
    let bytes = serde_json::to_vec_pretty(manifest).map_err(|e| e.to_string())?;
    if bytes.len() as u64 > limit {
        return Err("the backup manifest is too large".into());
    }
    Ok(bytes)
}

#[test]
fn manifest_limit_counts_the_serialized_bytes() {
    let manifest = json!({"files": [{"name":"intake/files/é"}]});
    let bytes = serde_json::to_vec_pretty(&manifest).unwrap();
    let size = bytes.len() as u64;
    assert_eq!(manifest_bytes(&manifest, size).unwrap(), bytes);
    assert!(manifest_bytes(&manifest, size - 1).is_err());
}

// Extraction has already consumed its space. Add all remaining copies on each
// filesystem, including external bank files whose rollback copies go under data.
#[derive(Default)]
struct CopySpace(BTreeMap<u64, u64>);

impl CopySpace {
    fn add(&mut self, source: &Path, folder: &Path) -> Result<()> {
        use std::os::unix::fs::MetadataExt;
        no_links(source)?;
        if !source.try_exists().map_err(|e| e.to_string())? {
            return Ok(());
        }
        let disk = folder.ancestors().find(|p| p.is_dir()).ok_or("missing destination directory")?;
        let device = disk.metadata().map_err(|e| e.to_string())?.dev();
        let files = if source.is_dir() { walk(source)? } else { vec![source.to_path_buf()] };
        let need = self.0.entry(device).or_default();
        for file in files {
            *need = need.saturating_add(file.metadata().map_err(|e| e.to_string())?.len());
        }
        let free = hub_store::hubdb::free_bytes(disk).ok_or("cannot check free space for restore")?;
        if *need > free {
            return Err(format!("restore needs {} for new and previous files on {}. You have {} free.",
                crate::size_text(*need, true), disk.display(), crate::size_text(free, false)));
        }
        Ok(())
    }
}

#[test]
fn rollback_and_destination_copies_share_one_budget_per_disk() {
    use std::os::unix::fs::MetadataExt;
    let temp = Temp::new(&std::env::temp_dir(), "space-test").unwrap();
    let file = temp.0.join("copy");
    fs::write(&file, [0; 10]).unwrap();
    let mut budget = CopySpace::default();
    budget.add(&file, &temp.0.join("not-yet-created")).unwrap();
    budget.add(&file, &temp.0).unwrap();
    let device = temp.0.metadata().unwrap().dev();
    assert_eq!(budget.0[&device], 20);
    budget.0.insert(device, u64::MAX);
    let message = budget.add(&file, &temp.0).unwrap_err();
    assert!(message.contains(" GB for new and previous files"), "{message}");
    assert!(message.contains("B free") && !message.contains("bytes"), "{message}");
}

pub struct Paths {
    pub data: PathBuf,
    pub bank: PathBuf,
    pub statements: PathBuf,
}
impl Paths {
    pub fn local(data: &Path) -> Self {
        Self {
            data: data.into(),
            bank: data.join("bank.sqlite"),
            statements: data.join("bill-statements.jsonl"),
        }
    }
    pub fn configured(cfg: &hub_store::config::Config) -> Self {
        Self {
            data: cfg.data_dir.clone(),
            bank: cfg.money_db.clone(),
            statements: cfg.statements.clone(),
        }
    }
    fn role(&self, name: &str) -> PathBuf {
        match name {
            "bank.sqlite" => self.bank.clone(),
            "bill-statements.jsonl" => self.statements.clone(),
            _ => self.data.join(name),
        }
    }
    /// Everything a restore may replace: databases with their sidecars, then files, then folders.
    fn roles(&self) -> Vec<String> {
        STORES
            .iter()
            .flat_map(|name| SIDECARS.map(|suffix| format!("{name}{suffix}")))
            .chain(STORES.iter().chain(FILES).chain(DIRS).map(|name| name.to_string()))
            .collect()
    }
    fn destination(&self, role: &str) -> PathBuf {
        for name in STORES {
            if let Some(suffix) = role.strip_prefix(name).filter(|s| SIDECARS.contains(s)) {
                return PathBuf::from(format!("{}{suffix}", self.role(name).display()));
            }
        }
        self.role(role)
    }
    fn folders(&self) -> BTreeSet<PathBuf> {
        [Some(self.data.as_path()), self.bank.parent(), self.statements.parent()]
            .into_iter()
            .flatten()
            .map(PathBuf::from)
            .collect()
    }
    fn validate(&self) -> Result<()> {
        let mut used = BTreeSet::new();
        for name in STORES.iter().chain(FILES).chain(DIRS) {
            let path = self.role(name);
            no_links(&path)?;
            if !path.is_absolute() || path.components().any(|c| matches!(c, Component::ParentDir)) {
                return Err("checkpoint paths must be absolute without parent traversal".into());
            }
            if !used.insert(path) {
                return Err("checkpoint roles must have distinct destinations".into());
            }
        }
        for name in STORES {
            for suffix in SIDECARS {
                let sidecar = PathBuf::from(format!("{}{suffix}", self.role(name).display()));
                if used.contains(&sidecar) {
                    return Err("configured role overlaps a SQLite sidecar".into());
                }
            }
        }
        for file in [&self.bank, &self.statements] {
            for dir in DIRS {
                if file.starts_with(self.data.join(dir)) {
                    return Err("configured files overlap a media role".into());
                }
            }
        }
        Ok(())
    }
}
fn no_links(path: &Path) -> Result<()> {
    for ancestor in path.ancestors() {
        match fs::symlink_metadata(ancestor) {
            Ok(m) if m.file_type().is_symlink() => {
                return Err(format!("symlink refused: {}", ancestor.display()));
            }
            Ok(_) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.to_string()),
        }
    }
    Ok(())
}
struct Temp(PathBuf);
impl Temp {
    fn new(parent: &Path, prefix: &str) -> Result<Self> {
        let path = parent.join(format!(".{prefix}-{}", crate::random_token("")?));
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&path)
            .map_err(|e| e.to_string())?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).map_err(|e| e.to_string())?;
        Ok(Self(path))
    }
}
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn private(path: &Path) -> Result<()> {
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).map_err(|e| e.to_string())
}
fn hash(path: &Path) -> Result<String> {
    let mut file = File::open(path).map_err(|e| e.to_string())?;
    let mut digest = Sha256::new();
    let mut buffer = [0; 1024 * 1024];
    loop {
        let n = file.read(&mut buffer).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        digest.update(&buffer[..n]);
    }
    Ok(digest
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect())
}
fn timestamp() -> String {
    crate::now()[..19].replace(['-', ':'], "") + "Z"
}
fn walk(root: &Path) -> Result<Vec<PathBuf>> {
    let mut files = vec![];
    no_links(root)?;
    if !root.is_dir() {
        return Ok(files);
    }
    for entry in fs::read_dir(root).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let ty = entry.file_type().map_err(|e| e.to_string())?;
        if ty.is_symlink() {
            return Err("symlink refused in checkpoint files".into());
        }
        if ty.is_dir() {
            files.extend(walk(&entry.path())?);
        } else if ty.is_file() {
            files.push(entry.path());
        } else {
            return Err("non-regular checkpoint file".into());
        }
    }
    files.sort();
    Ok(files)
}
fn snapshot_ro(path: &Path) -> Result<Connection> {
    if PathBuf::from(format!("{}-wal", path.display())).is_file() {
        return Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
            .map_err(|error| error.to_string());
    }
    let uri = url::Url::from_file_path(path).map_err(|_| "invalid snapshot path")?;
    Connection::open_with_flags(
        format!("{uri}?mode=ro&immutable=1"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|e| e.to_string())
}
pub fn schema(path: &Path) -> Result<Value> {
    let conn = snapshot_ro(path)?;
    let exists = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'",
            [],
            |r| r.get::<_, i64>(0),
        )
        .is_ok();
    if !exists {
        return Ok(Value::Null);
    }
    Ok(json!(
        conn.query_row("SELECT max(version) FROM schema_migrations", [], |r| r
            .get::<_, Option<
            i64,
        >>(
            0
        ))
        .map_err(|e| e.to_string())?
    ))
}
pub fn create(
    data: &Path,
    out: Option<&Path>,
    with_files: bool,
    stamp: Option<&str>,
) -> Result<Value> {
    create_paths(&Paths::local(data), out, with_files, stamp, None)
}
pub fn create_paths(
    paths: &Paths,
    out: Option<&Path>,
    with_files: bool,
    stamp: Option<&str>,
    migration: Option<&hub_store::heavylock::Held>,
) -> Result<Value> {
    paths.validate()?;
    let data = &paths.data;
    let _running = hub_store::heavylock::running(data).map_err(|error| error.to_string())?;
    let _migration = if migration.is_none() {
        Some(
            hub_store::heavylock::hold_file(&data.join("hub.sqlite.lock"), true)
                .map_err(|e| e.to_string())?,
        )
    } else {
        None
    };
    let _heavy = hub_store::heavylock::hold(data, false)
        .map_err(|_| BUSY)?;
    let _uploads = hub_store::heavylock::hold_file(&data.join("uploads.lock"), true)
        .map_err(|e| e.to_string())?;
    let hub = data.join("hub.sqlite");
    if !hub.is_file() {
        return Err(format!("no app store at {}", hub.display()));
    }
    let output = out
        .map(PathBuf::from)
        .unwrap_or_else(|| data.join("backups"));
    for dir in DIRS {
        if output.starts_with(data.join(dir)) {
            return Err("backup output overlaps a media role".into());
        }
    }
    no_links(&output)?;
    hub_store::hubdb::private_dir(&output).map_err(|e| e.to_string())?;
    let identity_lock = hub_store::heavylock::hold_file(&data.join("identity.lock"), true)
        .map_err(|e| e.to_string())?;
    hub_store::heavylock::refuse_unfinished_restore(data).map_err(|error| error.to_string())?;
    // The migration lock keeps other backups of this data out, so a hidden folder in its own backups was left by a stopped one.
    sweep(&output, ".backup-", if output == data.join("backups") { std::time::Duration::ZERO } else { DAY });
    let staging = Temp::new(&output, "backup")?;
    let temp = Temp::new(&staging.0, "snapshot")?;
    let linked = Temp::new(&staging.0, "linked")?;
    let mut writers = vec![];
    for name in STORES {
        let source = paths.role(name);
        if source.exists() {
            no_links(&source)?;
            if !source.is_file() {
                return Err("store role is not a regular file".into());
            }
            let conn =
                Connection::open_with_flags(&source, rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE)
                    .map_err(|e| e.to_string())?;
            conn.busy_timeout(std::time::Duration::from_secs(5))
                .map_err(|e| e.to_string())?;
            conn.execute_batch("BEGIN IMMEDIATE")
                .map_err(|e| e.to_string())?;
            writers.push(conn);
        }
    }
    // Every store is read as it is at this moment, while saving goes on.
    let mut snapshots = vec![];
    for name in STORES {
        let source = paths.role(name);
        if source.is_file() {
            snapshots.push((*name, read_snapshot(&source)?));
        }
    }
    for name in FILES {
        let source = paths.role(name);
        if source.exists() && !source.is_file() {
            return Err("file role is not a regular file".into());
        }
        if source.is_file() {
            fs::copy(source, temp.0.join(name)).map_err(|e| e.to_string())?;
            private(&temp.0.join(name))?;
        }
    }
    let mut links = vec![];
    if with_files {
        for name in DIRS {
            for source in walk(&data.join(name))? {
                if *name == crate::intake::uploads::INBOX
                    && source.extension().is_some_and(|ext| ext == "part")
                {
                    continue; // The sender has not finished this file.
                }
                let relative = source.strip_prefix(data).map_err(|e| e.to_string())?;
                let dest = temp.0.join(relative);
                hub_store::hubdb::private_dir(dest.parent().unwrap()).map_err(|e| e.to_string())?;
                // A link is instant and outlives a photo deleted meanwhile. Not every folder can have one.
                let link = linked.0.join(links.len().to_string());
                if fs::hard_link(&source, &link).is_ok() {
                    links.push((link, dest));
                } else {
                    copy_private(&source, &dest)?;
                }
            }
        }
    }
    // Sign-in data is small. A save to it would wait for its reader.
    snapshots.sort_by_key(|(name, _)| *name != "passkeys.sqlite");
    let mut snapshots = snapshots.into_iter().peekable();
    while let Some((name, conn)) = snapshots.next_if(|(name, _)| *name == "passkeys.sqlite") {
        copy_store(&conn, &temp.0.join(name))?;
    }
    drop(writers);
    drop(identity_lock);
    drop(_uploads);
    for (name, conn) in snapshots {
        copy_store(&conn, &temp.0.join(name))?;
    }
    drop(_heavy);
    for (link, dest) in links {
        copy_private(&link, &dest)?;
    }
    drop(linked);
    let identity_complete = validate_identity(&temp.0, true)?;
    let mut entries = vec![];
    for file in walk(&temp.0)? {
        entries.push(json!({"name":file.strip_prefix(&temp.0).unwrap().to_string_lossy(),"bytes":file.metadata().map_err(|e|e.to_string())?.len(),"sha256":hash(&file)?}));
    }
    let manifest = json!({"format":1,"session_key_present":temp.0.join("session.key").is_file(),"checkpoint":if identity_complete && with_files && temp.0.join("bank.sqlite").is_file() {"complete"} else if !with_files {"database-only"} else {"legacy-incomplete"},"created_at":crate::now(),"schema":schema(&temp.0.join("hub.sqlite"))?,"files":entries});
    fs::write(temp.0.join("manifest.json"), manifest_bytes(&manifest, MAX_MANIFEST)?)
    .map_err(|e| e.to_string())?;
    private(&temp.0.join("manifest.json"))?;
    let stamp = stamp.map(str::to_string).unwrap_or_else(timestamp);
    if stamp.contains('/') || stamp.contains('\\') || stamp.is_empty() {
        return Err("invalid backup timestamp".into());
    }
    let archive = output.join(format!("moneyhub-{stamp}.tar.gz"));
    let partial = staging.0.join("archive.part");
    if archive.exists() {
        return Err(TAKEN.into());
    }
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&partial)
        .map_err(|e| e.to_string())?;
    private(&partial)?;
    let encoder = GzEncoder::new(file, Compression::default());
    let mut tar = tar::Builder::new(encoder);
    let mut names = entries
        .iter()
        .map(|e| e.s("name").to_string())
        .chain(std::iter::once("manifest.json".into()))
        .collect::<Vec<_>>();
    names.sort();
    for name in names {
        tar.append_path_with_name(temp.0.join(&name), &name)
            .map_err(|e| e.to_string())?;
    }
    tar.into_inner()
        .map_err(|e| e.to_string())?
        .finish()
        .and_then(|file| file.sync_all())
        .map_err(|e| e.to_string())?;
    // Free the snapshot before reading the archive back through the restore checks.
    drop(temp);
    read_checked(&partial, &staging.0)?;
    match fs::hard_link(&partial, &archive) {
        Ok(()) => fs::remove_file(&partial).map_err(|e| e.to_string())?,
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => return Err(TAKEN.into()),
        // USB sticks and many network folders have no hard links.
        Err(_) => fs::rename(&partial, &archive).map_err(|e| e.to_string())?,
    }
    sync_dir(&output)?;
    Ok(
        json!({"file":archive.to_string_lossy(),"bytes":archive.metadata().map_err(|e|e.to_string())?.len(),"files":entries.len(),"schema":manifest.at("schema"),"created_at":manifest.at("created_at"),"checkpoint":manifest.at("checkpoint")}),
    )
}
fn validate_identity(root: &Path, allow_absent_key: bool) -> Result<bool> {
    let hub = snapshot_ro(&root.join("hub.sqlite"))?;
    let installed: bool = hub
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='access_installation')",
            [],
            |r| r.get(0),
        )
        .map_err(|e| e.to_string())?;
    if !installed {
        return Ok(false);
    }
    let binding: Option<String> = hub.query_row("SELECT '1:'||instance_id||':'||household_id||':'||actor_id||':'||membership_id FROM access_installation WHERE singleton=1 AND ready=1", [], |r|r.get(0)).ok();
    let Some(binding) = binding else {
        return Ok(false);
    };
    let key_present = match fs::metadata(root.join("session.key")) {
        Ok(meta) if meta.len() >= 32 => true,
        Ok(_) => return Err("invalid session key length".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && allow_absent_key => false,
        Err(_) => return Err("ready identity is missing session.key".into()),
    };
    let passkeys = snapshot_ro(&root.join("passkeys.sqlite"))?;
    let paired: String = passkeys
        .query_row(
            "SELECT value FROM meta WHERE key='owner_binding'",
            [],
            |r| r.get(0),
        )
        .map_err(|e| e.to_string())?;
    if binding != paired {
        return Err("hub and passkey identity do not match".into());
    }
    let (actor, instance): (String, String) = hub
        .query_row(
            "SELECT actor_id,instance_id FROM access_installation WHERE singleton=1",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map_err(|e| e.to_string())?;
    let ready: bool = passkeys.query_row("SELECT coalesce((SELECT value FROM meta WHERE key='owner_actor')=? AND (SELECT value FROM meta WHERE key='owner_instance')=? AND (SELECT value FROM meta WHERE key='owner_ready')='1',0)", rusqlite::params![actor,instance], |r|r.get(0)).map_err(|e|e.to_string())?;
    if !ready {
        return Err("passkey identity metadata is incomplete or mismatched".into());
    }
    let invalid: i64 = passkeys.query_row("SELECT count(*) FROM passkeys p LEFT JOIN passkey_owners o USING(credential_id) WHERE o.actor_id IS NULL OR o.actor_id!=(SELECT value FROM meta WHERE key='owner_actor') OR o.instance_id!=(SELECT value FROM meta WHERE key='owner_instance')", [], |r|r.get(0)).map_err(|e|e.to_string())?;
    if invalid != 0 {
        return Err("passkey ownership does not match identity".into());
    }
    Ok(key_present)
}
fn validate_stores(root: &Path, manifest: &Value) -> Result<()> {
    for name in STORES {
        let path = root.join(name);
        if path.exists() {
            let db = snapshot_ro(&path)?;
            let ok: String = db
                .query_row("PRAGMA integrity_check", [], |r| r.get(0))
                .map_err(|e| e.to_string())?;
            if ok != "ok" {
                return Err(format!("{name} failed integrity check"));
            }
        }
    }
    if !root.join("hub.sqlite").is_file() {
        return Err("archive has no hub.sqlite".into());
    }
    if schema(&root.join("hub.sqlite"))? != manifest.at("schema").clone() {
        return Err("hub schema does not match manifest".into());
    }
    hub_store::hubdb::status(&root.join("hub.sqlite"))?;
    let key_present = root.join("session.key").is_file();
    if manifest
        .at("session_key_present")
        .as_bool()
        .is_some_and(|expected| expected != key_present)
    {
        return Err("session key presence does not match the manifest".into());
    }
    let allow_absent_key = manifest.at("session_key_present").as_bool() == Some(false)
        && manifest.s("checkpoint") != "complete";
    let complete = validate_identity(root, allow_absent_key)?;
    if manifest.s("checkpoint") == "complete" && (!complete || !root.join("bank.sqlite").is_file())
    {
        return Err("archive lacks complete identity material".into());
    }
    Ok(())
}
fn archive(path: &Path) -> Result<tar::Archive<GzDecoder<File>>> {
    let file = File::open(path).map_err(|e| match e.kind() {
        std::io::ErrorKind::NotFound => format!("there is no file {}", path.display()),
        _ => format!("not a Plainbook backup: {e}"),
    })?;
    Ok(tar::Archive::new(GzDecoder::new(file)))
}
/// The reader's own words can hold raw bytes from the file. A disk error keeps its message.
fn damaged(error: std::io::Error) -> String {
    if error.raw_os_error().is_some() {
        return error.to_string();
    }
    "the backup file is damaged or incomplete. Use another backup.".into()
}
pub fn inspect(path: &Path) -> Result<Value> {
    let mut tar = archive(path)?;
    let mut manifest = None;
    for entry in tar
        .entries()
        .map_err(damaged)?
    {
        let mut entry = entry.map_err(damaged)?;
        if entry.path().map_err(|e| e.to_string())?.as_ref() == Path::new("manifest.json") {
            if manifest.is_some() {
                return Err("the archive repeats manifest.json".into());
            }
            if !entry.header().entry_type().is_file() {
                return Err("manifest is not a regular file".into());
            }
            let mut bytes = vec![];
            if entry.header().size().map_err(|e| e.to_string())? > MAX_MANIFEST {
                return Err("the backup manifest is too large".into());
            }
            entry
                .by_ref()
                .take(MAX_MANIFEST + 1)
                .read_to_end(&mut bytes)
                .map_err(damaged)?;
            if bytes.len() as u64 > MAX_MANIFEST {
                return Err("the backup manifest is too large".into());
            }
            manifest = Some(
                serde_json::from_slice::<Value>(&bytes)
                    .map_err(|e| format!("not a Plainbook backup: {e}"))?,
            );
        }
    }
    let mut manifest = manifest.ok_or("not a Plainbook backup: the archive has no manifest.json")?;
    if manifest.at("format").as_i64() != Some(1) {
        return Err(format!(
            "unsupported backup format {}",
            manifest.at("format")
        ));
    }
    if manifest.get("checkpoint").is_none() {
        manifest["checkpoint"] = json!("legacy-incomplete");
    }
    if !["complete", "database-only", "legacy-incomplete"].contains(&manifest.s("checkpoint")) {
        return Err("unknown checkpoint completeness".into());
    }
    Ok(manifest)
}
fn safe(name: &str) -> bool {
    if name.contains('\\')
        || name
            .split('/')
            .any(|p| p.is_empty() || p == "." || p == "..")
    {
        return false;
    }
    let path = Path::new(name);
    let mut parts = path.components();
    let Some(Component::Normal(root)) = parts.next() else {
        return false;
    };
    let root = root.to_string_lossy();
    let rest = parts.collect::<Vec<_>>();
    if rest.is_empty() {
        return STORES.iter().chain(FILES).any(|r| *r == root);
    }
    DIRS.contains(&root.as_ref()) && rest.iter().all(|p| matches!(p, Component::Normal(_)))
}
fn read_checked(path: &Path, parent: &Path) -> Result<(Temp, Value)> {
    let manifest = inspect(path)?;
    let files = manifest.at("files").as_array().ok_or("manifest files must be an array")?;
    let temp = Temp::new(parent, "moneyhub-restore")?;
    let mut wanted = BTreeMap::new();
    for entry in files {
        let name = entry.s("name");
        if !safe(name) {
            return Err(format!(
                "the archive names a path outside the data dir: {name:?}"
            ));
        }
        if wanted.insert(name.to_string(), entry.clone()).is_some() {
            return Err("the archive repeats a manifest path".into());
        }
    }
    let declared = wanted
        .values()
        .map(|e| e.at("bytes").as_u64().ok_or("invalid manifest size"))
        .try_fold(0u64, |sum, n| n.map(|n| sum.saturating_add(n)))?;
    let free = hub_store::hubdb::free_bytes(&temp.0).ok_or("cannot check free temporary space")?;
    if declared > free {
        return Err(format!(
            "restore needs {} of temporary space. You have {} free.",
            crate::size_text(declared, true), crate::size_text(free, false)
        ));
    }
    let mut seen = BTreeSet::new();
    let mut tar = archive(path)?;
    for entry in tar.entries().map_err(damaged)? {
        let mut entry = entry.map_err(damaged)?;
        let name = entry
            .path()
            .map_err(|e| e.to_string())?
            .to_string_lossy()
            .to_string();
        if name == "manifest.json" {
            continue;
        }
        if !wanted.contains_key(&name) || !safe(&name) {
            return Err("archive has an unlisted or unsafe file".into());
        }
        if !seen.insert(name.clone()) {
            return Err("archive repeats a file".into());
        }
        if !entry.header().entry_type().is_file() {
            return Err(format!("{name} is not a regular file"));
        }
        let size = wanted[&name].at("bytes").as_u64().ok_or("invalid manifest size")?;
        if entry.header().size().map_err(|e| e.to_string())? > size {
            return Err(format!("{name} does not match the manifest (the archive is damaged)"));
        }
        let dest = temp.0.join(&name);
        hub_store::hubdb::private_dir(dest.parent().unwrap()).map_err(|e| e.to_string())?;
        let mut out = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&dest)
            .map_err(|e| e.to_string())?;
        let copied = std::io::copy(&mut entry.by_ref().take(size.saturating_add(1)), &mut out)
            .map_err(damaged)?;
        if copied > size {
            return Err(format!("{name} does not match the manifest (the archive is damaged)"));
        }
    }
    for (name, entry) in &wanted {
        let file = temp.0.join(name);
        if !seen.contains(name) {
            return Err(format!("the archive has no {name}"));
        }
        if hash(&file)? != entry.s("sha256")
            || file.metadata().map_err(|e| e.to_string())?.len()
                != entry.at("bytes").as_u64().ok_or("invalid manifest size")?
        {
            return Err(format!(
                "{name} does not match the manifest (the archive is damaged)"
            ));
        }
    }
    validate_stores(&temp.0, &manifest)?;
    Ok((temp, manifest))
}

#[derive(Clone, Copy, PartialEq)]
pub enum RestoredAccess {
    Preserve,
    Reset,
}

// Work only on verified, private snapshots. No original store is moved until
// both databases are ready, so the journal cannot install a live credential first.
fn reset_access(root: &Path) -> Result<()> {
    let stamp = crate::now();
    for name in ["hub.sqlite", "passkeys.sqlite"] {
        let path = root.join(name);
        if name == "passkeys.sqlite" && !path.try_exists().map_err(|e| e.to_string())? {
            continue;
        }
        let mut db = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE)
            .map_err(|e| e.to_string())?;
        // The installer copies the main database. Keep no changes in a separate WAL.
        db.pragma_update(None, "journal_mode", "DELETE").map_err(|e| e.to_string())?;
        let tx = db.transaction().map_err(|e| e.to_string())?;
        if name == "passkeys.sqlite" {
            tx.execute("UPDATE passkeys SET revoked_at=? WHERE revoked_at IS NULL", [&stamp])
                .map_err(|e| e.to_string())?;
        } else {
            // Archives from before these features have only some of the tables.
            let now: &[&dyn rusqlite::ToSql] = &[&stamp];
            let none: &[&dyn rusqlite::ToSql] = &[];
            for (table, sql, args) in [
                ("settings", "DELETE FROM settings WHERE key IN ('auth.app_password','auth.credential','auth.device_epoch')", none),
                ("access_sessions", "UPDATE access_sessions SET revoked_at=unixepoch() WHERE revoked_at IS NULL", none),
                ("agent_tokens", "UPDATE agent_tokens SET revoked_at=? WHERE coalesce(revoked_at,'')=''", now),
                ("device_tokens", "UPDATE device_tokens SET revoked_at=? WHERE coalesce(revoked_at,'')=''", now),
                ("push_subscriptions", "DELETE FROM push_subscriptions", none),
            ] {
                let exists: bool = tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)",
                    [table], |r| r.get(0),
                ).map_err(|e| e.to_string())?;
                if exists {
                    tx.execute(sql, args).map_err(|e| e.to_string())?;
                }
            }
        }
        tx.commit().map_err(|e| e.to_string())?;
    }
    let key = root.join("session.key");
    if key.try_exists().map_err(|e| e.to_string())? {
        let mut bytes = [0; 32];
        getrandom::fill(&mut bytes).map_err(|_| "random source unavailable")?;
        fs::write(key, bytes).map_err(|e| e.to_string())?;
    }
    Ok(())
}

pub fn restore(path: &Path, data: &Path, force: bool, dry: bool) -> Result<Value> {
    restore_paths(path, &Paths::local(data), force, dry, RestoredAccess::Preserve)
}
pub fn restore_paths(
    path: &Path, paths: &Paths, force: bool, dry: bool, access: RestoredAccess,
) -> Result<Value> {
    paths.validate()?;
    let data = &paths.data;
    let parent = std::env::temp_dir().canonicalize().map_err(|e| e.to_string())?;
    if DIRS.iter().any(|name| parent.starts_with(paths.role(name))) {
        return Err("the temporary directory overlaps files that restore replaces".into());
    }
    let (temp, manifest) = read_checked(path, &parent)?;
    if access == RestoredAccess::Reset {
        reset_access(&temp.0)?;
        validate_stores(&temp.0, &manifest)?;
    }
    let files = manifest
        .at("files")
        .as_array()
        .ok_or("manifest files must be an array")?;
    let mut roles = paths.roles();
    if manifest.s("checkpoint") == "database-only" {
        // The backup never held these, so the ones here stay. Waiting uploads still belong to the old databases.
        roles.retain(|role| !KEPT_DIRS.contains(&role.as_str()));
    }
    if access == RestoredAccess::Reset {
        // Never import a setup code. Retire the destination's code with its old stores.
        if [paths.bank.as_path(), paths.statements.as_path()].contains(&data.join(SETUP_CODE).as_path()) {
            return Err("a configured file overlaps the setup code".into());
        }
        roles.push(SETUP_CODE.into());
    }
    let destination = |role: &str| paths.destination(role);
    let check_space = || -> Result<()> {
        let mut copies = CopySpace::default();
        for role in &roles {
            let dest = destination(role);
            no_links(&dest)?;
            copies.add(&temp.0.join(role), dest.parent().ok_or("destination has no parent")?)?;
            copies.add(&dest, data)?;
        }
        Ok(())
    };
    if dry {
        check_space()?;
        return Ok(
            json!({"ok":true,"files":files.len(),"schema":manifest.at("schema"),"checkpoint":manifest.at("checkpoint"),"dry_run":true}),
        );
    }
    hub_store::hubdb::private_dir(data).map_err(|e| e.to_string())?;
    if let Some(note) = recover(paths)? {
        println!("{note}");
    }
    let _offline = hub_store::heavylock::hold_file(&data.join("running.lock"), false)
        .map_err(|_| "stop the running app before restore")?;
    let _heavy = hub_store::heavylock::hold(data, false)
        .map_err(|_| "stop background jobs before restore")?;
    let _uploads = hub_store::heavylock::hold_file(&data.join("uploads.lock"), false)
        .map_err(|_| "stop uploads before restore")?;
    let _migration = hub_store::heavylock::hold_file(&data.join("hub.sqlite.lock"), false)
        .map_err(|_| "stop migrations before restore")?;
    let _identity = hub_store::heavylock::hold_file(&data.join("identity.lock"), false)
        .map_err(|_| "stop identity writers before restore")?;
    hub_store::heavylock::refuse_unfinished_restore(data).map_err(|e| e.to_string())?;
    let mut present = vec![];
    for role in &roles {
        let dest = destination(role);
        no_links(&dest)?;
        if dest.exists() {
            present.push(role.clone());
        }
    }
    if !present.is_empty() && !force {
        return Err(format!(
            "a configured destination already holds {}; stop every app and job, then pass --force",
            present.join(", ")
        ));
    }
    let token = crate::random_token("")?;
    check_space()?;
    let mut staged = Staged(vec![]);
    let aside = data.join(format!("pre-restore-{}-{token}", timestamp()));
    hub_store::hubdb::private_dir(&aside).map_err(|e| e.to_string())?;
    let mut moves = vec![];
    for role in &roles {
        let dest = destination(role);
        let incoming = temp.0.join(role);
        if !dest.exists() && !incoming.exists() {
            continue;
        }
        let parent = dest.parent().ok_or("destination has no parent")?;
        if !parent.is_dir() {
            hub_store::hubdb::private_dir(parent).map_err(|e| e.to_string())?;
        }
        let (new, old) = staged_names(parent, &token, role);
        if incoming.exists() {
            staged.0.push(new.clone());
            copy_role(&incoming, &new)?;
        }
        if dest.exists() {
            copy_role(&dest, &aside.join(role))?;
        }
        moves.push(json!({"role":role,"dest":dest,"new":new,"old":old,"had_old":dest.exists(),"has_new":incoming.exists()}));
    }
    let current_valid = (|| -> Result<()> {
        for name in STORES {
            let old = aside.join(name);
            if old.exists() {
                // A write that was cut off is undone in the copy. The original stays as it is until the swap.
                hub_store::source::mend(&old);
                let db = Connection::open_with_flags(&old, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
                    .map_err(|e| e.to_string())?;
                let integrity: String = db
                    .query_row("PRAGMA integrity_check", [], |r| r.get(0))
                    .map_err(|e| e.to_string())?;
                if integrity != "ok" {
                    return Err("pre-restore generation failed integrity check; originals retained".into());
                }
            }
        }
        if aside.join("hub.sqlite").exists() {
            validate_identity(&aside, true)?;
        }
        Ok(())
    })();
    if let Err(error) = current_valid {
        return Err(format!("current generation could not be verified ({error}); originals retained, unverified copy at {}. Stop all apps and jobs, then restore using new empty data, bank and statements destinations in the explicit configuration. Keep the damaged originals and every sidecar until the recovered installation is verified.", aside.display()));
    }
    let journal = data.join(JOURNAL);
    // The swap must not reach the disk before the copies it puts in place.
    unsafe { libc::sync() };
    let recovery = json!({"format":1,"state":"installing","generation":aside,"moves":moves,"recovery":"Start Plainbook, or run the restore again: either one finishes this by itself. By hand, with every app and job stopped: in state installing, for every move whose old exists, remove dest and rename old to dest; where had_old is false and new is gone, remove dest. In state committed, keep every dest and remove what is left of old. Remove this journal last. generation keeps a full copy of the files from before the restore."});

    write_journal(&journal, &recovery)?;
    let mut moved = vec![];
    let mut installed = vec![];
    let result: Result<()> = (|| {
        for row in &moves {
            let dest = Path::new(row.s("dest"));
            if row.at("had_old").as_bool() == Some(true) {
                fs::rename(dest, row.s("old")).map_err(|e| e.to_string())?;
                moved.push(row);
            }
            if row.at("has_new").as_bool() == Some(true) {
                fs::rename(row.s("new"), dest).map_err(|e| e.to_string())?;
                installed.push(row);
            }
        }
        Ok(())
    })();
    if let Err(error) = result {
        let mut errors = vec![];
        for row in installed.iter().rev() {
            if let Err(e) = remove_role(Path::new(row.s("dest"))) {
                errors.push(e);
            }
        }
        for row in moved.iter().rev() {
            if let Err(e) = fs::rename(row.s("old"), row.s("dest")) {
                errors.push(e.to_string());
            }
        }
        if errors.is_empty() {
            for row in &moves {
                let _ = remove_role(Path::new(row.s("new")));
            }
            fs::remove_file(&journal).map_err(|e| e.to_string())?;
        }
        return Err(format!(
            "restore failed: {error}; rollback errors: {errors:?}; retained generation {}",
            aside.display()
        ));
    }
    let mut committed = recovery;
    committed["state"] = json!("committed");
    write_journal(&journal, &committed)?;
    for row in &moves {
        remove_role(Path::new(row.s("old")))?;
    }
    fs::remove_file(&journal).map_err(|e| e.to_string())?;
    if present.is_empty() {
        fs::remove_dir(&aside).map_err(|e| e.to_string())?;
    }
    Ok(
        json!({"ok":true,"files":files.len(),"schema":manifest.at("schema"),"checkpoint":manifest.at("checkpoint"),"moved_aside":if present.is_empty(){None}else{Some(aside)}}),
    )
}
fn write_journal(path: &Path, value: &Value) -> Result<()> {
    use std::io::Write;
    let pending = path.with_extension("json.pending");
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&pending)
        .map_err(|e| e.to_string())?;
    file.write_all(&serde_json::to_vec_pretty(value).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    file.sync_all().map_err(|e| e.to_string())?;
    fs::rename(&pending, path).map_err(|e| e.to_string())?;
    sync_dir(path.parent().unwrap())
}
fn sync_dir(dir: &Path) -> Result<()> {
    if !dir.is_dir() {
        return Ok(());
    }
    File::open(dir).and_then(|f| f.sync_all()).map_err(|e| e.to_string())
}
fn staged_names(parent: &Path, token: &str, role: &str) -> (PathBuf, PathBuf) {
    let name = |kind: &str| parent.join(format!(".restore-{token}-{role}-{kind}"));
    (name("new"), name("old"))
}
fn there(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}

struct Move {
    dest: PathBuf,
    new: PathBuf,
    old: PathBuf,
    had_old: bool,
    has_new: bool,
}

/// The moves a journal lists, or `None` when it does not describe exactly these paths.
fn journal_moves(journal: &Value, paths: &Paths) -> Option<Vec<Move>> {
    let known: Vec<_> = paths.roles().into_iter().chain([SETUP_CODE.to_string()]).collect();
    if journal.at("format").as_i64() != Some(1) {
        return None;
    }
    let rows = journal.at("moves").as_array()?;
    let mut moves = vec![];
    for row in rows {
        let role = row.s("role");
        let dest = known.iter().any(|r| r == role).then(|| paths.destination(role))?;
        let parent = dest.parent()?;
        let new = PathBuf::from(row.s("new"));
        let token = new.file_name()?.to_str()?.strip_prefix(".restore-")?.strip_suffix(&format!("-{role}-new"))?;
        let (want_new, want_old) = staged_names(parent, token, role);
        if token.is_empty() || Path::new(row.s("dest")) != dest || new != want_new || Path::new(row.s("old")) != want_old {
            return None;
        }
        moves.push(Move { dest, new, old: want_old, had_old: row.at("had_old").as_bool()?, has_new: row.at("has_new").as_bool()? });
    }
    (!moves.is_empty()).then_some(moves)
}

/// Copies a stopped restore made next to the files it was about to replace. Nothing else uses these names.
fn orphans(paths: &Paths) -> Vec<PathBuf> {
    let roles = paths.roles();
    paths
        .folders()
        .iter()
        .filter_map(|folder| fs::read_dir(folder).ok())
        .flatten()
        .filter_map(|entry| Some(entry.ok()?.path()))
        .filter(|path| {
            path.file_name().and_then(|n| n.to_str()).and_then(|n| n.strip_prefix(".restore-")).is_some_and(|rest| {
                roles.iter().any(|role| rest.strip_suffix(&format!("-{role}-new")).is_some_and(|token| !token.is_empty()))
            })
        })
        .collect()
}

/// Temporary folders from a backup or restore that was stopped at least `age` ago.
fn sweep(dir: &Path, prefix: &str, age: std::time::Duration) {
    for entry in fs::read_dir(dir).into_iter().flatten().flatten() {
        let old = entry.metadata().is_ok_and(|m| {
            m.is_dir() && (age.is_zero() || m.modified().is_ok_and(|t| t.elapsed().is_ok_and(|e| e > age)))
        });
        if old && entry.file_name().to_string_lossy().starts_with(prefix) {
            let _ = fs::remove_dir_all(entry.path());
        }
    }
}

/// Settle a restore that was stopped partway, before anything opens the data. One that was still swapping
/// files is undone, one that had swapped them all is finished. Returns what happened, for the owner.
pub fn recover(paths: &Paths) -> Result<Option<String>> {
    let data = &paths.data;
    let journal = data.join(JOURNAL);
    let pending = journal.with_extension("json.pending");
    let waiting = || there(&journal) || there(&pending);
    if !waiting() && orphans(paths).is_empty() {
        sweep(data, ".moneyhub-restore-", DAY);
        return Ok(None);
    }
    // A running restore holds this lock until it ends.
    let _offline = match hub_store::heavylock::hold_file(&data.join("running.lock"), false) {
        Ok(held) => held,
        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock && waiting() => {
            return Err("unfinished restore: another Plainbook program is using this data. If a restore is running, wait for it. If not, stop Plainbook and start it again.".into());
        }
        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return Ok(None),
        Err(e) => return Err(e.to_string()),
    };
    if !there(&journal) {
        let staged = orphans(paths);
        if staged.is_empty() && !there(&pending) {
            return Ok(None);
        }
        // A journal that is not one of ours needs a person.
        if there(&pending) && staged.is_empty() {
            return Err(unreadable(&pending));
        }
        for path in staged {
            remove_role(&path)?;
        }
        if there(&pending) {
            fs::remove_file(&pending).map_err(|e| e.to_string())?;
        }
        return Ok(Some("Plainbook: a restore was stopped before it changed anything. Your data is as it was. To use the backup, run the restore again.".into()));
    }
    let state = fs::read(&journal).ok().and_then(|raw| serde_json::from_slice::<Value>(&raw).ok()).unwrap_or(Value::Null);
    let moves = journal_moves(&state, paths).ok_or_else(|| unreadable(&journal))?;
    for row in &moves {
        for path in [&row.dest, &row.new, &row.old] {
            no_links(path)?;
        }
    }
    let committed = match state.s("state") {
        "committed" => true,
        "installing" => false,
        _ => return Err(unreadable(&journal)),
    };
    // Each step can be repeated, so being stopped here again is safe too.
    for row in &moves {
        if committed {
            remove_role(&row.old)?;
        } else if there(&row.old) {
            remove_role(&row.dest)?;
            fs::rename(&row.old, &row.dest).map_err(|e| e.to_string())?;
        } else if !row.had_old && row.has_new && !there(&row.new) {
            remove_role(&row.dest)?;
        }
    }
    for folder in paths.folders() {
        sync_dir(&folder)?;
    }
    for row in &moves {
        remove_role(&row.new)?;
    }
    if there(&pending) {
        fs::remove_file(&pending).map_err(|e| e.to_string())?;
    }
    fs::remove_file(&journal).map_err(|e| e.to_string())?;
    let aside = Path::new(state.s("generation"));
    if aside.parent() == Some(data.as_path()) {
        let _ = fs::remove_dir(aside); // Only when it is empty: there was nothing to keep.
    }
    Ok(Some(if committed {
        "Plainbook: a restore was stopped while it cleaned up. The restored data is in place.".into()
    } else {
        "Plainbook: a restore was stopped partway, so your data from before it was put back. To use the backup, run the restore again.".into()
    }))
}
fn unreadable(journal: &Path) -> String {
    format!("unfinished restore: {} does not match this data folder. Nothing was changed. See \"If a restore is interrupted\" in docs/install.md.", journal.display())
}

/// This program's version, as `plainbook --version` prints it.
pub fn program() -> &'static str {
    include_str!("../../server/Cargo.toml")
        .lines()
        .find_map(|line| line.strip_prefix("version = \"")?.strip_suffix('"'))
        .expect("the server crate has a version")
}

/// Which program last opened the app's database. Older programs do not write it.
const OPENED_BY: &str = "app.version";
/// Holds the process ID while a program saves and upgrades the data. install.sh waits for it.
const UPGRADING: &str = "upgrading";
/// The copy made for an upgrade that has not finished yet.
const UPGRADE: &str = "upgrade.json";
const UPGRADE_COPIES: usize = 3;

struct Marker(PathBuf);
impl Drop for Marker {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

/// Open the app's database. When another version of the program used it last, back the databases up
/// before anything changes them, so the owner can go back to that program.
pub fn open_hub(cfg: &hub_store::config::Config) -> Result<Connection> {
    let db = cfg.hub_db();
    let explain = |e: std::io::Error| hub_store::hubdb::explain(&cfg.data_dir, &e.to_string());
    hub_store::heavylock::refuse_unfinished_restore(&cfg.data_dir).map_err(|e| e.to_string())?;
    hub_store::hubdb::private_dir(&cfg.data_dir).map_err(explain)?;
    let held = hub_store::heavylock::hold_file(&db.with_file_name("hub.sqlite.lock"), true).map_err(explain)?;
    Ok(upgrade(cfg, None, false, false, &held)?.0)
}

/// Bring the app's database to this program's version, or only to `target`. Returns the copy it saved first, if any.
pub fn upgrade(
    cfg: &hub_store::config::Config, target: Option<i64>, baseline: bool, with_files: bool, held: &hub_store::heavylock::Held,
) -> Result<(Connection, Option<PathBuf>)> {
    let db = cfg.hub_db();
    let (have, opened_by) = if db.is_file() { hub_store::hubdb::version(&db, OPENED_BY)? } else { (0, None) };
    let head = *hub_store::hubdb::SCHEMA.end();
    let same = opened_by.as_deref() == Some(program());
    let mut saved = None;
    let mut _marker = None;
    if have > 0 && (have < head || have == head && !same) {
        let marker = cfg.data_dir.join(UPGRADING);
        fs::write(&marker, format!("{}\n", std::process::id())).map_err(|e| hub_store::hubdb::explain(&cfg.data_dir, &e.to_string()))?;
        _marker = Some(Marker(marker));
        let copy = before_upgrade(cfg, have, with_files, held).map_err(|e| {
            format!("Plainbook did not upgrade your data, because it could not save a copy first ({e}). Your data is unchanged. Fix that and start Plainbook again.")
        })?;
        eprintln!("Plainbook: saved a copy of your databases before the upgrade: {}", copy.display());
        saved = Some(copy);
    } else if same {
        // Left by a program that was stopped just after it finished the upgrade.
        for name in [UPGRADING, UPGRADE] {
            let _ = fs::remove_file(cfg.data_dir.join(name));
        }
    }
    let hub = hub_store::hubdb::migrate_locked(&db, target, baseline, held)?;
    if !same && target.is_none_or(|stop| stop >= head) {
        hub_store::hubdb::set_setting(&hub, OPENED_BY, program()).map_err(|e| hub_store::hubdb::explain(&db, &e.to_string()))?;
    }
    if saved.is_some() && target.is_none_or(|stop| stop >= head) {
        let _ = fs::remove_file(cfg.data_dir.join(UPGRADE));
    }
    Ok((hub, saved))
}

/// Size and time of every store, to tell whether another program wrote to one.
fn store_marks(paths: &Paths) -> Value {
    use std::os::unix::fs::MetadataExt;
    let mark = |path: PathBuf| fs::metadata(path).ok().filter(|m| m.len() > 0).map(|m| json!([m.len(), m.mtime(), m.mtime_nsec()]));
    json!(STORES.iter().flat_map(|name| ["", "-wal"].map(|end| mark(paths.destination(&format!("{name}{end}"))))).collect::<Vec<_>>())
}

fn before_upgrade(cfg: &hub_store::config::Config, have: i64, with_files: bool, held: &hub_store::heavylock::Held) -> Result<PathBuf> {
    let paths = Paths::configured(cfg);
    let backups = cfg.data_dir.join("backups");
    let record = cfg.data_dir.join(UPGRADE);
    // An upgrade that failed starts again with every restart. Its first copy is still the right one, unless
    // the owner went back to the older program and used it. That program refuses data past its own version.
    if let Some(last) = views::json::read_state(&record) {
        let copy = PathBuf::from(last.s("copy"));
        let from = last.at("from").as_i64();
        if last.s("to") == program()
            && copy.exists()
            && (from.is_some_and(|from| from < have) || from == Some(have) && *last.at("stores") == store_marks(&paths))
        {
            return Ok(copy);
        }
    }
    // The daily clean-up leaves this name alone.
    let stamp = || format!("before-v{}-{}", program(), timestamp());
    let mut tries = 0;
    let made = loop {
        // An upgrade changes only the databases, and a restore of this backup leaves the photos in place.
        match create_paths(&paths, Some(&backups), with_files, Some(&stamp()), Some(held)) {
            // Another service may still be finishing a job. Or a try that was stopped made a copy this same second.
            Err(e) if (e == BUSY || e == TAKEN) && tries < 20 => tries += 1,
            made => break made.map(|made| PathBuf::from(made.s("file"))),
        }
        std::thread::sleep(std::time::Duration::from_millis(500));
    };
    // A full backup refuses some folders that work otherwise, such as linked ones. Those must not block an update.
    let copy = made.or_else(|error| copy_folder(&paths, &backups, &stamp).map_err(|_| error))?;
    crate::link_job::write_json(&record, &json!({"to":program(),"from":have,"copy":copy,"stores":store_marks(&paths)}))?;
    drop_old_copies(&backups, &copy);
    Ok(copy)
}
/// Plain copies of the databases. The folder gets its name only when it is complete.
fn copy_folder(paths: &Paths, backups: &Path, stamp: &dyn Fn() -> String) -> Result<PathBuf> {
    hub_store::hubdb::private_dir(backups).map_err(|e| e.to_string())?;
    sweep(backups, ".backup-", std::time::Duration::ZERO);
    let part = Temp::new(backups, "backup")?;
    for name in STORES {
        let source = paths.role(name);
        if source.is_file() {
            copy_store(&read_snapshot(&source)?, &part.0.join(name))?;
        }
    }
    let name = || backups.join(format!("moneyhub-{}", stamp()));
    let mut copy = name();
    while there(&copy) {
        std::thread::sleep(std::time::Duration::from_millis(250));
        copy = name();
    }
    fs::rename(&part.0, &copy).map_err(|e| e.to_string())?;
    sync_dir(backups)?;
    Ok(copy)
}
/// Keep the newest few copies made before upgrades, and always the one just made.
fn drop_old_copies(backups: &Path, made: &Path) {
    let mut copies = fs::read_dir(backups)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|entry| {
            let name = entry.file_name().into_string().ok()?;
            let stamp = name.strip_prefix("moneyhub-before-v")?.trim_end_matches(".tar.gz").rsplit_once('-')?.1.to_string();
            NaiveDateTime::parse_from_str(&stamp, "%Y%m%dT%H%M%SZ").ok()?;
            (entry.path() != made).then(|| (stamp, entry.path()))
        })
        .collect::<Vec<_>>();
    copies.sort();
    copies.reverse();
    for (_, path) in copies.iter().skip(UPGRADE_COPIES - 1) {
        let _ = remove_role(path);
    }
}
/// A connection that keeps reading the store as it is now. In WAL mode nobody waits for it.
fn read_snapshot(source: &Path) -> Result<Connection> {
    let conn = Connection::open_with_flags(source, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).map_err(|e| e.to_string())?;
    conn.busy_timeout(std::time::Duration::from_secs(5)).map_err(|e| e.to_string())?;
    conn.execute_batch("BEGIN; SELECT count(*) FROM sqlite_master").map_err(|e| e.to_string())?;
    Ok(conn)
}
/// Copy the whole store in one go. A pause would only make whoever waits for it wait longer.
fn copy_store(conn: &Connection, dest: &Path) -> Result<()> {
    let mut out = Connection::open(dest).map_err(|e| e.to_string())?;
    let done = rusqlite::backup::Backup::new(conn, &mut out).and_then(|copy| copy.step(-1)).map_err(|e| e.to_string())?;
    if !matches!(done, rusqlite::backup::StepResult::Done) {
        return Err("a database was busy; try again".into());
    }
    drop(out);
    private(dest)
}
fn copy_private(source: &Path, dest: &Path) -> Result<()> {
    fs::copy(source, dest).map_err(|e| e.to_string())?;
    private(dest)
}
struct Staged(Vec<PathBuf>);
impl Drop for Staged {
    fn drop(&mut self) {
        for path in &self.0 {
            let _ = remove_role(path);
        }
    }
}
fn remove_role(path: &Path) -> Result<()> {
    if path.is_dir() {
        fs::remove_dir_all(path).map_err(|e| e.to_string())
    } else if path.exists() {
        fs::remove_file(path).map_err(|e| e.to_string())
    } else {
        Ok(())
    }
}
fn copy_role(source: &Path, dest: &Path) -> Result<()> {
    no_links(source)?;
    if source.is_dir() {
        hub_store::hubdb::private_dir(dest).map_err(|e| e.to_string())?;
        for file in walk(source)? {
            let target = dest.join(file.strip_prefix(source).map_err(|e| e.to_string())?);
            hub_store::hubdb::private_dir(target.parent().unwrap()).map_err(|e| e.to_string())?;
            fs::copy(&file, &target).map_err(|e| e.to_string())?;
            private(&target)?;
        }
    } else {
        fs::copy(source, dest).map_err(|e| e.to_string())?;
        private(dest)?;
    }
    Ok(())
}
fn archive_time(path: &Path) -> Option<NaiveDateTime> {
    let name = path.file_name()?.to_str()?;
    let stamp = name.strip_prefix("moneyhub-")?.strip_suffix(".tar.gz")?;
    if !regex::Regex::new(r"\A[0-9]{8}T[0-9]{6}Z\z")
        .unwrap()
        .is_match(stamp)
    {
        return None;
    }
    NaiveDateTime::parse_from_str(stamp, "%Y%m%dT%H%M%SZ")
        .ok()
        .filter(|d| d.year() >= 1)
}
/// When a backup's date was found to be wrong, or `None` for a right one. A clock that was ahead dates backups
/// in the future. The file's own time is then set to now, so it stays known as one of those after that date has passed.
fn misdated(path: &Path, date: &NaiveDateTime, now: i64) -> Option<i64> {
    const DAY_S: i64 = 86400;
    let date = date.and_utc().timestamp();
    let file = File::open(path).ok()?;
    let at = file.metadata().ok()?.modified().ok()?;
    let at = at.duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64);
    if date > now + DAY_S {
        if at > now {
            let _ = file.set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(now.max(0) as u64));
        }
        return Some(at.min(now));
    }
    (date > at + DAY_S).then_some(at)
}
/// The newest backup, the last one of each of the newest `daily` days, and of each of the newest `weekly` weeks.
fn newest(entries: &[(NaiveDateTime, PathBuf)], daily: usize, weekly: usize) -> BTreeSet<PathBuf> {
    let days = entries.iter().map(|(d, _)| d.date()).collect::<BTreeSet<_>>();
    let weeks = entries.iter().map(|(d, _)| d.iso_week()).collect::<BTreeSet<_>>();
    let last = |same: &dyn Fn(&NaiveDateTime) -> bool| entries.iter().rev().find(|(d, _)| same(d)).map(|(_, p)| p.clone());
    entries
        .last()
        .map(|(_, p)| p.clone())
        .into_iter()
        .chain(days.iter().rev().take(daily).filter_map(|day| last(&|d| d.date() == *day)))
        .chain(weeks.iter().rev().take(weekly).filter_map(|week| last(&|d| d.iso_week() == *week)))
        .collect()
}
pub fn prune(dir: &Path, daily: usize, weekly: usize) -> Result<Value> {
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64);
    prune_at(dir, daily, weekly, now)
}
fn prune_at(dir: &Path, daily: usize, weekly: usize, now: i64) -> Result<Value> {
    let mut entries = if dir.is_dir() {
        fs::read_dir(dir)
            .map_err(|e| e.to_string())?
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| p.is_file())
            .filter_map(|p| archive_time(&p).map(|d| (d, p)))
            .collect::<Vec<_>>()
    } else {
        vec![]
    };
    entries.sort();
    let (mut real, mut ahead) = (vec![], vec![]);
    for (date, path) in &entries {
        match misdated(path, date, now) {
            Some(found) => ahead.push((found, (*date, path.clone()))),
            None => real.push((*date, path.clone())),
        }
    }
    // Wrong dates never compete with right ones. Those backups go once a full set of daily ones is newer.
    ahead.retain(|(found, _)| {
        real.iter().filter(|(d, _)| d.and_utc().timestamp() >= *found).map(|(d, _)| d.date()).collect::<BTreeSet<_>>().len() < daily
    });
    let ahead = ahead.into_iter().map(|(_, entry)| entry).collect::<Vec<_>>();
    // A date that has passed may be right after all: a clock that was behind makes right ones look wrong.
    let past = entries.iter().filter(|(d, _)| d.and_utc().timestamp() <= now).cloned().collect::<Vec<_>>();
    let keep = [&real, &ahead, &past].into_iter().flat_map(|e| newest(e, daily, weekly)).collect::<BTreeSet<_>>();
    let mut removed = vec![];
    for (_, path) in entries {
        if !keep.contains(&path) {
            fs::remove_file(&path).map_err(|e| e.to_string())?;
            removed.push(path.to_string_lossy().to_string());
        }
    }
    removed.sort();
    let kept = keep.iter().filter_map(|p| Some(p.file_name()?.to_string_lossy().to_string())).collect::<Vec<_>>();
    Ok(json!({"kept":kept,"removed":removed}))
}

#[test]
fn a_clock_that_was_ahead_never_costs_a_new_backup() {
    let temp = Temp::new(&std::env::temp_dir(), "prune-test").unwrap();
    let epoch = std::time::UNIX_EPOCH;
    let add = |at: i64| {
        let name = chrono::DateTime::from_timestamp(at, 0).unwrap().format("moneyhub-%Y%m%dT%H%M%SZ.tar.gz").to_string();
        let path = temp.0.join(name);
        File::create(&path).unwrap().set_modified(epoch + std::time::Duration::from_secs(at as u64)).unwrap();
        path
    };
    let day = |n: i64| 1_900_000_000 + n * 86400;
    // 40 backups made with the clock ahead. Then the clock is right again.
    (5..45).for_each(|n| drop(add(day(n))));
    let mut made = vec![];
    for n in 0..80 {
        // An hour earlier in the day than the one with the wrong date.
        made.push(add(day(n) - 3600));
        prune_at(&temp.0, 7, 4, day(n) - 3590).unwrap();
        for new in made.iter().rev().take(7) {
            assert!(new.exists(), "day {n} lost {}", new.display());
        }
    }
    let left = fs::read_dir(&temp.0).unwrap().count();
    assert!(left <= 11, "the ones with a wrong date go in the end: {left}");
}

#[test]
fn one_backup_by_a_clock_that_was_behind_costs_no_older_ones() {
    let temp = Temp::new(&std::env::temp_dir(), "prune-behind").unwrap();
    let day = |n: i64| 1_900_000_000 + n * 86400;
    let add = |at: i64| {
        let name = chrono::DateTime::from_timestamp(at, 0).unwrap().format("moneyhub-%Y%m%dT%H%M%SZ.tar.gz").to_string();
        let path = temp.0.join(name);
        File::create(&path).unwrap().set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(at as u64)).unwrap();
        path
    };
    let old = (0..7).chain([-10]).map(|n| add(day(n))).collect::<Vec<_>>();
    add(3600);
    prune_at(&temp.0, 7, 4, 3600).unwrap();
    assert!(old.iter().all(|p| p.exists()));
    for n in 7..14 {
        add(day(n));
        prune_at(&temp.0, 7, 4, day(n)).unwrap();
    }
    assert!(old[7].exists() && old[..7].iter().any(|p| p.exists()), "the weekly one went");
}
