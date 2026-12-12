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
const DIRS: &[&str] = &["receipts", "receipts-inbox", "intake", "logos", crate::intake::uploads::INBOX];
const MAX_MANIFEST: u64 = 16 * 1024 * 1024;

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

fn free_bytes(dir: &Path) -> Option<u64> {
    use std::os::unix::ffi::OsStrExt;
    let path = std::ffi::CString::new(dir.as_os_str().as_bytes()).ok()?;
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    (unsafe { libc::statvfs(path.as_ptr(), &mut stat) } == 0)
        .then(|| stat.f_bavail as u64 * stat.f_frsize as u64)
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
        let free = free_bytes(disk).ok_or("cannot check free space for restore")?;
        if *need > free {
            return Err(format!("restore needs {need} bytes for new and previous files on {}. You have {free} bytes free.", disk.display()));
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
    assert!(message.contains(&format!("needs {} bytes", u64::MAX)));
    assert!(message.contains("bytes free"));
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
            for suffix in ["-wal", "-shm", "-journal"] {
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
        .map_err(|_| "background job active; retry checkpoint after it finishes")?;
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
    let staging = Temp::new(&output, "backup")?;
    let temp = Temp::new(&staging.0, "snapshot")?;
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
    for name in STORES {
        let source = paths.role(name);
        if source.is_file() {
            let conn = hub_store::source::connect_ro(&source).map_err(|e| e.to_string())?;
            conn.busy_timeout(std::time::Duration::from_secs(5))
                .map_err(|e| e.to_string())?;
            let mut dest = Connection::open(temp.0.join(name)).map_err(|e| e.to_string())?;
            rusqlite::backup::Backup::new(&conn, &mut dest)
                .map_err(|e| e.to_string())?
                .run_to_completion(100, std::time::Duration::from_millis(250), None)
                .map_err(|e| e.to_string())?;
            private(&temp.0.join(name))?;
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
                fs::copy(source, &dest).map_err(|e| e.to_string())?;
                private(&dest)?;
            }
        }
    }
    let identity_complete = validate_identity(&temp.0, true)?;
    drop(writers);
    drop(identity_lock);
    drop(_uploads);
    drop(_heavy);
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
        return Err("backup already exists".into());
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
    fs::hard_link(&partial, &archive).map_err(|e| e.to_string())?;
    fs::remove_file(&partial).map_err(|e| e.to_string())?;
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
    let file = File::open(path).map_err(|e| format!("not a Plainbook backup: {e}"))?;
    Ok(tar::Archive::new(GzDecoder::new(file)))
}
pub fn inspect(path: &Path) -> Result<Value> {
    let mut tar = archive(path)?;
    let mut manifest = None;
    for entry in tar
        .entries()
        .map_err(|e| format!("not a Plainbook backup: {e}"))?
    {
        let mut entry = entry.map_err(|e| e.to_string())?;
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
                .map_err(|e| e.to_string())?;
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
    let free = free_bytes(&temp.0).ok_or("cannot check free temporary space")?;
    if declared > free {
        return Err(format!(
            "restore needs {declared} bytes of temporary space. You have {free} bytes free."
        ));
    }
    let mut seen = BTreeSet::new();
    let mut tar = archive(path)?;
    for entry in tar.entries().map_err(|e| e.to_string())? {
        let mut entry = entry.map_err(|e| e.to_string())?;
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
            .map_err(|e| e.to_string())?;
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
    let mut roles = vec![];
    for name in STORES {
        for suffix in ["-wal", "-shm", "-journal"] {
            roles.push(format!("{name}{suffix}"));
        }
    }
    roles.extend(STORES.iter().chain(FILES).chain(DIRS).map(|name| name.to_string()));
    if access == RestoredAccess::Reset {
        // Never import a setup code. Retire the destination's code with its old stores.
        if [paths.bank.as_path(), paths.statements.as_path()].contains(&data.join("setup-code.json").as_path()) {
            return Err("a configured file overlaps the setup code".into());
        }
        roles.push("setup-code.json".into());
    }
    let destination = |role: &str| -> PathBuf {
        for name in STORES {
            if let Some(suffix) = role.strip_prefix(name) {
                if ["-wal", "-shm", "-journal"].contains(&suffix) {
                    return PathBuf::from(format!("{}{suffix}", paths.role(name).display()));
                }
            }
        }
        paths.role(role)
    };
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
    if data.join("restore-journal.json").exists()
        || data.join("restore-journal.json.pending").exists()
    {
        return Err(
            "unfinished restore: recover using restore-journal.json before continuing".into(),
        );
    }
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
        let new = parent.join(format!(".restore-{token}-{role}-new"));
        let old = parent.join(format!(".restore-{token}-{role}-old"));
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
    let journal = data.join("restore-journal.json");
    let recovery = json!({"format":1,"state":"installing","generation":aside,"moves":moves,"recovery":"Stop app/jobs. A lone pending journal with no published journal means installation has not begun; retain and inspect it and staged siblings. State committed: keep all installed dest files and finish old/new cleanup; do not partially roll back. State installing: for every move whose old exists, remove dest if present then rename old to dest. For had_old=false, remove dest only if new is absent (installed). Leave untouched dest where had_old=true and old absent. Retain generation and journal until all roles are recovered. Never start a mixed generation. For a full undo after committed, restore every canonical role from generation using the explicit current configuration."});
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
    File::open(path.parent().unwrap())
        .and_then(|f| f.sync_all())
        .map_err(|e| e.to_string())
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
pub fn prune(dir: &Path, daily: usize, weekly: usize) -> Result<Value> {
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
    if entries.is_empty() {
        return Ok(json!({"kept":[],"removed":[]}));
    }
    let mut keep = BTreeSet::from([entries
        .last()
        .unwrap()
        .1
        .file_name()
        .unwrap()
        .to_string_lossy()
        .to_string()]);
    let days = entries
        .iter()
        .map(|(d, _)| d.date())
        .collect::<BTreeSet<_>>();
    let weeks = entries
        .iter()
        .map(|(d, _)| d.iso_week())
        .collect::<BTreeSet<_>>();
    for day in days.iter().rev().take(daily) {
        if let Some((_, path)) = entries.iter().rev().find(|(d, _)| d.date() == *day) {
            keep.insert(path.file_name().unwrap().to_string_lossy().to_string());
        }
    }
    for week in weeks.iter().rev().take(weekly) {
        if let Some((_, path)) = entries.iter().rev().find(|(d, _)| d.iso_week() == *week) {
            keep.insert(path.file_name().unwrap().to_string_lossy().to_string());
        }
    }
    let mut removed = vec![];
    for (_, path) in entries {
        if !keep.contains(path.file_name().unwrap().to_string_lossy().as_ref()) {
            fs::remove_file(&path).map_err(|e| e.to_string())?;
            removed.push(path.to_string_lossy().to_string());
        }
    }
    removed.sort();
    Ok(json!({"kept":keep,"removed":removed}))
}
