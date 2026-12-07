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
            st.insert("cooldown".into(), (left > 0).into());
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
