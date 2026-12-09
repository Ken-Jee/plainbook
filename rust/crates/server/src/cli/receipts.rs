use super::store::py_path;
use super::{Run, Stop};
use hub_store::config::{Config, check_private_dir};
use receipts::matching::{Bank, BankSource};
use receipts::pyv::Fail;
use receipts::tax::Tax;
use rusqlite::{Connection, OpenFlags};
use serde_json::Value;
use std::collections::HashSet;
use std::path::Path;

pub(crate) fn open_store(path: &Path) -> Result<Result<Connection, String>, Stop> {
    if let Some(data) = path.parent() {
        hub_store::heavylock::refuse_unfinished_restore(data).map_err(|error| Stop(error.to_string()))?;
    }
    let expected = *hub_store::hubdb::SCHEMA.end();
    if !path.is_file() {
        return Ok(Err(format!(
            "Plainbook app store not found at {}: start the server or run `plainbook migrate` first",
            py_path(path)
        )));
    }
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI | OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
    conn.busy_timeout(std::time::Duration::from_secs(5))?;
    let has = conn
        .prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'")?
        .query([])?
        .next()?
        .is_some();
    let have: Option<i64> = if has { conn.query_row("SELECT max(version) FROM schema_migrations", [], |r| r.get(0))? } else { None };
    if have != Some(expected) {
        let hint = if have.unwrap_or(0) < expected {
            "run `plainbook migrate` (the deploy backs the store up first)"
        } else {
            "this worker is older than the store; deploy the matching checkout"
        };
        let v = have.map_or("None".into(), |v| v.to_string());
        return Ok(Err(format!("Plainbook app store is at schema v{v}, this worker needs v{expected}: {hint}")));
    }
    Ok(Ok(conn))
}

fn open_or_stop(path: &Path) -> Result<Connection, Stop> {
    open_store(path)?.map_err(Stop)
}

fn tax(conn: &Connection) -> Result<(Tax, Vec<Value>), Stop> {
    let empty = conn.prepare("SELECT 1 FROM taxonomy LIMIT 1")?.query([])?.next()?.is_none();
    if empty {
        hub_store::hubdb::seed_taxonomy(conn)?;
    }
    let rows = rebuild::store::rows(conn, "SELECT * FROM taxonomy ORDER BY sort, label", [])?;
    Ok((Tax::from_rows(&rows), rows))
}

fn bank_rows(conn: &Connection, money_db: &Path, tax_rows: &[Value]) -> Result<Vec<Value>, rusqlite::Error> {
    let money = hub_store::source::connect_ro(money_db)?;
    let rtax = rebuild::taxonomy::Taxonomy::new(tax_rows.to_vec());
    crate::writes::feedback::rx::bank_rows(conn, &money, &rtax).map_err(store_err)
}

fn store_err(e: rebuild::Error) -> rusqlite::Error {
    match e {
        rebuild::Error::Store(e) => e,
        other => rusqlite::Error::InvalidParameterName(other.to_string()),
    }
}

fn fail(f: Fail) -> Stop {
    Stop(match f {
        Fail::Api(_, m) => format!("ApiError: {m}"),
        Fail::Py(name) => name.to_string(),
        Fail::Sql(e) => format!("sqlite3.OperationalError: {e}"),
    })
}

pub fn categorize(cfg: &Config) -> Run {
    check_private_dir(&cfg.data_dir)?;
    let conn = open_or_stop(&cfg.hub_db())?;
    let (tax, tax_rows) = tax(&conn)?;
    let bank = bank_rows(&conn, &cfg.money_db, &tax_rows).ok();
    let r = receipts::categorize::run_all(&conn, &tax, bank.as_deref()).map_err(fail)?;
    println!("receipts-categorize {}", super::py::dumps(&r));
    Ok(0)
}

struct MoneyBank<'a> {
    path: &'a Path,
    tax_rows: Vec<Value>,
}

impl BankSource for MoneyBank<'_> {
    fn view(&mut self, conn: &Connection, _tax: &Tax) -> receipts::pyv::R<Bank> {
        let rows = bank_rows(conn, self.path, &self.tax_rows)?;
        Ok(rows.into_iter().map(|t| (views::py::fstr(t.get("transaction_id").unwrap_or(&Value::Null)), t)).collect())
    }

    fn ids(&mut self) -> receipts::pyv::R<HashSet<String>> {
        let money = hub_store::source::connect_ro(self.path)?;
        let mut st = money.prepare("SELECT transaction_id FROM transactions")?;
        let ids = st.query_map([], |r| r.get::<_, String>(0))?.collect::<Result<HashSet<_>, _>>()?;
        Ok(ids)
    }
}

pub fn match_job(cfg: &Config) -> Run {
    check_private_dir(&cfg.data_dir)?;
    let conn = open_or_stop(&cfg.hub_db())?;
    let (tax, tax_rows) = tax(&conn)?;
    let _held = hub_store::heavylock::hold(&cfg.data_dir, true)?;
    let mut bank = MoneyBank { path: &cfg.money_db, tax_rows };
    let r = receipts::matching::run_job(&conn, &mut bank, &tax).map_err(fail)?;
    println!("receipts-match {}", super::py::dumps(&r));
    Ok(0)
}
