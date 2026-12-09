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

pub fn connect_ro(path: &Path) -> rusqlite::Result<Connection> {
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
