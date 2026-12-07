use hub_store::{config::Config, hubdb};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use views::py::{Get, truthy};
pub const NO_SOURCE: &str = "no bank source configured (set MONEYHUB_BANK_SOURCE)";
pub fn source_sync(cfg: &Config, name: &str) -> Result<Value, String> {
    match name {
        "file" => {
            platform::file_import::Settings::from_options(&BTreeMap::new())?.sync(&cfg.money_db)
        }
        "plaid" => platform::plaid_source::sync(&cfg.money_db),
        "simplefin" => platform::simplefin_source::sync(&cfg.money_db),
        "demo" => {
            let counts = workers::fixture::build(
                cfg.money_db.to_str().ok_or("invalid bank path")?,
                crate::hub::today()?,
                &[7],
            )
            .map_err(|e| e.to_string())?;
            Ok(json!({"added":counts.transactions,"modified":0,"removed":0}))
        }
        _ => Err(NO_SOURCE.into()),
    }
}
pub fn sync(cfg: &Config) -> Result<(Value, bool), String> {
    let conn = hubdb::open(&cfg.hub_db(), true)?;
    let source = cfg
        .bank_source
        .as_deref()
        .filter(|name| ["demo", "file", "plaid", "simplefin"].contains(name));
    hubdb::set_setting(&conn, "sync.source", source.unwrap_or("")).map_err(|e| e.to_string())?;
    let _held = hub_store::heavylock::hold(&cfg.data_dir, true).map_err(|e| e.to_string())?;
    let marker = cfg.data_dir.join("sync-request");
    let _ = std::fs::remove_file(&marker);
    let Some(source) = source else {
        return Ok((json!({"state":"skipped","reason":NO_SOURCE}), false));
    };
    let state = Value::Object(workers::syncer::state(&conn).map_err(|e| e.to_string())?);
    let started = hubdb::now();
    if truthy(state.at("cooldown")) && state.s("state") != "requested" {
        let mut skipped = state.clone();
        skipped["skipped_at"] = json!(started);
        skipped["skipped"] = json!("cooldown");
        hubdb::set_setting(&conn, "sync.state", &views::json::dumps_spaced(&skipped))
            .map_err(|e| e.to_string())?;
        return Ok((
            json!({"state":"skipped","reason":"cooldown","cooldown_until":state.at("cooldown_until")}),
            true,
        ));
    }
    let requested = state.get("requested_at").cloned().unwrap_or(json!(started));
    let rid = conn
        .query_row(
            "SELECT id FROM sync_requests WHERE state='requested' ORDER BY id DESC LIMIT 1",
            [],
            |r| r.get::<_, i64>(0),
        )
        .ok();
    let rid = if let Some(id) = rid {
        id
    } else {
        conn.execute(
            "INSERT INTO sync_requests(requested_at,state) VALUES(?,'requested')",
            [&started],
        )
        .map_err(|e| e.to_string())?;
        conn.last_insert_rowid()
    };
    hubdb::set_setting(
        &conn,
        "sync.state",
        &views::json::dumps_spaced(
            &json!({"state":"syncing","requested_at":requested,"started_at":started}),
        ),
    )
    .map_err(|e| e.to_string())?;
    conn.execute(
        "UPDATE sync_requests SET state='syncing',started_at=? WHERE id=?",
        rusqlite::params![started, rid],
    )
    .map_err(|e| e.to_string())?;
    let mut error = None;
    let (mut counts, mut matched) = (json!({}), Value::Null);
    let mut ok = false;
    match source_sync(cfg, source) {
        Ok(got) => {
            for key in ["added", "modified", "removed"] {
                if let Some(n) = got.at(key).as_i64() {
                    counts[key] = json!(n);
                }
            }
            ok = true;
        }
        Err(e) => {
            error = Some(format!(
                "{source} sync failed: {}",
                e.chars().take(140).collect::<String>()
            ))
        }
    }
    if ok {
        match workers::syncer::match_bank(&conn, &cfg.money_db) {
            Ok(result) => matched = result,
            Err(e) => error = Some(format!("sync ok; matching receipts failed ({})", e.0)),
        }
    }
    let imported = match workers::statements::import_file(&conn, &cfg.statements, false) {
        Ok(result) => Value::Object(result),
        Err(_) => json!({"file":"failed","reason":"OperationalError"}),
    };
    let finished = hubdb::now();
    let mut result = json!({"state":if ok{"done"}else{"failed"},"requested_at":requested,"started_at":started,"finished_at":finished,"error":error,"receipts":matched,"statements":imported});
    result
        .as_object_mut()
        .unwrap()
        .extend(counts.as_object().unwrap().clone());
    hubdb::set_setting(&conn, "sync.state", &views::json::dumps_spaced(&result))
        .map_err(|e| e.to_string())?;
    conn.execute("UPDATE sync_requests SET state=?,finished_at=?,error=?,added=?,modified=?,removed=? WHERE id=?",rusqlite::params![result.s("state"),finished,error,counts.at("added").as_i64(),counts.at("modified").as_i64(),counts.at("removed").as_i64(),rid]).map_err(|e|e.to_string())?;
    let _ = std::fs::remove_file(marker);
    Ok((result, true))
}
