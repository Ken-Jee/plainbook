use crate::{Result, bank::Store, credentials::TokenCipher, net, sources};
use base64::{Engine, engine::general_purpose::URL_SAFE};
use money_core::Day;
use rusqlite::params;
use serde_json::{Value, json};
use std::{collections::BTreeSet, path::Path};
use views::py::{Get, truthy};
pub fn decode_token(raw: &str) -> Result<String> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 4096 || raw.chars().any(char::is_whitespace) {
        return Err("the SimpleFIN setup token is malformed".into());
    }
    let padded = format!("{raw}{}", "=".repeat((4 - raw.len() % 4) % 4));
    let bytes = URL_SAFE
        .decode(padded)
        .map_err(|_| "the SimpleFIN setup token is not base64")?;
    let url = String::from_utf8(bytes).map_err(|_| "the SimpleFIN setup token is not base64")?;
    if !url.starts_with("https://") && !url.starts_with("http://") {
        return Err("the SimpleFIN setup token does not decode to a claim URL".into());
    }
    Ok(url)
}
pub fn item_id(access: &str) -> Result<String> {
    let (base, _) = net::simplefin_parts(access).map_err(|e| e.to_string())?;
    Ok(format!("sfn_{}", &crate::hash(base)[..16]))
}
fn today() -> Result<Day> {
    let days = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|_| "clock before epoch")?
        .as_secs()
        / 86400;
    Day::from_ordinal(719163 + days as i32).map_err(|e| e.to_string())
}
pub fn sync(path: &Path) -> Result<Value> {
    let direct = crate::secret("MONEYHUB_SIMPLEFIN_ACCESS_URL")?;
    let setup = crate::secret("MONEYHUB_SIMPLEFIN_SETUP_TOKEN")?;
    let missing = "simplefin: set MONEYHUB_SIMPLEFIN_SETUP_TOKEN or MONEYHUB_SIMPLEFIN_ACCESS_URL in the sync process";
    if direct.is_none() && setup.is_none() && !path.is_file() {
        return Err(missing.into());
    }
    let store = Store::open(path)?;
    let cipher = TokenCipher::from_env()?;
    let direct = match direct {
        None if setup.is_none() => crate::setup::load(&store, &cipher, "simplefin")?.map(|s| s.s("access_url").to_string()),
        direct => direct,
    };
    let row: Option<(String, String)> = store
        .db
        .query_row(
            "SELECT item_id,token_item FROM items WHERE env='simplefin' ORDER BY item_id LIMIT 1",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .ok();
    let mut id = if let Some(direct) = &direct {
        Some(item_id(direct)?)
    } else {
        row.as_ref().map(|r| r.0.clone())
    };
    let started = crate::now();
    let access = if let Some(direct) = &direct {
        direct.clone()
    } else if let Some((item, blob)) = &row {
        match cipher.decrypt(blob) {
            Ok(access) => access,
            Err(e) => {
                store.record_run(item, &started, false, None, Some("TOKEN_UNREADABLE"))?;
                return Err(e);
            }
        }
    } else {
        let token = setup.ok_or(missing)?;
        net::simplefin_claim(&decode_token(&token)?).map_err(|e| e.to_string())?
    };
    if id.is_none() {
        id = Some(item_id(&access)?);
    }
    let item = id.unwrap();
    if direct.is_none() && row.is_none() {
        store.upsert_item(
            &json!({"item_id":item,"env":"simplefin","token_item":cipher.encrypt(&access)?}),
        )?;
    }
    let end = today()?;
    let cursor = store.cursor(&item)?;
    let start = cursor
        .as_deref()
        .and_then(|s| Day::parse_iso(s).ok())
        .and_then(|d| d.add_days(-7).ok())
        .unwrap_or(end.add_days(-730).map_err(|e| e.to_string())?);
    let payload = match net::simplefin_get(
        &access,
        "/accounts",
        &[
            ("start-date", start.iso()),
            ("end-date", end.iso()),
            ("pending", "1".into()),
        ],
    ) {
        Ok(payload) => payload,
        Err(e) => {
            store.record_run(&item, &started, false, None, Some("NETWORK"))?;
            return Err(e.to_string());
        }
    };
    let result = if truthy(payload.at("errlist")) || truthy(payload.at("errors")) {
        Err("bridge error".to_string())
    } else {
        sources::simplefin(&payload, &item, &end.iso())
    };
    let Ok(got) = result else {
        store.db.execute("INSERT INTO items(item_id,env,token_item,bank_last_failure) VALUES(?,'simplefin',?,?) ON CONFLICT(item_id) DO UPDATE SET bank_last_failure=excluded.bank_last_failure",params![item,cipher.encrypt(&access)?,crate::now()]).map_err(|e|e.to_string())?;
        store.record_run(&item, &started, false, None, Some("SIMPLEFIN_ERROR"))?;
        return Err("SimpleFIN sent an error or an incomplete response. Try syncing again.".into());
    };
    let transactions = got
        .at("transactions")
        .as_array()
        .cloned()
        .unwrap_or_default();
    let accounts = got.at("accounts").as_array().cloned().unwrap_or_default();
    let known: BTreeSet<_> = views::db::rows(
        &store.db,
        "SELECT transaction_id FROM transactions WHERE item_id=?",
        [&item],
    )
    .map_err(|e| e.to_string())?
    .into_iter()
    .map(|r| r.s("transaction_id").to_string())
    .collect();
    let (mut added, mut modified) = (vec![], vec![]);
    for row in &transactions {
        if known.contains(row.s("transaction_id")) {
            modified.push(row.clone());
        } else {
            added.push(row.clone());
        }
    }
    let ids: BTreeSet<_> = transactions.iter().map(|r| r.s("transaction_id")).collect();
    let account_ids: BTreeSet<_> = got.at("listed_accounts").as_array().into_iter()
        .flatten().filter_map(Value::as_str).collect();
    let mut removed = vec![];
    if !account_ids.is_empty() {
        for row in views::db::rows(&store.db,"SELECT transaction_id,account_id FROM transactions WHERE item_id=? AND pending=1 AND date>=?",params![item,start.iso()]).map_err(|e|e.to_string())?{if account_ids.contains(row.s("account_id"))&&!ids.contains(row.s("transaction_id")){removed.push(row.s("transaction_id").to_string());}}
    }
    let stamp = crate::now();
    store.upsert_item(&json!({"item_id":item,"env":"simplefin","token_item":cipher.encrypt(&access)?,"institution_name":got.at("institution"),"bank_last_success":stamp}))?;
    store.upsert_accounts(&item, &accounts, &stamp)?;
    // Keep the shared history window open after a balance-only read.
    let next = if account_ids.len() == accounts.len() { Some(end.iso()) } else { cursor };
    let counts = store.apply_sync(&item, &added, &modified, &removed, next.as_deref(), false)?;
    store.record_run(&item, &started, true, Some(&counts), None)?;
    Ok(counts)
}
