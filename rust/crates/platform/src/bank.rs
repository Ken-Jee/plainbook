use crate::{Result, sources};
use hub_store::hubdb;
use rusqlite::{Connection, OptionalExtension, params, params_from_iter};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
};
use views::{
    db::{rows, sql_value},
    py::{Get, truthy},
};
pub const TXN_COLS: &[&str] = &[
    "transaction_id",
    "account_id",
    "item_id",
    "date",
    "authorized_date",
    "amount_cents",
    "currency",
    "name",
    "merchant_name",
    "pending",
    "pending_transaction_id",
    "category_primary",
    "category_detailed",
    "payment_channel",
    "logo_url",
    "website",
];
/// SimpleFIN allows this many requests in 24 hours.
pub const DAY_REQUESTS: usize = 24;
pub struct Store {
    pub db: Connection,
    pub dir: PathBuf,
}
fn err(e: rusqlite::Error) -> String {
    e.to_string()
}
impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        let dir = path
            .parent()
            .filter(|p| p.is_absolute())
            .ok_or("the data dir must be an absolute path")?;
        hubdb::private_dir(dir).map_err(|e| e.to_string())?;
        hubdb::private_file(path).map_err(|e| e.to_string())?;
        let db = Connection::open(path).map_err(err)?;
        db.execute_batch("PRAGMA foreign_keys=ON;").map_err(err)?;
        db.execute_batch(include_str!("../../hub-store/src/bank-schema.sql"))
            .map_err(err)?;
        // Only rows that predate statement dates get this fallback. A later
        // undated upload must never acquire a date just by reopening the store.
        if !rebuild::store::has_col(&db, "balances", "observed_at").map_err(|e| e.to_string())? {
            db.execute_batch(
                "BEGIN IMMEDIATE;
                 ALTER TABLE balances ADD COLUMN observed_at TEXT;
                 UPDATE balances SET observed_at=date(fetched_at)
                 WHERE current_cents IS NOT NULL AND account_id IN
                    (SELECT account_id FROM accounts JOIN items USING(item_id) WHERE env='file');
                 COMMIT;",
            ).map_err(err)?;
        }
        for (table, column) in [
            ("accounts", "mask"),
            // The days an account has listed its transactions for, without a gap.
            ("accounts", "listed_from"),
            ("accounts", "listed_to"),
            ("transactions", "logo_url"),
            ("transactions", "website"),
        ] {
            if !rebuild::store::has_col(&db, table, column).map_err(|e| e.to_string())? {
                db.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN {column} TEXT"))
                    .map_err(err)?;
            }
        }
        Ok(Self {
            db,
            dir: dir.into(),
        })
    }
    pub fn upsert_item(&self, item: &Value) -> Result<()> {
        self.db.execute("INSERT INTO items(item_id,env,token_item,institution_id,institution_name,item_error_code,bank_last_success,bank_last_failure) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET env=excluded.env,token_item=excluded.token_item,institution_id=excluded.institution_id,institution_name=COALESCE(excluded.institution_name,items.institution_name),item_error_code=excluded.item_error_code,bank_last_success=excluded.bank_last_success,bank_last_failure=excluded.bank_last_failure",params_from_iter(["item_id","env","token_item","institution_id","institution_name","item_error_code","bank_last_success","bank_last_failure"].iter().map(|k|sql_value(item.at(k))))).map_err(err)?;
        Ok(())
    }
    pub fn upsert_accounts(&self, item: &str, accounts: &[Value], stamp: &str) -> Result<()> {
        self.transaction(||{
        for account in accounts{
            let mask=account.at("mask").as_str().filter(|s|(1..=4).contains(&s.chars().count())&&s.chars().all(char::is_alphanumeric));
            self.db.execute("INSERT INTO accounts(account_id,item_id,name,official_name,type,subtype,updated_at,mask) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET name=excluded.name,official_name=excluded.official_name,type=excluded.type,subtype=excluded.subtype,updated_at=excluded.updated_at,mask=excluded.mask",params![account.s("account_id"),item,account.at("name").as_str(),account.at("official_name").as_str(),account.at("type").as_str(),account.at("subtype").as_str(),stamp,mask]).map_err(err)?;
            let b = account.at("balances");
            if b.get("observed_at").is_some() && b.at("current").is_null() {
                continue;
            }
            for key in ["current","available","limit"]{if !b.at(key).is_null()&&sources::cents(b.at(key)).is_none(){return Err("invalid account balance".into());}}self.db.execute("INSERT OR REPLACE INTO balances(account_id,fetched_at,current_cents,available_cents,limit_cents,currency,observed_at) VALUES(?,?,?,?,?,?,?)",params![account.s("account_id"),stamp,sources::cents(b.at("current")).map(|c|c.0),sources::cents(b.at("available")).map(|c|c.0),sources::cents(b.at("limit")).map(|c|c.0),b.at("iso_currency_code").as_str().filter(|s|!s.is_empty()).or_else(||b.at("unofficial_currency_code").as_str()),b.at("observed_at").as_str()]).map_err(err)?;
        }Ok(())
    })
    }
    pub fn cursor(&self, item: &str) -> Result<Option<String>> {
        Ok(self
            .db
            .query_row("SELECT cursor FROM items WHERE item_id=?", [item], |r| {
                r.get(0)
            })
            .unwrap_or(None))
    }
    /// How many requests SimpleFIN got in the last 24 hours, at `at` seconds, and whether the clock can say so.
    /// It can when it never stepped back since the 24th request before this one. Else no step counts for more than
    /// the four hours between two syncs, and a step back takes as much away. There is still room for one request
    /// when all the others are a day away, before or after: a clock that jumps must not stop every sync.
    pub fn requests_today(&self, at: i64) -> Result<(usize, bool)> {
        const SYNC_GAP: i64 = 4 * 3600;
        /// A clock set back by less than this can still count the last 24 hours well enough.
        const CLOCK_SLACK: i64 = 3600;
        let rows = rows(&self.db, "SELECT at,sent FROM simplefin_requests ORDER BY id DESC", []).map_err(err)?;
        let (mut sent, mut before, mut clear) = (vec![], at, true);
        for row in &rows {
            clear &= before - row.i("at") >= -CLOCK_SLACK;
            before = row.i("at");
            if row.i("sent") != 0 {
                sent.push(before);
                if sent.len() == DAY_REQUESTS {
                    break;
                }
            }
        }
        if clear {
            return Ok((sent.iter().filter(|when| at - **when < 86400).count(), true));
        }
        let (mut count, mut total, mut age, mut now) = (0, 0, 0, at);
        for row in &rows {
            age = (age + (now - row.i("at")).clamp(-SYNC_GAP, SYNC_GAP)).max(-SYNC_GAP);
            now = row.i("at");
            total += row.i("sent") as usize;
            if age < 86400 {
                // Nothing newer than this one can be older than a day, whatever its own clock said.
                count = total;
            }
        }
        if sent.iter().all(|when| (at - when).abs() >= 86400) {
            count = count.min(DAY_REQUESTS - 1);
        }
        Ok((count, false))
    }
    /// Written down before the request leaves, so a crash can't forget it. A sync that may not ask is written
    /// down too: only the steps between them show that time goes by.
    pub fn count_request(&self, at: i64, sent: bool) -> Result<()> {
        self.transaction(|| {
            self.db.execute("INSERT INTO simplefin_requests(at,sent) VALUES(?,?)", [at, sent as i64]).map_err(err)?;
            self.db.execute("DELETE FROM simplefin_requests WHERE id <= (SELECT max(id) FROM simplefin_requests) - 1000", []).map_err(err)?;
            Ok(())
        })
    }
    /// The last request never left this computer.
    pub fn forget_request(&self) -> Result<()> {
        self.db.execute("UPDATE simplefin_requests SET sent=0 WHERE id=(SELECT max(id) FROM simplefin_requests)", []).map_err(err)?;
        Ok(())
    }
    /// Holds the bank no longer lists, kept apart so that a charge that comes later can still be matched to one.
    pub fn remember_holds<'a>(&self, went: impl Iterator<Item = &'a Value>, today: &str, back: impl Iterator<Item = &'a str>, oldest: &str) -> Result<()> {
        for h in went {
            self.db.execute("INSERT OR REPLACE INTO simplefin_holds VALUES(?,?,?,?,?,?)", params![h.s("transaction_id"), h.s("account_id"),
                h.s("date"), h.i("amount_cents"), h.at("name").as_str(), today]).map_err(err)?;
        }
        for id in back {
            self.db.execute("DELETE FROM simplefin_holds WHERE transaction_id=?", [id]).map_err(err)?;
        }
        self.db.execute("DELETE FROM simplefin_holds WHERE date<?", [oldest]).map_err(err)?;
        Ok(())
    }
    pub fn apply_sync(
        &self,
        item: &str,
        added: &[Value],
        modified: &[Value],
        removed: &[String],
        cursor: Option<&str>,
        replace: bool,
    ) -> Result<Value> {
        self.transaction(||{
        let stamp=crate::now();let mut counts=json!({"added":0,"modified":0,"removed":0});
        let cols=TXN_COLS.join(",");let marks=vec!["?";TXN_COLS.len()+1].join(",");let update=TXN_COLS[1..].iter().map(|c|format!("{c}=excluded.{c}")).collect::<Vec<_>>().join(",");let differs=|c:&&str|format!("transactions.{c} IS NOT excluded.{c}");let changed=TXN_COLS[1..].iter().map(differs).collect::<Vec<_>>().join(" OR ");
        // A day of purchase that was not known before does not make an old charge new.
        let news=TXN_COLS[1..].iter().filter(|c|**c!="authorized_date").map(differs).collect::<Vec<_>>().join(" OR ");
        let sql=format!("INSERT INTO transactions({cols},updated_at) VALUES({marks}) ON CONFLICT(transaction_id) DO UPDATE SET {update},updated_at=CASE WHEN {news} OR transactions.authorized_date IS NOT NULL THEN excluded.updated_at ELSE transactions.updated_at END WHERE {changed}");
        for(kind,rows)in[("added",added),("modified",modified)]{for row in rows{let mut args:Vec<_>=TXN_COLS.iter().map(|k|sql_value(row.at(k))).collect();args.push(sql_value(&json!(stamp)));let n=self.db.execute(&sql,params_from_iter(args)).map_err(err)?;counts[kind]=json!(counts.i(kind)+n as i64);}}
        for id in removed{let n=self.db.execute("DELETE FROM transactions WHERE transaction_id=? AND item_id=?",params![id,item]).map_err(err)?;counts["removed"]=json!(counts.i("removed")+n as i64);}
        // Without a cursor the bank has not sent its history yet.
        if replace&&cursor.is_some_and(|c|!c.is_empty()){let keep:BTreeSet<_>=added.iter().chain(modified).map(|r|r.s("transaction_id")).collect();for row in rows(&self.db,"SELECT transaction_id FROM transactions WHERE item_id=?",[item]).map_err(err)?{if !keep.contains(row.s("transaction_id")){self.db.execute("DELETE FROM transactions WHERE transaction_id=?",[row.s("transaction_id")]).map_err(err)?;counts["removed"]=json!(counts.i("removed")+1);}}}
        self.db.execute("UPDATE items SET cursor=? WHERE item_id=?",params![cursor.filter(|s|!s.is_empty()),item]).map_err(err)?;Ok(counts)
    })
    }
    pub fn transaction<T>(&self, f: impl FnOnce() -> Result<T>) -> Result<T> {
        // Account and transaction writes can share the enclosing file import.
        if !self.db.is_autocommit() {
            return f();
        }
        self.db.execute_batch("BEGIN IMMEDIATE").map_err(err)?;
        let result = f().and_then(|got| self.db.execute_batch("COMMIT").map_err(err).map(|()| got));
        // A commit that fails can leave the transaction open, and later writes would join it.
        if result.is_err() && !self.db.is_autocommit() {
            let _ = self.db.execute_batch("ROLLBACK");
        }
        result
    }
    pub fn record_run(
        &self,
        item: &str,
        start: &str,
        ok: bool,
        counts: Option<&Value>,
        code: Option<&str>,
    ) -> Result<()> {
        let counts = counts.unwrap_or(&Value::Null);
        let stamp = crate::now();
        self.db.execute("INSERT INTO sync_runs(item_id,started_at,finished_at,ok,added,modified,removed,error_code) VALUES(?,?,?,?,?,?,?,?)",params![item,start,stamp,ok as i64,counts.at("added").as_i64(),counts.at("modified").as_i64(),counts.at("removed").as_i64(),code]).map_err(err)?;
        self.db
            .execute(
                "UPDATE items SET last_sync_at=?,last_sync_ok=?,last_error_code=? WHERE item_id=?",
                params![stamp, ok as i64, code, item],
            )
            .map_err(err)?;
        Ok(())
    }
    pub fn counts(&self) -> Result<Value> {
        let count = |table| {
            self.db
                .query_row(&format!("SELECT count(*) FROM {table}"), [], |r| {
                    r.get::<_, i64>(0)
                })
                .map_err(err)
        };
        Ok(json!({"accounts":count("accounts")?,"transactions":count("transactions")?}))
    }
    pub fn purge_env(&self, env: &str) -> Result<Value> {
        self.transaction(||{let mut counts=json!({});for(table,field)in[("balances","account_id IN (SELECT account_id FROM accounts WHERE item_id IN (SELECT item_id FROM items WHERE env=?))"),("transactions","item_id IN (SELECT item_id FROM items WHERE env=?)"),("accounts","item_id IN (SELECT item_id FROM items WHERE env=?)"),("sync_runs","item_id IN (SELECT item_id FROM items WHERE env=?)"),("items","env=?")]{counts[table]=json!(self.db.execute(&format!("DELETE FROM {table} WHERE {field}"),[env]).map_err(err)?);}Ok(counts)})
    }
}
pub fn load_file(
    store: &Store,
    got: &Value,
    currency: &str,
    institution: Option<&str>,
) -> Result<(Value, String)> {
    let txns = got
        .at("transactions")
        .as_array()
        .cloned()
        .unwrap_or_default();
    if txns.is_empty() {
        return Err("file: the import file has no transactions".into());
    }
    let accounts: BTreeSet<_> = got
        .at("accounts")
        .as_array()
        .into_iter()
        .flatten()
        .filter(|a| truthy(a))
        .filter_map(Value::as_str)
        .collect();
    if accounts.len() > 1 {
        return Err("file: import one account per statement".into());
    }
    let account = accounts
        .into_iter()
        .next()
        .filter(|s| !s.trim().is_empty())
        .ok_or("file: give this account a name and use it for every statement from this account")?;
    if txns.iter().any(|t| t.s("account_id") != account) {
        return Err("file: import one account per statement".into());
    }
    let bank = got
        .at("institution")
        .as_str()
        .filter(|s| !s.is_empty())
        .or(institution)
        .unwrap_or("Imported statement");
    if bank.contains('\0') || account.contains('\0') {
        return Err("file: invalid bank or account".into());
    }
    store.transaction(|| save_statement(store, bank, account, txns, got, currency))
}

const CONFLICT: &str = "file: account records conflict. Save a backup now. Restore a copy from before the mix-up and import the original statements one account at a time.";

// The original spelling is part of both the account and transaction keys.
fn stored_nickname(store: &Store, bank: &str, supplied: &str) -> Result<String> {
    let fold = |s: &str| s.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase();
    let item_for = |s: &str| format!("imp_{}", &crate::hash(format!("{bank}\0{s}"))[..16]);
    let name = fold(supplied);
    let mut found = Vec::new();
    for row in rows(
        &store.db,
        "SELECT item_id, account_id, name FROM accounts JOIN items USING(item_id)
         WHERE env='file' AND institution_name=?",
        [bank],
    ).map_err(err)? {
        let item = row.s("item_id");
        let key = row.s("account_id");
        let original = if item_for(key) == item { key } else { row.s("name") };
        if fold(original) == name && item_for(original) == item {
            if original == supplied {
                return Ok(supplied.to_owned());
            }
            found.push(original.to_owned());
        }
    }
    if found.len() > 1 {
        found.sort();
        return Err(format!("file: this nickname matches more than one account. Type one of these exactly: {}.",
            found.iter().map(|name| format!("“{name}”")).collect::<Vec<_>>().join(", ")));
    }
    Ok(found.pop().unwrap_or_else(|| supplied.to_owned()))
}

fn save_statement(
    store: &Store,
    bank: &str,
    account: &str,
    txns: Vec<Value>,
    got: &Value,
    currency: &str,
) -> Result<(Value, String)> {
    let supplied = account;
    let nickname = got.at("nickname").as_str();
    let stored = nickname.map(|_| stored_nickname(store, bank, supplied)).transpose()?;
    let account = stored.as_deref().unwrap_or(supplied);
    let digest = crate::hash(format!("{bank}\0{account}"));
    let item = format!("imp_{}", &digest[..16]);
    let scope = format!("file_{digest}");
    let existing = rows(
        &store.db,
        "SELECT env, institution_name, account_id FROM items LEFT JOIN accounts USING(item_id) WHERE item_id=?",
        [&item],
    ).map_err(err)?;
    // Keep old keys in place so classifications, notes and receipt links stay valid.
    let dest = match existing.as_slice() {
        [] => scope.as_str(),
        [old] if old.s("env") == "file" && old.s("institution_name") == bank
            && (old.s("account_id") == account || old.s("account_id") == scope) => old.s("account_id"),
        _ => return Err(CONFLICT.into()),
    };
    let conflict: bool = store.db.query_row(
        "SELECT EXISTS(SELECT 1 FROM accounts WHERE account_id=?1 AND item_id<>?2)
         OR EXISTS(SELECT 1 FROM transactions WHERE (account_id=?1 AND item_id<>?2) OR (item_id=?2 AND account_id<>?1))",
        params![dest, item], |r| r.get(0),
    ).map_err(err)?;
    if conflict {
        return Err(CONFLICT.into());
    }
    if txns.iter().any(|t| t.s("currency") != currency)
        || store.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM balances WHERE account_id=?1 AND currency IS NOT ?2
             UNION ALL SELECT 1 FROM transactions WHERE account_id=?1 AND currency IS NOT ?2)",
            params![dest, currency], |r| r.get::<_, bool>(0),
        ).map_err(err)?
    {
        if store.db.query_row(
            "SELECT count(*) > 1 FROM (SELECT currency FROM balances WHERE account_id=?1
             UNION SELECT currency FROM transactions WHERE account_id=?1)",
            [dest], |r| r.get::<_, bool>(0),
        ).map_err(err)? {
            return Err("file: this account has mixed currencies. Save a backup now. Restore a copy from before the mix-up, then import statements in one currency per account.".into());
        }
        return Err("file: the currency does not match this account. Check the statement and account.".into());
    }
    let mut owner = store.db.prepare(
        "SELECT item_id,account_id FROM transactions WHERE transaction_id=?",
    ).map_err(err)?;
    let lookup = |stmt: &mut rusqlite::Statement<'_>, key: &str| {
        stmt.query_row([key], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
            .optional().map_err(err)
    };
    let (mut added, mut modified, mut seen) = (vec![], vec![], BTreeSet::new());
    for mut row in txns {
        let occurrence = row.i("occurrence").max(1);
        let mut reference = row.s("transaction_id").to_owned();
        if supplied != account {
            if let Some(suffix) = reference.strip_prefix(supplied).filter(|s| s.starts_with(':')) {
                reference = format!("{account}{suffix}");
            } else {
                let amount = row.i("amount_cents");
                let cents = if nickname == Some("csv") { amount } else { -amount };
                reference = sources::row_hash(account, row.s("date"), cents, row.at("name"));
                if occurrence > 1 {
                    reference.push_str(&format!(":{occurrence}"));
                }
            }
        }
        let mut key = format!("file_{}", crate::hash(format!("{scope}\0{occurrence}\0{reference}")));
        if dest == account {
            let old: String = reference.chars().take(200).collect();
            if lookup(&mut owner, &old)?.is_some_and(|(id, _)| id == item) {
                let suffix = reference.strip_prefix(account).and_then(|v| v.strip_prefix(':'))
                    .and_then(|v| v.rsplit_once(':')).map(|(_, s)| s);
                if reference.chars().count() >= 200 || suffix.is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())) {
                    return Err("file: a bank reference could match more than one old charge. Use a bank export with unique references and only charges you have not imported yet.".into());
                }
                key = old;
            }
        }
        if !seen.insert(key.clone()) {
            return Err(CONFLICT.into());
        }
        let target = match lookup(&mut owner, &key)? {
            None => &mut added,
            Some((id, aid)) if id == item && aid == dest => &mut modified,
            _ => return Err(CONFLICT.into()),
        };
        row["transaction_id"] = json!(key);
        row["item_id"] = json!(item);
        row["account_id"] = json!(dest);
        target.push(row);
    }
    let stamp = views::dt::Dt::now_utc().isoformat();
    store.upsert_item(&json!({"item_id":item,"env":"file","token_item":"","institution_name":bank,"bank_last_success":stamp}))?;
    let label = if nickname.is_some() || bank == "Imported statement" { account } else { bank };
    // Without a nickname the file itself names the account, mostly by its number: only the end of that is kept.
    let last4 = regex::Regex::new(r"([0-9]{4})\W*$").unwrap().captures(account).filter(|_| nickname.is_none()).map(|c| c[1].to_owned());
    let details = json!({
        "account_id":dest,"name":label.chars().take(200).collect::<String>(),"mask":last4,
        "balances":{"current":got.at("balance"),"observed_at":got.at("observed_at"),"iso_currency_code":currency}
    });
    store.upsert_accounts(&item, std::slice::from_ref(&details), &stamp)?;
    let mut counts = store.apply_sync(&item, &added, &modified, &[], None, false)?;
    if existing.is_empty() {
        counts["new_account"] = details.at("name").clone();
    }
    Ok((counts, item))
}

#[test]
fn a_commit_that_fails_does_not_swallow_the_next_write() {
    let dir = std::env::temp_dir().join(crate::random_token("commit-").unwrap());
    let path = dir.join("bank.sqlite");
    let store = Store::open(&path).unwrap();
    store.db.busy_timeout(std::time::Duration::from_millis(20)).unwrap();
    let write = |id: &str| store.transaction(|| store.db.execute("INSERT INTO source_settings VALUES(?,'plaid','x','now')", [id]).map_err(err));
    // A page that is still reading keeps SQLite from finishing the commit.
    let page = Connection::open(&path).unwrap();
    page.execute_batch("BEGIN; SELECT count(*) FROM items").unwrap();
    page.query_row("SELECT count(*) FROM items", [], |r| r.get::<_, i64>(0)).unwrap();
    assert!(write("first").unwrap_err().contains("locked"));
    page.execute_batch("COMMIT").unwrap();
    write("second").unwrap();
    drop(store);
    let saved: Vec<String> = page.prepare("SELECT * FROM source_settings").unwrap().query_map([], |r| r.get(0)).unwrap().map(|r| r.unwrap()).collect();
    assert_eq!(saved, ["second"]);
    std::fs::remove_dir_all(dir).unwrap();
}
