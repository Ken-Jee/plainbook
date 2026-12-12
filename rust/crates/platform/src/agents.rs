use crate::{Result, hash, now, random_token};
use money_core::Day;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use views::py::{Get, truthy};

pub const DATA_TYPES: &[&str] = &[
    "accounts",
    "balances",
    "transactions",
    "receipts",
    "documents",
    "bills",
    "budgets",
    "views",
    "widgets",
];
const GENESIS: &str = "0000000000000000000000000000000000000000000000000000000000000000";

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Scope {
    pub data_type: String,
    pub mode: String,
    #[serde(default)]
    pub accounts: Vec<String>,
    #[serde(default)]
    pub date_from: Option<String>,
    #[serde(default)]
    pub date_to: Option<String>,
    #[serde(default = "masked")]
    pub redaction: String,
}
fn masked() -> String {
    "masked".into()
}

impl Scope {
    pub fn parse(value: &Value) -> Result<Self> {
        let mut value = value.clone();
        if let Some(a) = value.as_array() {
            value = match a.len() {
                2 => json!({"data_type":a[0],"mode":a[1]}),
                6 => {
                    json!({"data_type":a[0],"mode":a[1],"accounts":a[2],"date_from":a[3],"date_to":a[4],"redaction":a[5]})
                }
                _ => return Err("invalid scope spec".into()),
            };
        }
        let o = value
            .as_object()
            .ok_or("a scope spec must be an object or tuple")?;
        if let Some(k) = o
            .keys()
            .filter(|k| {
                ![
                    "data_type",
                    "mode",
                    "accounts",
                    "date_from",
                    "date_to",
                    "redaction",
                ]
                .contains(&k.as_str())
            })
            .min()
        {
            return Err(format!(
                "unknown scope field {}",
                k.chars().take(40).collect::<String>()
            ));
        }
        if let Some(o) = value.as_object_mut() {
            if o.get("accounts").is_none_or(Value::is_null) {
                o.insert("accounts".into(), json!([]));
            }
            if o.get("redaction").is_none_or(|v| !truthy(v)) {
                o.insert("redaction".into(), json!("masked"));
            }
        }
        let scope: Self = serde_json::from_value(value).map_err(|_| "invalid scope fields")?;
        if ["tokens", "grants", "audit"].contains(&scope.data_type.as_str()) {
            return Err(format!(
                "{} is meta; an agent token can never hold it",
                scope.data_type
            ));
        }
        if !DATA_TYPES.contains(&scope.data_type.as_str()) {
            return Err("unknown data type".into());
        }
        if !["read", "write"].contains(&scope.mode.as_str()) {
            return Err("mode must be read or write".into());
        }
        if scope.data_type == "widgets" && scope.mode != "read" {
            return Err("widgets are read only".into());
        }
        if !["masked", "full"].contains(&scope.redaction.as_str()) {
            return Err("redaction must be masked or full".into());
        }
        if scope
            .accounts
            .iter()
            .any(|a| a.is_empty() || a.chars().count() > 120)
        {
            return Err("each account must be an id of at most 120 characters".into());
        }
        for (field, val) in [("date_from", &scope.date_from), ("date_to", &scope.date_to)] {
            if let Some(s) = val {
                if s.len() != 10 || Day::parse_iso(s).is_err() {
                    return Err(format!("{field} must be YYYY-MM-DD"));
                }
            }
        }
        if scope
            .date_from
            .as_ref()
            .zip(scope.date_to.as_ref())
            .is_some_and(|(a, b)| a > b)
        {
            return Err("date_from is after date_to".into());
        }
        Ok(scope)
    }
    pub fn matches(
        &self,
        kind: &str,
        mode: &str,
        account: Option<&str>,
        date: Option<&str>,
    ) -> bool {
        self.data_type == kind
            && self.mode == mode
            && (self.accounts.is_empty()
                || account.is_some_and(|a| self.accounts.iter().any(|v| v == a)))
            && (self.date_from.is_none() && self.date_to.is_none()
                || date.filter(|d| d.len() >= 10).is_some_and(|d| {
                    let d = &d[..10];
                    Day::parse_iso(d).is_ok()
                        && self.date_from.as_ref().is_none_or(|v| d >= v.as_str())
                        && self.date_to.as_ref().is_none_or(|v| d <= v.as_str())
                }))
    }
}

pub fn scopes(value: &Value) -> Result<Vec<Scope>> {
    value
        .as_array()
        .ok_or_else(|| "scopes must be a list".to_string())?
        .iter()
        .map(Scope::parse)
        .collect()
}

pub fn canonical(value: &Value) -> String {
    fn sort(v: &Value) -> Value {
        match v {
            Value::Object(o) => {
                let mut keys: Vec<_> = o.keys().collect();
                keys.sort();
                Value::Object(keys.into_iter().map(|k| (k.clone(), sort(&o[k]))).collect())
            }
            Value::Array(a) => Value::Array(a.iter().map(sort).collect()),
            _ => v.clone(),
        }
    }
    String::from_utf8(views::json::dumps(&sort(value))).expect("JSON UTF-8")
}

fn public(row: Value) -> Value {
    let mut row = row.as_object().cloned().unwrap_or_default();
    let grant = row
        .remove("scopes_json")
        .and_then(|v| {
            v.as_str()
                .and_then(|s| serde_json::from_str::<Value>(s).ok())
        })
        .unwrap_or(json!([]));
    row.remove("token_hash");
    row.insert("scopes".into(), grant);
    Value::Object(row)
}

pub fn issue(conn: &Connection, label: &str, grant: &Value, ttl: &Value) -> Result<Value> {
    let label = label.trim();
    if label.is_empty() {
        return Err("label required".into());
    }
    if label.chars().count() > 40 {
        return Err("label is longer than 40 characters".into());
    }
    let scopes = scopes(grant)?;
    let scopes = serde_json::to_value(scopes).map_err(|e| e.to_string())?;
    let expires = if ttl.is_null() {
        None
    } else {
        let d = ttl
            .as_i64()
            .filter(|n| *n > 0)
            .ok_or("ttl_days must be a positive whole number of days, or None")?;
        let now = views::dt::Dt::now_utc().drop_micros();
        Some(
            now.plus(d.checked_mul(86400_000000).ok_or("expiry overflow")?)
                .ok_or("expiry overflow")?
                .isoformat(),
        )
    };
    let raw = random_token("mha_")?;
    let stamp = now();
    conn.execute("INSERT INTO agent_tokens(label,token_hash,scopes_json,created_at,expires_at) VALUES(?,?,?,?,?)",params![label,hash(&raw),canonical(&scopes),stamp,expires]).map_err(|e|e.to_string())?;
    Ok(
        json!({"id":conn.last_insert_rowid(),"label":label,"token":raw,"scopes":scopes,"created_at":stamp,"expires_at":expires,"shown_once":true}),
    )
}

pub fn verify(conn: &Connection, raw: &str) -> Result<Option<Value>> {
    if raw.is_empty() {
        return Ok(None);
    }
    let mut row = views::db::rows(
        conn,
        "SELECT * FROM agent_tokens WHERE token_hash=?",
        [hash(raw)],
    )
    .map_err(|e| e.to_string())?
    .into_iter()
    .next()
    .map(Value::Object);
    if let Some(r) = row.as_mut() {
        if truthy(r.at("revoked_at")) {
            return Ok(None);
        }
        if let Some(s) = r.at("expires_at").as_str() {
            let Some(dt) = views::dt::Dt::parse(s) else {
                return Ok(None);
            };
            if views::dt::Dt::now_utc().minus(&dt).is_none_or(|n| n >= 0) {
                return Ok(None);
            }
        }
        let grant = scopes(
            r.at("scopes_json")
                .as_str()
                .and_then(|s| serde_json::from_str::<Value>(s).ok())
                .as_ref()
                .unwrap_or(&Value::Null),
        );
        if grant.is_err() {
            return Ok(None);
        }
        let used = now();
        conn.execute(
            "UPDATE agent_tokens SET last_used_at=? WHERE id=?",
            params![used, r.i("id")],
        )
        .map_err(|e| e.to_string())?;
        r.as_object_mut()
            .unwrap()
            .insert("last_used_at".into(), json!(used));
    }
    Ok(row.map(public))
}

pub fn tokens(conn: &Connection) -> Result<Value> {
    Ok(Value::Array(
        views::db::rows(conn, "SELECT * FROM agent_tokens ORDER BY id", [])
            .map_err(|e| e.to_string())?
            .into_iter()
            .map(Value::Object)
            .map(public)
            .collect(),
    ))
}
pub fn revoke(conn: &Connection, id: i64) -> Result<Value> {
    let stamp: Option<Option<String>> = conn
        .query_row(
            "SELECT revoked_at FROM agent_tokens WHERE id=?",
            [id],
            |r| r.get(0),
        )
        .optional()
        .map_err(|e| e.to_string())?;
    let Some(stamp) = stamp else {
        return Err(format!("no agent token {id}"));
    };
    let stamp = stamp.unwrap_or_else(now);
    conn.execute(
        "UPDATE agent_tokens SET revoked_at=? WHERE id=?",
        params![stamp, id],
    )
    .map_err(|e| e.to_string())?;
    Ok(json!({"id":id,"revoked_at":stamp}))
}

pub fn allows(
    grant: &Value,
    kind: &str,
    mode: &str,
    account: Option<&str>,
    date: Option<&str>,
) -> Option<String> {
    let scopes = scopes(grant).ok()?;
    let mut redaction = None;
    for s in scopes {
        if s.matches(kind, mode, account, date) {
            if s.redaction == "full" {
                return Some(s.redaction);
            }
            redaction = Some(s.redaction);
        }
    }
    redaction
}

pub fn mask(account: &str) -> String {
    if account.chars().count() > 4 {
        format!(
            "****{}",
            account
                .chars()
                .skip(account.chars().count() - 4)
                .collect::<String>()
        )
    } else {
        "****".into()
    }
}

/// The masked id an agent sees: the last four characters, plus -2, -3... when other accounts share them,
/// numbered in account id order. It never reveals more than the last four characters.
pub fn alias(account: &str, known: &[String]) -> String {
    let masked = mask(account);
    let mut peers: Vec<&String> = known.iter().filter(|a| mask(a) == masked).collect();
    peers.sort();
    peers.dedup();
    match peers.iter().position(|a| a.as_str() == account) {
        Some(at) if at > 0 && peers.len() > 1 => format!("{masked}-{}", at + 1),
        _ => masked,
    }
}

fn setting_json(conn: &Connection, key: &str) -> Result<Value> {
    Ok(hub_store::hubdb::get_setting(conn, key)
        .map_err(|e| e.to_string())?
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null))
}
fn count(conn: &Connection) -> Result<i64> {
    conn.query_row("SELECT count(*) FROM agent_audit", [], |r| r.get(0))
        .map_err(|e| e.to_string())
}
fn set_state(conn: &Connection, digest: &str) -> Result<()> {
    hub_store::hubdb::set_setting(
        conn,
        "agent_audit.state",
        &canonical(&json!({"hash":digest,"count":count(conn)?})),
    )
    .map_err(|e| e.to_string())
}

fn audit_payload(row: &Value) -> Result<Value> {
    let mut payload = serde_json::Map::new();
    for key in ["id", "at", "token_id", "tool", "data_type", "mode", "allowed", "rows", "write_ref"] {
        payload.insert(key.into(), row.at(key).clone());
    }
    let context = ["actor_id", "household_id", "authority"];
    if context.iter().all(|key| row.at(key).is_null()) {
        return Ok(Value::Object(payload));
    }
    for key in ["actor_id", "household_id"] {
        let id = row.at(key).as_str().ok_or("invalid audit actor context")?;
        if id.len() != 32 || !id.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)) {
            return Err("invalid audit actor context".into());
        }
    }
    if !matches!(row.s("authority"), "agent" | "browser" | "receipt" | "local-operator") {
        return Err("invalid audit authority".into());
    }
    for key in context { payload.insert(key.into(), row.at(key).clone()); }
    Ok(Value::Object(payload))
}

pub fn record(
    conn: &Connection,
    token: Option<i64>,
    tool: &str,
    kind: &str,
    mode: &str,
    allowed: bool,
    rows: i64,
    write_ref: Option<&str>,
) -> Result<Value> {
    record_actor(conn, token, tool, kind, mode, allowed, rows, write_ref, None)
}

pub fn record_actor(
    conn: &Connection,
    token: Option<i64>,
    tool: &str,
    kind: &str,
    mode: &str,
    allowed: bool,
    rows: i64,
    write_ref: Option<&str>,
    actor: Option<(&str, &str)>,
) -> Result<Value> {
    if tool.is_empty() {
        return Err("tool required".into());
    }
    if rows < 0 {
        return Err("rows must be a whole number of affected rows".into());
    }
    if write_ref.is_some_and(|s| s.chars().count() > 120) {
        return Err("write_ref must be a short opaque string of at most 120 characters".into());
    }
    let own = conn.is_autocommit();
    if own {
        conn.execute_batch("BEGIN IMMEDIATE")
            .map_err(|e| e.to_string())?;
    }
    let result = (|| {
        let checkpoint = setting_json(conn, "agent_audit.checkpoint")?;
        let state = setting_json(conn, "agent_audit.state")?;
        let newest: Option<(i64, String)> = conn
            .query_row(
                "SELECT id,row_hash FROM agent_audit ORDER BY id DESC LIMIT 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        let id = newest.as_ref().map_or(0, |p| p.0).max(checkpoint.i("id")) + 1;
        let prev = state
            .at("hash")
            .as_str()
            .filter(|s| s.len() == 64)
            .map(str::to_string)
            .or_else(|| newest.map(|p| p.1))
            .or_else(|| checkpoint.at("hash").as_str().map(str::to_string))
            .unwrap_or_else(|| GENESIS.into());
        let stamp = now();
        let mut payload = json!({"id":id,"at":stamp,"token_id":token,"tool":tool,"data_type":kind,"mode":mode,"allowed":i32::from(allowed),"rows":rows,"write_ref":write_ref});
        if let Some((actor, household)) = actor {
            payload["actor_id"] = json!(actor);
            payload["household_id"] = json!(household);
            payload["authority"] = json!("agent");
        }
        let payload = audit_payload(&payload)?;
        let digest = hash(format!("{prev}{}", canonical(&payload)));
        conn.execute("INSERT INTO agent_audit(id,at,token_id,tool,data_type,mode,allowed,rows,write_ref,prev_hash,row_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)",params![id,stamp,token,tool,kind,mode,i32::from(allowed),rows,write_ref,prev,digest]).map_err(|e|e.to_string())?;
        if let Some((actor, household)) = actor {
            conn.execute("UPDATE agent_audit SET actor_id=?,household_id=?,authority='agent' WHERE id=?", params![actor,household,id]).map_err(|e| e.to_string())?;
        }
        set_state(conn, &digest)?;
        Ok(json!({"id":id,"at":stamp,"prev_hash":prev,"row_hash":digest}))
    })();
    if own {
        conn.execute_batch(if result.is_ok() { "COMMIT" } else { "ROLLBACK" })
            .map_err(|e| e.to_string())?;
    }
    result
}

pub fn verify_chain(conn: &Connection) -> Result<bool> {
    let cp = setting_json(conn, "agent_audit.checkpoint")?;
    let mut expected = cp.at("hash").as_str().unwrap_or(GENESIS).to_string();
    let mut seen = 0;
    for row in views::db::rows(conn, "SELECT * FROM agent_audit ORDER BY id", [])
        .map_err(|e| e.to_string())?
    {
        let row = Value::Object(row);
        if row.s("prev_hash") != expected {
            return Ok(false);
        }
        let Ok(payload) = audit_payload(&row) else { return Ok(false); };
        let digest = hash(format!("{}{}", row.s("prev_hash"), canonical(&payload)));
        if digest != row.s("row_hash") {
            return Ok(false);
        }
        expected = digest;
        seen += 1;
    }
    let state = setting_json(conn, "agent_audit.state")?;
    Ok(if state.is_object() {
        state.s("hash") == expected && state.i("count") == seen
    } else {
        seen == 0
    })
}

pub fn audit_entries(conn: &Connection, limit: i64, before: Option<i64>) -> Result<Value> {
    if !(1..=200).contains(&limit) {
        return Err("limit must be a whole number from 1 to 200".into());
    }
    let rows = if let Some(before) = before {
        views::db::rows(
            conn,
            "SELECT * FROM agent_audit WHERE id<? ORDER BY id DESC LIMIT ?",
            params![before, limit + 1],
        )
    } else {
        views::db::rows(
            conn,
            "SELECT * FROM agent_audit ORDER BY id DESC LIMIT ?",
            [limit + 1],
        )
    }
    .map_err(|e| e.to_string())?;
    let next = if rows.len() > limit as usize {
        rows.get(limit as usize - 1)
            .map(|r| r.at("id").clone())
            .unwrap_or(Value::Null)
    } else {
        Value::Null
    };
    Ok(
        json!({"items":rows.into_iter().take(limit as usize).map(Value::Object).collect::<Vec<_>>(),"next_before":next}),
    )
}

pub const BAD_CHAIN: &str = "Activity log check failed. No entries were removed. Keep a copy of the database and review the log against a trusted backup.";

pub fn prune(conn: &Connection, days: i64) -> Result<usize> {
    if days < 0 {
        return Err("keep_days must be a whole number of days".into());
    }
    // Check and prune the same snapshot. A failed second check rolls back the deletion.
    let tx = conn.unchecked_transaction().map_err(|e| e.to_string())?;
    if !verify_chain(&tx)? {
        return Err(BAD_CHAIN.into());
    }
    if days == 0 {
        return Ok(0);
    }
    let cutoff = views::dt::Dt::now_utc()
        .drop_micros()
        .plus(-days.checked_mul(86400_000000).ok_or("date overflow")?)
        .ok_or("date overflow")?
        .isoformat();
    let row: Option<(i64, String, String)> = tx
        .query_row(
            "SELECT id,at,row_hash FROM agent_audit WHERE at<? ORDER BY id DESC LIMIT 1",
            [cutoff],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()
        .map_err(|e| e.to_string())?;
    let Some((id, stamp, digest)) = row else {
        tx.commit().map_err(|e| e.to_string())?;
        return Ok(0);
    };
    hub_store::hubdb::set_setting(
        &tx,
        "agent_audit.checkpoint",
        &canonical(&json!({"id":id,"at":stamp,"hash":digest})),
    )
    .map_err(|e| e.to_string())?;
    let n = tx
        .execute("DELETE FROM agent_audit WHERE id<=?", [id])
        .map_err(|e| e.to_string())?;
    let latest: String = tx
        .query_row(
            "SELECT row_hash FROM agent_audit ORDER BY id DESC LIMIT 1",
            [],
            |r| r.get(0),
        )
        .optional()
        .map_err(|e| e.to_string())?
        .unwrap_or(digest);
    set_state(&tx, &latest)?;
    if !verify_chain(&tx)? {
        return Err(BAD_CHAIN.into());
    }
    tx.commit().map_err(|e| e.to_string())?;
    Ok(n)
}

#[cfg(test)]
mod alias_tests {
    use super::*;

    #[test]
    fn masked_ids_are_distinct_and_stable() {
        let known: Vec<String> = ["acc_sav_synthetic", "acc_chk_synthetic", "acc_card_synthetic", "plaid_1234"]
            .map(String::from)
            .to_vec();
        let got: Vec<String> = known.iter().map(|a| alias(a, &known)).collect();
        assert_eq!(got, ["****etic-3", "****etic-2", "****etic", "****1234"]);
        assert_eq!(alias("acc_chk_synthetic", &known), "****etic-2");
        assert_eq!(alias("acc_unknown_synthetic", &known), "****etic");
    }
}
