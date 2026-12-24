use crate::{PyErr, app, obj};
use rusqlite::Connection;
use serde_json::{Map, Value, json};
use std::path::Path;
use views::dt::Dt;
const COOLDOWN_US: i64 = 600_000_000;

pub fn state(conn: &Connection) -> Result<Map<String, Value>, PyErr> {
    let raw = app::get_setting(conn, "sync.state")?;
    let mut st = match raw.filter(|s| !s.is_empty()) {
        Some(s) => match serde_json::from_str(&s) {
            Ok(Value::Object(m)) => m,
            _ => return Err(PyErr("JSONDecodeError", "sync.state".into())),
        },
        None => obj(json!({"state": "idle"})),
    };
    match st
        .get("finished_at")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
    {
        Some(fin) => {
            let until = Dt::parse(&fin)
                .and_then(|d| d.plus(COOLDOWN_US))
                .ok_or(PyErr("ValueError", "finished_at".into()))?;
            let left = until
                .minus(&Dt::now_utc().drop_micros())
                .ok_or(PyErr("TypeError", "naive finished_at".into()))?;
            st.insert("cooldown_until".into(), until.isoformat().into());
            // A finish in the future comes from a clock that was wrong.
            st.insert("cooldown".into(), (left > 0 && left <= COOLDOWN_US).into());
        }
        None => {
            st.insert("cooldown".into(), false.into());
        }
    }
    Ok(st)
}

struct Bank<'a> {
    money: &'a Connection,
    hub: &'a Connection,
}

impl receipts::matching::BankSource for Bank<'_> {
    fn view(
        &mut self,
        _conn: &Connection,
        _tax: &receipts::tax::Tax,
    ) -> receipts::pyv::R<receipts::matching::Bank> {
        let rows = rebuild::bank_view(self.money, self.hub)
            .map_err(|e| receipts::pyv::Fail::Py(PyErr::from(e).0))?;
        Ok(rows
            .into_iter()
            .map(|t| (views::py::Get::s(&t, "transaction_id").to_string(), t))
            .collect())
    }

    fn ids(&mut self) -> receipts::pyv::R<std::collections::HashSet<String>> {
        let mut st = self
            .money
            .prepare("SELECT transaction_id FROM transactions")?;
        Ok(st
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<Result<_, _>>()?)
    }
}

/// Moves what a person wrote on a hold to the charge the bank posted for it. Safe to run again: a sync that
/// stopped between the two databases is finished by the next one. Receipts follow in receipts::matching::twins.
pub fn carry_edits(conn: &Connection, path: &Path) -> Result<(), PyErr> {
    if !path.is_file() {
        return Ok(());
    }
    let list = |db: &Connection, sql: &str| -> rusqlite::Result<Vec<String>> { db.prepare(sql)?.query_map([], |r| r.get(0))?.collect() };
    let edited: std::collections::HashSet<String> = list(conn, "SELECT transaction_id FROM txn_overrides UNION SELECT transaction_id FROM txn_splits \
        UNION SELECT ref FROM folder_members WHERE kind='txn'")?.iter().map(|id| id.split('~').next().unwrap_or("").to_owned()).collect();
    let bank = app::open_ro(path)?;
    let moves = bank.prepare("SELECT pending_transaction_id, transaction_id, abs(amount_cents) FROM transactions \
            WHERE pending=0 AND pending_transaction_id IS NOT NULL GROUP BY 1 HAVING count(*)=1")?
        .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?)))?
        .filter(|row| row.as_ref().map_or(true, |(old, ..)| edited.contains(old))).collect::<Result<Vec<_>, _>>()?;
    if moves.is_empty() {
        return Ok(());
    }
    let mut fields = list(conn, "SELECT name FROM pragma_table_info('txn_overrides')")?;
    fields.retain(|name| name != "transaction_id" && name != "updated_at");
    let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)?;
    for (old, new, cents) in &moves {
        let own = |table: &str| tx.query_row(&format!("SELECT EXISTS(SELECT 1 FROM {table} WHERE transaction_id=?)"), [new], |r| r.get::<_, bool>(0));
        let (edit, split) = (own("txn_overrides")?, own("txn_splits")?);
        // What was already written on the posted charge stays; the hold only fills what is blank.
        for field in &fields {
            tx.execute(&format!("UPDATE txn_overrides SET {field}=(SELECT {field} FROM txn_overrides WHERE transaction_id=?1) \
                WHERE transaction_id=?2 AND coalesce({field}, '') IN ('', '[]') AND EXISTS(SELECT 1 FROM txn_overrides WHERE transaction_id=?1)"), [old, new])?;
        }
        tx.execute("UPDATE OR IGNORE txn_overrides SET transaction_id=?2 WHERE transaction_id=?1", [old, new])?;
        tx.execute("DELETE FROM txn_overrides WHERE transaction_id=?", [old])?;
        if !split {
            tx.execute("UPDATE txn_splits SET transaction_id=?2 WHERE transaction_id=?1 AND source<>'receipt' \
                AND (SELECT abs(sum(amount_cents)) FROM txn_splits WHERE transaction_id=?1 AND source<>'receipt')=?3", rusqlite::params![old, new, cents])?;
        }
        tx.execute("UPDATE OR IGNORE folder_members SET ref=?2||substr(ref, length(?1)+1) \
            WHERE kind='txn' AND (ref=?1 OR substr(ref, 1, length(?1)+1)=?1||'~')", [old, new])?;
        if !edit && !split {
            // Undo finds the edit under its new place.
            tx.execute("UPDATE feedback SET target_id=replace(target_id, ?1, ?2), payload=replace(payload, json_quote(?1), json_quote(?2)), \
                before=replace(before, json_quote(?1), json_quote(?2)) \
                WHERE target='txn' AND (target_id=?1 OR substr(target_id, 1, length(?1)+1)=?1||'~')", [old, new])?;
        }
    }
    tx.commit()?;
    Ok(())
}

pub fn match_bank(conn: &Connection, path: &Path) -> Result<Value, PyErr> {
    let rows = rebuild::store::rows(conn, "SELECT * FROM taxonomy ORDER BY sort, label", [])?;
    let tax = receipts::tax::Tax::from_rows(&rows);
    let money = app::open_ro(path)?;
    receipts::matching::run_job(
        conn,
        &mut Bank {
            money: &money,
            hub: conn,
        },
        &tax,
    )
    .map_err(|e| match e {
        receipts::pyv::Fail::Py(name) => PyErr(name, String::new()),
        receipts::pyv::Fail::Sql(e) => e.into(),
        receipts::pyv::Fail::Api(_, m) => PyErr("ApiError", m),
    })
}

#[test]
fn a_clock_that_was_ahead_does_not_hold_back_a_resync() {
    let conn = Connection::open_in_memory().unwrap();
    conn.execute_batch("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)").unwrap();
    for (ahead, waits) in [(0, true), (86400 * 365, false)] {
        let at = Dt::now_utc().drop_micros().plus(ahead * 1_000_000).unwrap().isoformat();
        let saved = json!({"state":"done","finished_at":at}).to_string();
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('sync.state',?)", [saved]).unwrap();
        assert_eq!(state(&conn).ok().unwrap()["cooldown"], waits);
    }
}
