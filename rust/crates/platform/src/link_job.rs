use crate::{
    Result,
    bank::Store,
    credentials::TokenCipher,
    plaid_source::{Client, Failure},
};
use hub_store::{config::Config, heavylock, hubdb};
use rusqlite::params;
use serde_json::{Value, json};
use std::{
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};
use views::py::{Get, truthy};
pub const MODES: &[&str] = &["add_accounts", "add_bank", "reconnect"];
pub fn opaque(prefix: &str, raw: &str) -> String {
    format!("{prefix}_{}", &crate::hash(format!("mh:{raw}"))[..8])
}
pub fn write_json(path: &Path, payload: &Value) -> Result<()> {
    let dir = path.parent().ok_or("invalid state path")?;
    hubdb::private_dir(dir).map_err(|e| e.to_string())?;
    let temp = dir.join(format!(
        ".{}.{}",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("state"),
        crate::random_token("")?
    ));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temp)
        .map_err(|e| e.to_string())?;
    file.write_all(views::json::dumps_spaced(payload).as_bytes())
        .map_err(|e| e.to_string())?;
    std::fs::rename(&temp, path).map_err(|e| {
        let _ = std::fs::remove_file(&temp);
        e.to_string()
    })
}
/// A small JSON object from `link/`: a regular file of at most 64 KB (see `views::json::read_state`).
pub fn read_json(path: &Path) -> Option<Value> {
    views::json::read_state(path)
}
pub struct Worker {
    pub cfg: Config,
    pub dir: PathBuf,
    pub wait: Duration,
}
impl Worker {
    pub fn new(cfg: Config) -> Result<Self> {
        let dir = cfg.data_dir.join("link");
        hubdb::private_dir(&dir).map_err(|e| e.to_string())?;
        // A Plaid one-time token left by an earlier, finished request must not linger on disk.
        // Requests are claimed only after this, so nothing here belongs to a live one.
        for stale in ["result.json", "exit.json"] {
            let _ = std::fs::remove_file(dir.join(stale));
        }
        Ok(Self {
            cfg,
            dir,
            wait: Duration::from_secs(600),
        })
    }
    fn drop_file(&self, name: &str) {
        let _ = std::fs::remove_file(self.dir.join(name));
    }
    pub fn state(&self, id: &str, state: &str, extra: Value) -> Result<String> {
        let mut payload = json!({"id":id,"state":state,"updated_at":crate::now()});
        if let Some(extra) = extra.as_object() {
            payload.as_object_mut().unwrap().extend(extra.clone());
        }
        write_json(&self.dir.join("state.json"), &payload)?;
        Ok(state.into())
    }
    pub fn once(
        &self,
        poll: Duration,
        mut page: Option<&mut dyn FnMut(&str) -> Result<Value>>,
    ) -> Result<Option<String>> {
        let target = self
            .dir
            .join(format!("request.{}.json", std::process::id()));
        match std::fs::rename(self.dir.join("request.json"), &target) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.to_string()),
        }
        let request = read_json(&target);
        let _ = std::fs::remove_file(target);
        let Some(request) = request.filter(|v| truthy(v)) else {
            return Ok(None);
        };
        let id = request
            .at("id")
            .as_str()
            .map(str::to_string)
            .unwrap_or_else(|| views::py::fstr(request.at("id")));
        if !request.at("id").is_string() || !MODES.contains(&request.s("mode")) {
            return self
                .state(
                    &id,
                    "failed",
                    json!({"error":"the connection request is malformed"}),
                )
                .map(Some);
        }
        let result = self.run(&request, poll, &mut page);
        if crate::STOP.load(std::sync::atomic::Ordering::SeqCst) != 0 {
            return result.map(Some);
        }
        match result {
            Ok(state) => Ok(Some(state)),
            Err(error) => {
                self.drop_file("result.json");
                self.state(
                    &id,
                    "failed",
                    json!({"error":error.chars().take(200).collect::<String>()}),
                )
                .map(Some)
            }
        }
    }
    fn run(
        &self,
        req: &Value,
        poll: Duration,
        page: &mut Option<&mut dyn FnMut(&str) -> Result<Value>>,
    ) -> Result<String> {
        let id = req.s("id");
        let mode = req.s("mode");
        let client = Client::configured(&self.cfg.money_db)?;
        let cipher = TokenCipher::from_env()?;
        let store = Store::open(&self.cfg.money_db)?;
        self.state(id, "preparing", json!({"message":"Preparing Plaid"}))?;
        let token = if mode != "add_bank" {
            let item = req
                .at("item_id")
                .as_str()
                .ok_or("the request names no bank connection")?;
            let blob: Option<String> = store
                .db
                .query_row(
                    "SELECT token_item FROM items WHERE item_id=?",
                    [item],
                    |r| r.get(0),
                )
                .ok();
            Some(cipher.decrypt(&blob.ok_or("that bank connection is not in the bank store")?)?)
        } else {
            None
        };
        let redirect = client.redirect.clone();
        let session = client
            .link_session(
                &opaque("u", self.cfg.data_dir.to_str().ok_or("invalid data path")?),
                token.as_deref(),
                mode == "add_accounts",
                redirect.as_deref(),
            )
            .map_err(|e| e.to_string())?;
        let expires = session
            .at("expiration")
            .as_str()
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| {
                views::dt::Dt::now_utc()
                    .drop_micros()
                    .plus(1800 * 1_000_000)
                    .unwrap()
                    .isoformat()
            });
        self.state(id,"ready",json!({"link_token":session.at("link_token"),"expires_at":expires,"message":if mode!="add_bank"{"Open Plaid to choose accounts"}else{"Open Plaid to pick your bank"}}))?;
        if let Some(page) = page {
            let got = page(session.s("link_token"))?;
            let result = json!({"id":id,"public_token":got.at("public_token"),"institution_id":got.at("institution")});
            return self.finish(req, &result, &client, &cipher, &store);
        }
        let end = Instant::now() + self.wait;
        while Instant::now() < end {
            if crate::STOP.load(std::sync::atomic::Ordering::SeqCst) != 0 {
                return Err("worker stopped".into());
            }
            if let Some(exit) =
                read_json(&self.dir.join("exit.json")).filter(|r| r.at("id") == req.at("id"))
            {
                self.drop_file("exit.json");
                return self.state(
                    id,
                    if truthy(exit.at("error_code")) {
                        "failed"
                    } else {
                        "cancelled"
                    },
                    json!({"error":exit.at("error_code")}),
                );
            }
            if let Some(result) =
                read_json(&self.dir.join("result.json")).filter(|r| r.at("id") == req.at("id"))
            {
                self.drop_file("result.json");
                return self.finish(req, &result, &client, &cipher, &store);
            }
            std::thread::sleep(poll.min(end.saturating_duration_since(Instant::now())));
        }
        for stale in ["result.json", "exit.json"] {
            self.drop_file(stale);
        }
        self.state(
            id,
            "expired",
            json!({"error":"the Plaid window closed; start again"}),
        )
    }
    fn finish(
        &self,
        req: &Value,
        result: &Value,
        client: &Client,
        cipher: &TokenCipher,
        store: &Store,
    ) -> Result<String> {
        let id = req.s("id");
        let mode = req.s("mode");
        let public=result.at("public_token").as_str().filter(|s|regex::Regex::new(r"\Apublic-(sandbox|production)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\z").unwrap().is_match(s)).ok_or("Plaid returned an unexpected public token")?;
        self.state(id, "exchanging", json!({"message":"Saving the connection"}))?;
        let before = store.counts()?.i("accounts");
        let (access, item) = client.exchange(public).map_err(|e| e.to_string())?;
        if mode != "add_bank" && req.at("item_id").as_str() != Some(&item) {
            return Err("Plaid returned a different bank connection than the one you chose".into());
        }
        let save_credential = || -> Result<()> {
            let _held = heavylock::hold(&self.cfg.data_dir, true).map_err(|e| e.to_string())?;
            if mode == "add_bank" {
                store.upsert_item(&json!({"item_id":item,"env":client.env,"token_item":cipher.encrypt(&access)?,"institution_id":result.at("institution_id"),"institution_name":result.at("institution_name")}))
            } else {
                store
                    .db
                    .execute(
                        "UPDATE items SET token_item=? WHERE item_id=?",
                        params![cipher.encrypt(&access)?, item],
                    )
                    .map_err(|e| e.to_string())?;
                Ok(())
            }
        };
        save_credential()?;
        let mut info = json!({});
        let fetched = (|| -> std::result::Result<(Vec<Value>, Value), Failure> {
            info = client.post("/item/get", &json!({"access_token":access}))?;
            let accounts = client
                .post("/accounts/get", &json!({"access_token":access}))?
                .at("accounts")
                .as_array()
                .cloned()
                .unwrap_or_default();
            self.state(id, "syncing", json!({"message":"Pulling your accounts"}))?;
            let cursor = store.cursor(&item)?;
            let changes = client.changes(&access, cursor.as_deref(), &item)?;
            Ok((accounts, changes))
        })();
        let item_info = || -> Result<Value> {
            let bank = info.at("item");
            let status = info.at("status").at("transactions");
            let fallback = |a: &Value, b: &Value| if truthy(a) { a.clone() } else { b.clone() };
            Ok(
                json!({"item_id":item,"env":client.env,"token_item":cipher.encrypt(&access)?,"institution_id":fallback(bank.at("institution_id"),result.at("institution_id")),"institution_name":fallback(bank.at("institution_name"),result.at("institution_name")),"item_error_code":bank.at("error").at("error_code"),"bank_last_success":status.at("last_successful_update"),"bank_last_failure":status.at("last_failed_update")}),
            )
        };
        let (accounts, changes) = match fetched {
            Ok(values) => values,
            Err(error) => {
                let _held = heavylock::hold(&self.cfg.data_dir, true).map_err(|e| e.to_string())?;
                if mode == "add_bank" {
                    store.upsert_item(&item_info()?)?;
                } else {
                    store
                        .db
                        .execute(
                            "UPDATE items SET token_item=? WHERE item_id=?",
                            params![cipher.encrypt(&access)?, item],
                        )
                        .map_err(|e| e.to_string())?;
                }
                let kind = match &error {
                    Failure::Net(crate::net::Error::Plaid { .. }) => "PlaidError",
                    Failure::Net(_) => "NetError",
                    Failure::Token => "TokenError",
                    Failure::Data(_) => "RuntimeError",
                };
                store.record_run(&item, &crate::now(), false, None, Some(kind))?;
                return Err(error.to_string());
            }
        };
        let counts = {
            let _held = heavylock::hold(&self.cfg.data_dir, true).map_err(|e| e.to_string())?;
            store.upsert_item(&item_info()?)?;
            store.upsert_accounts(&item, &accounts, &crate::now())?;
            let current = store.cursor(&item)?;
            let added = changes.at("added").as_array().cloned().unwrap_or_default();
            let modified = changes
                .at("modified")
                .as_array()
                .cloned()
                .unwrap_or_default();
            let removed = changes
                .at("removed")
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect::<Vec<_>>();
            let counts = store.apply_sync(
                &item,
                &added,
                &modified,
                &removed,
                changes.at("cursor").as_str(),
                current.is_none(),
            )?;
            store.record_run(&item, &crate::now(), true, Some(&counts), None)?;
            counts
        };
        let after = store.counts()?.i("accounts");
        self.state(id,"done",json!({"message":"Connected","result":{"item":opaque("c",&item),"accounts_before":before,"accounts_after":after,"new_accounts":after-before,"transactions_added":counts.at("added")}}))
    }
}
