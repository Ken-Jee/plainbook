use crate::{Result, sources};
use hub_store::hubdb;
use rusqlite::{Connection, params, params_from_iter};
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
        for (table, column) in [
            ("accounts", "mask"),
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
            let b=account.at("balances");for key in ["current","available","limit"]{if !b.at(key).is_null()&&sources::cents(b.at(key)).is_none(){return Err("invalid account balance".into());}}self.db.execute("INSERT OR REPLACE INTO balances VALUES(?,?,?,?,?,?)",params![account.s("account_id"),stamp,sources::cents(b.at("current")).map(|c|c.0),sources::cents(b.at("available")).map(|c|c.0),sources::cents(b.at("limit")).map(|c|c.0),b.at("iso_currency_code").as_str().filter(|s|!s.is_empty()).or_else(||b.at("unofficial_currency_code").as_str())]).map_err(err)?;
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
        let cols=TXN_COLS.join(",");let marks=vec!["?";TXN_COLS.len()+1].join(",");let update=TXN_COLS[1..].iter().map(|c|format!("{c}=excluded.{c}")).collect::<Vec<_>>().join(",");let changed=TXN_COLS[1..].iter().map(|c|format!("transactions.{c} IS NOT excluded.{c}")).collect::<Vec<_>>().join(" OR ");
        let sql=format!("INSERT INTO transactions({cols},updated_at) VALUES({marks}) ON CONFLICT(transaction_id) DO UPDATE SET {update},updated_at=excluded.updated_at WHERE {changed}");
        for(kind,rows)in[("added",added),("modified",modified)]{for row in rows{let mut args:Vec<_>=TXN_COLS.iter().map(|k|sql_value(row.at(k))).collect();args.push(sql_value(&json!(stamp)));let n=self.db.execute(&sql,params_from_iter(args)).map_err(err)?;counts[kind]=json!(counts.i(kind)+n as i64);}}
        for id in removed{let n=self.db.execute("DELETE FROM transactions WHERE transaction_id=? AND item_id=?",params![id,item]).map_err(err)?;counts["removed"]=json!(counts.i("removed")+n as i64);}
        if replace{let keep:BTreeSet<_>=added.iter().chain(modified).map(|r|r.s("transaction_id")).collect();for row in rows(&self.db,"SELECT transaction_id FROM transactions WHERE item_id=?",[item]).map_err(err)?{if !keep.contains(row.s("transaction_id")){self.db.execute("DELETE FROM transactions WHERE transaction_id=?",[row.s("transaction_id")]).map_err(err)?;counts["removed"]=json!(counts.i("removed")+1);}}}
        self.db.execute("UPDATE items SET cursor=? WHERE item_id=?",params![cursor.filter(|s|!s.is_empty()),item]).map_err(err)?;Ok(counts)
    })
    }
    pub fn transaction<T>(&self, f: impl FnOnce() -> Result<T>) -> Result<T> {
        self.db.execute_batch("BEGIN").map_err(err)?;
        let result = f();
        self.db
            .execute_batch(if result.is_ok() { "COMMIT" } else { "ROLLBACK" })
            .map_err(err)?;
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
    let mut txns = got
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
        .ok_or("file: the import file names no account")?;
    let bank = got
        .at("institution")
        .as_str()
        .filter(|s| !s.is_empty())
        .or(institution)
        .unwrap_or("Imported statement");
    let item = format!("imp_{}", &crate::hash(format!("{bank}\0{account}"))[..16]);
    let known: BTreeSet<_> = rows(
        &store.db,
        "SELECT transaction_id FROM transactions WHERE item_id=?",
        [&item],
    )
    .map_err(err)?
    .into_iter()
    .map(|r| r.s("transaction_id").to_string())
    .collect();
    let (mut added, mut modified) = (vec![], vec![]);
    for row in &mut txns {
        row["item_id"] = json!(item);
        if known.contains(row.s("transaction_id")) {
            modified.push(row.clone())
        } else {
            added.push(row.clone())
        }
    }
    let stamp = crate::now();
    store.upsert_item(&json!({"item_id":item,"env":"file","token_item":"","institution_name":bank,"bank_last_success":stamp}))?;
    store.upsert_accounts(&item,&[json!({"account_id":account,"name":bank.chars().take(200).collect::<String>(),"balances":{"current":got.at("balance"),"iso_currency_code":currency}})],&stamp)?;
    let counts = store.apply_sync(&item, &added, &modified, &[], None, false)?;
    Ok((counts, item))
}
