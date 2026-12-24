use crate::{Result, bank::Store, credentials::TokenCipher, net, sources};
use indexmap::IndexMap;
use serde_json::{Value, json};
use std::{io::Write, os::unix::fs::OpenOptionsExt, path::Path};
use std::collections::{BTreeSet, HashSet};
use std::time::{Duration, Instant};
use views::py::Get;

const MAX_SYNC_PAGES: usize = 1000;
const MAX_SYNC_TIME: Duration = Duration::from_secs(300);

pub struct Client {
    pub env: String,
    client: String,
    secret: String,
    pub redirect: Option<String>,
}
impl Client {
    /// The sync process's own Plaid settings, else the ones saved in the app.
    pub fn configured(path: &Path) -> Result<Self> {
        if crate::setup::env_kind("plaid") || !crate::setup::stored_kinds(path).iter().any(|k| k == "plaid") {
            return Self::from_env();
        }
        let saved = crate::setup::load(&Store::open(path)?, &TokenCipher::from_env()?, "plaid")?;
        let Some(saved) = saved else { return Self::from_env() };
        Ok(Self {
            env: saved.s("env").to_string(),
            client: saved.s("client_id").to_string(),
            secret: saved.s("secret").to_string(),
            redirect: saved.at("redirect_uri").as_str().filter(|s| !s.is_empty()).map(str::to_string),
        })
    }
    pub fn from_env() -> Result<Self> {
        let env = std::env::var("PLAID_ENV")
            .ok()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "sandbox".into());
        let client = std::env::var("PLAID_CLIENT_ID").unwrap_or_default();
        if !["sandbox", "production"].contains(&env.as_str())
            || !regex::Regex::new(r"\A[0-9a-f]{24}\z")
                .unwrap()
                .is_match(&client)
        {
            return Err(
                "plaid: env and 24-character PLAID_CLIENT_ID must be set in the sync process"
                    .into(),
            );
        }
        let redirect = std::env::var("PLAID_REDIRECT_URI").ok().filter(|s| !s.is_empty());
        if let Some(redirect) = &redirect {
            if !redirect.is_empty()
                && !regex::Regex::new(r"\Ahttps://[a-z0-9.-]+(:[0-9]{2,5})?/[A-Za-z0-9/_.-]*\z")
                    .unwrap()
                    .is_match(&redirect)
            {
                return Err("plaid: redirect_uri must be an https URL with a path".into());
            }
        }
        let secret = crate::secret("PLAID_SECRET")?
            .ok_or("plaid: set PLAID_SECRET (or PLAID_SECRET_FILE) in the sync process")?;
        Ok(Self {
            env,
            client,
            secret,
            redirect,
        })
    }
    pub fn post(&self, path: &str, body: &Value) -> net::Result<Value> {
        net::plaid_post(&self.env, path, body, &self.client, &self.secret)
    }
    pub fn link_session(
        &self,
        user: &str,
        token: Option<&str>,
        selection: bool,
        redirect: Option<&str>,
    ) -> net::Result<Value> {
        let mut body = json!({"client_name":"Plainbook","language":"en","country_codes":["US"],"user":{"client_user_id":user}});
        if let Some(redirect) = redirect.filter(|s| !s.is_empty()) {
            body["redirect_uri"] = json!(redirect);
        }
        if let Some(token) = token.filter(|s| !s.is_empty()) {
            body["access_token"] = json!(token);
            if selection {
                body["update"] = json!({"account_selection_enabled":true});
            }
        } else {
            body["products"] = json!(["transactions"]);
            body["transactions"] = json!({"days_requested":730});
        }
        let result = self.post("/link/token/create", &body)?;
        Ok(json!({"link_token":result.at("link_token"),"expiration":result.at("expiration")}))
    }
    pub fn exchange(&self, public: &str) -> net::Result<(String, String)> {
        let result = self.post(
            "/item/public_token/exchange",
            &json!({"public_token":public}),
        )?;
        Ok((result.s("access_token").into(), result.s("item_id").into()))
    }
    pub(crate) fn item(&self, token: &str, item: &str) -> std::result::Result<Value, Failure> {
        let info = self.post("/item/get", &json!({"access_token":token}))?;
        if info.at("item").at("item_id").as_str() != Some(item) {
            return Err(Failure::Incomplete);
        }
        Ok(info)
    }

    pub(crate) fn accounts(&self, token: &str) -> std::result::Result<Vec<Value>, Failure> {
        let response = self.post("/accounts/get", &json!({"access_token":token}))?;
        let accounts = sources::rows(&response, "accounts").map_err(|_| Failure::Incomplete)?;
        for account in accounts {
            let balances = account.at("balances");
            if sources::required(account, "account_id").is_err() || balances.get("current").is_none() {
                return Err(Failure::Incomplete);
            }
            for key in ["current", "available", "limit"] {
                if !balances.at(key).is_null() && sources::bank_amount(balances.at(key)).is_err() {
                    return Err(Failure::Incomplete);
                }
            }
        }
        Ok(accounts.to_vec())
    }

    pub fn changes(
        &self,
        token: &str,
        cursor: Option<&str>,
        item: &str,
    ) -> std::result::Result<Value, Failure> {
        read_changes(cursor, item, MAX_SYNC_PAGES, Instant::now() + MAX_SYNC_TIME, |cur| {
            let mut body = json!({"access_token":token,"count":500});
            if let Some(cursor) = cur.filter(|s| !s.is_empty()) {
                body["cursor"] = json!(cursor);
            }
            self.post("/transactions/sync", &body)
        })
    }
}

fn read_changes(
    cursor: Option<&str>,
    item: &str,
    mut pages_left: usize,
    deadline: Instant,
    mut fetch: impl FnMut(Option<&str>) -> net::Result<Value>,
) -> std::result::Result<Value, Failure> {
    let rows = |found: IndexMap<String, Value>| found.into_values().collect::<Vec<_>>();
    let mut restarts = 0;
    'restart: loop {
        let (mut added, mut modified, mut removed) = (IndexMap::<String, Value>::new(), IndexMap::<String, Value>::new(), BTreeSet::new());
        let mut current = cursor.map(str::to_owned);
        let mut seen: HashSet<_> = current.iter().cloned().collect();
        loop {
            if pages_left == 0 || Instant::now() >= deadline {
                return Err(Failure::Incomplete);
            }
            pages_left -= 1;
            let page = match fetch(current.as_deref()) {
                Err(e) if e.code() == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION" && restarts < 3 => {
                    restarts += 1;
                    continue 'restart;
                }
                result => result?,
            };
            let more = page.at("has_more").as_bool().ok_or(Failure::Incomplete)?;
            let list = |key| sources::rows(&page, key).map_err(|_| Failure::Incomplete);
            let (new, changed, deleted) = (list("added")?, list("modified")?, list("removed")?);
            // A quiet final page may return the cursor we already have.
            let quiet = !more && new.is_empty() && changed.is_empty() && deleted.is_empty();
            if quiet && current.as_deref().is_none_or(str::is_empty) && page.at("next_cursor") == "" && Instant::now() < deadline {
                // A new bank whose history is not ready yet. The next sync asks again.
                return Ok(json!({"added":rows(added),"modified":rows(modified),"removed":removed,
                    "cursor":null,"restarts":restarts,"status":page.at("transactions_update_status")}));
            }
            let next = sources::required(&page, "next_cursor").map_err(|_| Failure::Incomplete)?;
            if Instant::now() >= deadline
                || (!seen.insert(next.to_owned()) && !(quiet && current.as_deref() == Some(next)))
            {
                return Err(Failure::Incomplete);
            }
            // The latest word on a charge wins, also when it goes and comes back.
            for (rows, first) in [(new, true), (changed, false)] {
                for row in rows {
                    let (id, row) = (row.s("transaction_id").to_owned(), sources::plaid_transaction(row, item).map_err(|_| Failure::Incomplete)?);
                    removed.remove(&id);
                    added.shift_remove(&id);
                    modified.shift_remove(&id);
                    if first { &mut added } else { &mut modified }.insert(id, row);
                }
            }
            for row in deleted {
                let id = sources::required(row, "transaction_id").map_err(|_| Failure::Incomplete)?;
                removed.insert(id.to_owned());
            }
            if !more {
                return Ok(json!({"added":rows(added),"modified":rows(modified),"removed":removed,
                    "cursor":next,"restarts":restarts,"status":page.at("transactions_update_status")}));
            }
            current = Some(next.to_owned());
        }
    }
}
pub enum Failure {
    Incomplete,
    Token,
    Net(net::Error),
    Data(String),
}
impl From<net::Error> for Failure {
    fn from(e: net::Error) -> Self {
        Self::Net(e)
    }
}
impl From<String> for Failure {
    fn from(e: String) -> Self {
        Self::Data(e)
    }
}
impl std::fmt::Display for Failure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Incomplete => f.write_str("Plaid sent an incomplete response. Try syncing again."),
            Self::Token => f.write_str("the stored bank credential cannot be opened with this key"),
            Self::Net(e) => write!(f, "{e}"),
            Self::Data(e) => f.write_str(e),
        }
    }
}
fn values(value: &Value, key: &str) -> Vec<Value> {
    value.at(key).as_array().cloned().unwrap_or_default()
}
pub fn one(
    client: &Client,
    cipher: &TokenCipher,
    store: &Store,
    item: &str,
    blob: &str,
    start: &str,
) -> std::result::Result<Value, Failure> {
    let token = cipher.decrypt(blob).map_err(|_| Failure::Token)?;
    let info = client.item(&token, item)?;
    let accounts = client.accounts(&token)?;
    let cursor = store.cursor(item)?;
    let changes = client.changes(&token, cursor.as_deref(), item)?;
    let bank = info.at("item");
    let status = info.at("status").at("transactions");
    let counts = store.transaction(|| {
    store.upsert_item(&json!({"item_id":item,"env":client.env,"token_item":blob,"institution_id":bank.at("institution_id"),"institution_name":bank.at("institution_name"),"item_error_code":bank.at("error").at("error_code"),"bank_last_success":status.at("last_successful_update"),"bank_last_failure":status.at("last_failed_update")}))?;
    store.upsert_accounts(item, &accounts, &crate::now())?;
    let removed = values(&changes, "removed")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect::<Vec<_>>();
    store.apply_sync(
        item,
        &values(&changes, "added"),
        &values(&changes, "modified"),
        &removed,
        changes.at("cursor").as_str(),
        cursor.is_none(),
    )
    })?;
    store.record_run(item, start, true, Some(&counts), None)?;
    Ok(counts)
}
fn save_failure(
    store: &Store,
    path: &str,
    status: u16,
    info: &Value,
    known: &[&str],
) -> Result<()> {
    let dir = store.dir.join("failed");
    hub_store::hubdb::private_dir(&dir).map_err(|e| e.to_string())?;
    let now = std::time::SystemTime::now();
    for entry in std::fs::read_dir(&dir)
        .map_err(|e| e.to_string())?
        .flatten()
    {
        if entry.path().is_file()
            && entry
                .metadata()
                .ok()
                .and_then(|m| m.modified().ok())
                .and_then(|t| now.duration_since(t).ok())
                .is_some_and(|d| d.as_secs() > 7 * 86400)
        {
            std::fs::remove_file(entry.path()).map_err(|e| e.to_string())?;
        }
    }
    let stamp = crate::now().replace(['-', ':'], "").replace("+0000", "");
    let file = dir.join(format!(
        "{}-{}.json",
        stamp.get(..15).unwrap_or(&stamp),
        path.trim_matches('/').replace('/', "_")
    ));
    let mut payload = info.clone();
    payload["endpoint"] = json!(path);
    payload["status"] = json!(status);
    let raw = net::redact(&crate::agents::canonical(&payload), known);
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(file)
        .map_err(|e| e.to_string())?;
    writeln!(file, "{raw}").map_err(|e| e.to_string())
}
pub fn sync(path: &Path) -> Result<Value> {
    let client = Client::configured(path)?;
    let cipher = TokenCipher::from_env()?;
    let store = Store::open(path)?;
    let items = views::db::rows(
        &store.db,
        "SELECT item_id,env,token_item FROM items WHERE env=? ORDER BY item_id",
        [&client.env],
    )
    .map_err(|e| e.to_string())?;
    let mut total = json!({"added":0,"modified":0,"removed":0});
    let mut failed = vec![];
    for item in &items {
        let start = crate::now();
        let id = item.s("item_id");
        let blob = item.s("token_item");
        match one(&client, &cipher, &store, id, blob, &start) {
            Ok(counts) => {
                for key in ["added", "modified", "removed"] {
                    total[key] = json!(total.i(key) + counts.i(key));
                }
            }
            Err(Failure::Incomplete) => {
                store.record_run(id, &start, false, None, Some("INCOMPLETE_RESPONSE"))?;
                failed.push("INCOMPLETE_RESPONSE".to_string());
            }
            Err(Failure::Token) => {
                store.record_run(id, &start, false, None, Some("TOKEN_UNREADABLE"))?;
                failed.push("TOKEN_UNREADABLE".to_string());
            }
            Err(Failure::Net(error)) => {
                let code = error.code().to_string();
                if let net::Error::Plaid { status, info, path } = &error {
                    let token = cipher.decrypt(blob).unwrap_or_default();
                    save_failure(
                        &store,
                        path,
                        *status,
                        info,
                        &[&client.client, &client.secret, &token],
                    )?;
                }
                store.record_run(id, &start, false, None, Some(&code))?;
                failed.push(code);
            }
            Err(Failure::Data(error)) => {
                // Nothing of this bank was saved. The next bank may still work.
                store.record_run(id, &start, false, None, Some("SAVE_FAILED")).map_err(|_| error)?;
                failed.push("SAVE_FAILED".to_string());
            }
        }
    }
    if !items.is_empty() && failed.len() == items.len() {
        return Err(format!(
            "plaid: every bank connection failed ({}); nothing was updated",
            failed[0]
        ));
    }
    Ok(total)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_complete_pages_with_advancing_cursors_can_commit() {
        let page = |next, more| json!({"added":[],"modified":[],"removed":[],"has_more":more,"next_cursor":next});
        let read = |pages: Vec<Value>, limit, time| {
            let mut pages = pages.into_iter();
            read_changes(Some("a"), "i", limit, Instant::now() + time, |_| Ok(pages.next().unwrap()))
        };
        let ok = |pages| read(pages, 3, MAX_SYNC_TIME).is_ok();
        assert!(ok(vec![page("a", false)]));
        assert!(ok(vec![page("b", true), page("c", false)]));
        assert!(!ok(vec![page("a", true)]));
        assert!(!ok(vec![page("b", true), page("a", true)]));
        assert!(!ok(vec![page("b", true), json!({})]));
        for key in ["added", "modified", "removed", "has_more", "next_cursor"] {
            let mut bad = page("b", false);
            bad.as_object_mut().unwrap().remove(key);
            assert!(!ok(vec![bad]));
        }
        assert!(!ok(vec![page("", false)]));
        let first = |page: Value| read_changes(None, "i", 3, Instant::now() + MAX_SYNC_TIME, |_| Ok(page.clone()));
        assert!(first(page("", false)).is_ok_and(|got| got["cursor"].is_null()), "a new bank's history is not ready");
        assert!(first(page("", true)).is_err());
        assert!(read(vec![page("b", true)], 1, MAX_SYNC_TIME).is_err());
        assert!(read(vec![], 3, Duration::ZERO).is_err());
    }

    #[test]
    fn a_charge_removed_on_one_page_and_added_on_a_later_one_is_kept() {
        let row = |id: &str| json!({"transaction_id":id,"account_id":"a","date":"2030-06-01","amount":4});
        let mut pages = vec![
            json!({"added":[],"modified":[],"removed":[row("t"),row("u")],"has_more":true,"next_cursor":"b"}),
            json!({"added":[row("t")],"modified":[],"removed":[],"has_more":false,"next_cursor":"c"}),
        ].into_iter();
        let got = read_changes(Some("a"), "i", 3, Instant::now() + MAX_SYNC_TIME, |_| Ok(pages.next().unwrap())).ok().unwrap();
        assert_eq!((got["removed"].clone(), got["added"][0]["transaction_id"].clone()), (json!(["u"]), json!("t")));
    }

    #[test]
    fn a_charge_changed_removed_and_added_again_ends_with_the_last_amount() {
        let row = |amount: i64| json!([{"transaction_id":"t","account_id":"a","date":"2030-06-01","amount":amount}]);
        let page = |key: &str, rows: Value, next: &str| {
            let mut page = json!({"added":[],"modified":[],"removed":[],"has_more":next != "z","next_cursor":next});
            page[key] = rows;
            page
        };
        let mut pages = vec![page("modified", row(13), "b"), page("removed", row(13), "c"), page("added", row(40), "z")].into_iter();
        let got = read_changes(Some("a"), "i", 3, Instant::now() + MAX_SYNC_TIME, |_| Ok(pages.next().unwrap())).ok().unwrap();
        assert_eq!((&got["modified"], &got["removed"], &got["added"][0]["amount_cents"]), (&json!([]), &json!([]), &json!(4000)));
    }
}
