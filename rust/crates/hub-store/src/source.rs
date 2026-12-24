use rusqlite::hooks::{AuthAction, AuthContext, Authorization};
use rusqlite::{Connection, OpenFlags};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

fn ro_authorizer(ctx: AuthContext<'_>) -> Authorization {
    match ctx.action {
        // Encrypted bank tokens and saved bank settings are for the sync process only; read-only readers never see them.
        AuthAction::Read { table_name: "items", column_name: "token_item" }
        | AuthAction::Read { table_name: "source_settings", column_name: "secret" }
        | AuthAction::Read { table_name: "key_copies", column_name: "blob" } => Authorization::Deny,
        AuthAction::Select | AuthAction::Read { .. } | AuthAction::Function { .. } => Authorization::Allow,
        _ => Authorization::Deny,
    }
}

/// A program stopped in the middle of a bank write leaves a journal beside the file, and SQLite then refuses every
/// read-only reader until something that may write undoes the half write. This undoes it, and nothing else: only when
/// that journal is what stops a reader, never waiting for a running import, which holds the locks SQLite checks.
pub fn mend(path: &Path) {
    let Ok(mut journal) = path.canonicalize().map(PathBuf::into_os_string) else { return };
    journal.push("-journal");
    if !Path::new(&journal).exists() { return; }
    let look = |mode| {
        let c = Connection::open_with_flags(path, mode | OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
        c.busy_timeout(std::time::Duration::ZERO)?;
        c.query_row("SELECT count(*) FROM sqlite_master", [], |_| Ok(()))
    };
    let stopped = |e: &rusqlite::Error| e.sqlite_error().is_some_and(|e| e.extended_code == rusqlite::ffi::SQLITE_READONLY_ROLLBACK);
    if look(OpenFlags::SQLITE_OPEN_READ_ONLY).is_err_and(|e| stopped(&e))
        && let Err(e) = look(OpenFlags::SQLITE_OPEN_READ_WRITE)
    {
        eprintln!("bank data: a bank write was cut off and could not be undone yet ({e})");
    }
}

pub fn connect_ro(path: &Path) -> rusqlite::Result<Connection> {
    mend(path);
    let mut c = if path.exists() {
        Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX)?
    } else {
        let c = Connection::open_in_memory()?;
        c.execute_batch(include_str!("bank-schema.sql"))?;
        c
    };
    c.authorizer(Some(ro_authorizer))?;
    Ok(c)
}

pub fn stamp(path: &Path) -> (i128, u64) {
    std::fs::metadata(path).map_or((0, 0), |m| (m.mtime() as i128 * 1_000_000_000 + m.mtime_nsec() as i128, m.ino()))
}

pub struct Money {
    pub path: PathBuf,
    pub conn: Connection,
    pub ino: u64,
}

impl Money {
    pub fn open(path: &Path) -> rusqlite::Result<Money> {
        Ok(Money { path: path.to_path_buf(), conn: connect_ro(path)?, ino: stamp(path).1 })
    }

    pub fn follow(&mut self, ino: u64) -> rusqlite::Result<()> {
        mend(&self.path);
        if ino != self.ino {
            self.conn = connect_ro(&self.path)?;
            self.ino = ino;
        }
        Ok(())
    }
}

pub fn personal(path: &Path) -> rusqlite::Result<Option<Connection>> {
    if path.exists() { connect_ro(path).map(Some) } else { Ok(None) }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    /// A bank file with `rows` saved rows, and the same file as a kill in the middle of the next write leaves it.
    fn cut_off(dir: &Path) -> (PathBuf, PathBuf) {
        let _ = std::fs::remove_dir_all(dir);
        std::fs::create_dir_all(dir).unwrap();
        let (live, cut) = (dir.join("live.sqlite"), dir.join("bank.sqlite"));
        let rw = Connection::open(&live).unwrap();
        rw.execute_batch(include_str!("bank-schema.sql")).unwrap();
        rw.execute_batch("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<3000)
            INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,pending,updated_at,name)
            SELECT 't'||i,'a','i','2030-01-01',i,0,'x','as it was, with enough words to fill some pages' FROM n;
            PRAGMA cache_size=2; BEGIN IMMEDIATE; UPDATE transactions SET amount_cents=1, name='half written';").unwrap();
        for end in ["", "-journal"] {
            std::fs::copy(format!("{}{end}", live.display()), format!("{}{end}", cut.display())).unwrap();
        }
        (live, cut)
    }

    fn sums(c: &Connection) -> rusqlite::Result<(i64, i64)> {
        c.query_row("SELECT count(*), sum(amount_cents) FROM transactions WHERE name LIKE 'as it was%'", [], |r| Ok((r.get(0)?, r.get(1)?)))
    }

    #[test]
    fn a_cut_off_bank_write_is_undone_by_the_next_reader() {
        let dir = std::env::temp_dir().join(format!("hub-store-cut-{}", std::process::id()));
        let whole = (3000, 3000 * 3001 / 2);
        let (_, cut) = cut_off(&dir);
        assert_eq!(sums(&connect_ro(&cut).unwrap()).unwrap(), whole);
        assert!(connect_ro(&cut).unwrap().execute("DELETE FROM items", []).is_err());

        // The app that is already open meets it on its next request.
        let (_, cut) = cut_off(&dir);
        let mut money = Money { path: cut.clone(), conn: views::db::open_ro(&cut).unwrap(), ino: stamp(&cut).1 };
        assert!(sums(&money.conn).is_err());
        money.follow(money.ino).unwrap();
        assert_eq!(sums(&money.conn).unwrap(), whole);

        // A folder that can't be written stays as it is.
        let (_, cut) = cut_off(&dir);
        let mode = |m| std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(m)).unwrap();
        std::fs::set_permissions(&cut, std::fs::Permissions::from_mode(0o400)).unwrap();
        mode(0o500);
        let before = std::fs::read(&cut).unwrap();
        if unsafe { libc::geteuid() } != 0 {
            assert!(sums(&connect_ro(&cut).unwrap()).is_err());
            assert_eq!(std::fs::read(&cut).unwrap(), before);
        }
        mode(0o700);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_running_import_is_left_alone_and_not_waited_for() {
        let dir = std::env::temp_dir().join(format!("hub-store-live-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("bank.sqlite");
        let rw = Connection::open(&path).unwrap();
        rw.execute_batch(include_str!("bank-schema.sql")).unwrap();
        for hold in ["BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"] {
            rw.execute_batch(hold).unwrap();
            rw.execute("INSERT INTO source_settings VALUES('k','simplefin','s','x')", []).unwrap();
            assert!(dir.join("bank.sqlite-journal").exists());
            let start = std::time::Instant::now();
            mend(&path);
            assert!(start.elapsed().as_millis() < 1000);
            rw.execute_batch("COMMIT").unwrap();
            assert_eq!(rw.execute("DELETE FROM source_settings", []).unwrap(), 1);
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn read_only_readers_cannot_read_the_bank_token() {
        let dir = std::env::temp_dir().join(format!("hub-store-ro-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("bank.sqlite");
        let rw = rusqlite::Connection::open(&path).unwrap();
        rw.execute_batch(include_str!("bank-schema.sql")).unwrap();
        rw.execute("INSERT INTO items(item_id,env,token_item) VALUES('i1','sandbox','fernet:1:secret')", []).unwrap();
        drop(rw);
        let ro = super::connect_ro(&path).unwrap();
        let env: String = ro.query_row("SELECT env FROM items", [], |r| r.get(0)).unwrap();
        assert_eq!(env, "sandbox");
        assert!(ro.query_row("SELECT token_item FROM items", [], |r| r.get::<_, String>(0)).is_err());
        assert!(ro.prepare("SELECT * FROM items").is_err());
        assert!(ro.execute("UPDATE items SET env='x'", []).is_err());
        drop(ro);
        let rw = rusqlite::Connection::open(&path).unwrap();
        rw.execute("INSERT INTO source_settings VALUES('simplefin','simplefin','fernet:1:secret','2026-12-07T00:00:00+00:00')", []).unwrap();
        drop(rw);
        let ro = super::connect_ro(&path).unwrap();
        let kind: String = ro.query_row("SELECT kind FROM source_settings", [], |r| r.get(0)).unwrap();
        assert_eq!(kind, "simplefin");
        assert!(ro.query_row("SELECT secret FROM source_settings", [], |r| r.get::<_, String>(0)).is_err());
        assert!(ro.prepare("SELECT * FROM source_settings").is_err());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
