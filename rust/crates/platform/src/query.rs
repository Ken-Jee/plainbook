use crate::agents::{Scope, alias, mask, scopes};
use money_core::{Cents, Day};
use rebuild::py::FastIndexMap;
use rusqlite::{Connection, params_from_iter};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};
use views::py::{Get, fstr, truthy};
use views::tax::Taxonomy;

#[derive(Debug)]
pub struct Error {
    pub status: u16,
    pub message: String,
}
impl Error {
    pub fn denied(message: impl Into<String>) -> Self {
        Self {
            status: 403,
            message: message.into(),
        }
    }
}
impl From<String> for Error {
    fn from(message: String) -> Self {
        Self {
            status: 400,
            message,
        }
    }
}
impl From<&str> for Error {
    fn from(message: &str) -> Self {
        message.to_string().into()
    }
}
impl From<rusqlite::Error> for Error {
    fn from(_: rusqlite::Error) -> Self {
        Self {
            status: 500,
            message: "the query failed".into(),
        }
    }
}
impl From<rebuild::Error> for Error {
    fn from(e: rebuild::Error) -> Self {
        Self {
            status: 500,
            message: e.to_string(),
        }
    }
}
impl From<money_core::CentsOverflow> for Error {
    fn from(_: money_core::CentsOverflow) -> Self {
        Self {
            status: 500,
            message: "amount overflow".into(),
        }
    }
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}
impl std::error::Error for Error {}
pub type Result<T> = std::result::Result<T, Error>;

fn sql(conn: &Connection, statement: &str, args: &[Value]) -> Result<Vec<Value>> {
    Ok(views::db::rows(
        conn,
        statement,
        params_from_iter(args.iter().map(views::db::sql_value)),
    )?
    .into_iter()
    .map(Value::Object)
    .collect())
}
fn keyed(rows: Vec<Value>, key: &str) -> FastIndexMap<String, Value> {
    rows.into_iter()
        .map(|r| (r.s(key).to_string(), r))
        .collect()
}
fn text_arg<'a>(args: &'a Value, key: &str, max: usize) -> Result<Option<&'a str>> {
    let value = args.at(key);
    if value.is_null() {
        return Ok(None);
    }
    let s = value
        .as_str()
        .filter(|s| s.chars().count() <= max)
        .ok_or_else(|| Error::from(format!("{key} must be text of at most {max} characters")))?;
    Ok(Some(s))
}
fn date_arg<'a>(args: &'a Value, key: &str) -> Result<Option<&'a str>> {
    let Some(s) = text_arg(args, key, 10)? else {
        return Ok(None);
    };
    if s.len() != 10 || Day::parse_iso(s).is_err() {
        return Err(format!("{key} must be YYYY-MM-DD").into());
    }
    Ok(Some(s))
}
fn sum<'a>(rows: impl IntoIterator<Item = &'a Value>, f: impl Fn(&Value) -> i64) -> Result<i64> {
    Ok(rows
        .into_iter()
        .try_fold(Cents::ZERO, |n, r| n.checked_add(Cents(f(r))))?
        .0)
}
fn untrusted(row: &Value, keys: &[&str]) -> Value {
    Value::Object(
        keys.iter()
            .filter(|k| truthy(row.at(k)))
            .map(|k| ((*k).to_string(), row.at(k).clone()))
            .collect(),
    )
}

fn label(value: &Value) -> Value {
    if truthy(value) { json!({"label": value}) } else { json!({}) }
}
/// One bill inside safe to spend; its name came from a bank or the user, so it stays untrusted. Twin of query._due.
fn due(b: &Value) -> Value {
    json!({"date": b.at("date"), "amount_cents": b.at("amount_cents"), "bill_cents": b.at("bill_cents"),
        "covered_cents": if truthy(b.at("covered_cents")) { b.at("covered_cents").clone() } else { json!(0) },
        "late": truthy(b.at("late")), "estimate": truthy(b.at("estimate")), "untrusted": label(b.at("merchant"))})
}
/// Twin of query._planned.
fn planned(r: &Value) -> Value {
    json!({"date": r.at("date"), "amount_cents": r.at("amount_cents"), "kind": r.at("kind"), "category": r.at("category"),
        "late": truthy(r.at("late")), "estimate": truthy(r.at("estimate")) || truthy(r.at("uncertain")),
        "untrusted": label(r.at("label"))})
}
fn complete(v: &Value) -> bool {
    v.at("complete") != &json!(false)
}
fn or_zero(v: &Value) -> Value {
    if v.is_null() { json!(0) } else { v.clone() }
}
fn each(v: &Value, f: fn(&Value) -> Value) -> Value {
    Value::Array(v.as_array().into_iter().flatten().map(f).collect())
}

/// The day a grant's dates are checked against for a bill the person added.
fn listed_on(b: &Value) -> Option<&str> {
    let next = b.at("next_date").as_str().filter(|s| !s.is_empty());
    next.or_else(|| b.at("created_at").as_str().and_then(|s| s.get(..10)))
}

/// Date, then list bills by number, then bank bills by key.
pub fn bill_sort_key(item: &Value, date_key: &str) -> (String, i64, String) {
    let id = item.at("id");
    (
        item.at(date_key).as_str().unwrap_or("9999-12-31").to_string(),
        id.as_i64().unwrap_or(0),
        id.as_str().unwrap_or("").to_string(),
    )
}

pub struct Query<'a> {
    pub hub: &'a Connection,
    pub bank: &'a Connection,
    pub tax: Taxonomy,
    pub today: Day,
    pub grant: Vec<Scope>,
    ids: std::cell::OnceCell<Vec<String>>,
    /// The running app, which keeps its finished rows until something changes. A quick command builds its own.
    app: Option<&'a dyn views::Source>,
    finished: std::cell::OnceCell<std::sync::Arc<views::View>>,
}

impl<'a> Query<'a> {
    pub fn new(
        hub: &'a Connection,
        bank: &'a Connection,
        grant: &Value,
        today: Day,
    ) -> Result<Self> {
        Ok(Self {
            hub,
            bank,
            tax: Taxonomy::load(hub)?,
            today,
            grant: scopes(grant)?,
            ids: std::cell::OnceCell::new(),
            app: None,
            finished: std::cell::OnceCell::new(),
        })
    }
    pub fn of_app(mut self, app: &'a dyn views::Source) -> Self {
        self.app = Some(app);
        self
    }
    fn account_ids(&self) -> &[String] {
        self.ids.get_or_init(|| {
            let ids = self.bank.prepare("SELECT account_id FROM accounts")
                .and_then(|mut stmt| stmt.query_map([], |r| r.get(0))?.collect());
            ids.unwrap_or_default()
        })
    }
    /// The masked id for an account: distinct for every account and the same on every call.
    pub fn masked_id(&self, account: &str) -> String {
        if account == rebuild::entries::ENTRY_ACCOUNT {
            return account.into();
        }
        alias(account, self.account_ids())
    }
    fn granted(&self, kind: &str, mode: &str) -> Result<Vec<&Scope>> {
        let found: Vec<_> = self
            .grant
            .iter()
            .filter(|s| s.data_type == kind && s.mode == mode)
            .collect();
        if found.is_empty() {
            return Err(Error::denied(format!("no {kind} {mode} grant")));
        }
        Ok(found)
    }
    fn redaction(
        &self,
        scopes: &[&Scope],
        account: Option<&str>,
        date: Option<&str>,
    ) -> Result<&'static str> {
        let hits: Vec<_> = scopes
            .iter()
            .filter(|s| s.matches(&s.data_type, &s.mode, account, date))
            .collect();
        if hits.is_empty() {
            return Err(Error::denied("that row is outside this token's grant"));
        }
        Ok(if hits.iter().all(|s| s.redaction == "full") {
            "full"
        } else {
            "masked"
        })
    }
    fn account<'b>(&self, value: Option<&'b str>, scopes: &[&Scope]) -> Result<Option<&'b str>> {
        let Some(account) = value else {
            return Ok(None);
        };
        let account = account.trim();
        if account.is_empty() || account.chars().count() > 120 {
            return Err("account must be an account id".into());
        }
        if scopes.iter().all(|s| s.redaction != "full") {
            return Err(Error::denied(
                "an account filter requires a full-redaction grant",
            ));
        }
        if !scopes
            .iter()
            .any(|s| s.accounts.is_empty() || s.accounts.iter().any(|a| a == account))
        {
            return Err(Error::denied("that account is outside this token's grant"));
        }
        if !self.bank.query_row(
            "SELECT EXISTS(SELECT 1 FROM accounts WHERE account_id=?)",
            [account],
            |r| r.get::<_, bool>(0),
        )? {
            return Err("no such account".into());
        }
        Ok(Some(account))
    }
    /// The app's finished rows, newest first, and the accounts its totals leave out for their currency, with their rows.
    fn finished(&self) -> Result<(&[Value], &BTreeSet<String>, &[Value])> {
        let stores = rebuild::Stores { money: self.bank, hub: self.hub };
        if self.finished.get().is_none() {
            let view = match self.app {
                Some(app) => app.view().map_err(|_| Error { status: 500, message: "the query failed".into() })?,
                None => {
                    let txns = Value::Array(rebuild::finished_rows(&stores, self.today)?);
                    let data = [("as_of".into(), json!(self.today.iso())), ("txns".into(), txns)].into_iter().collect();
                    views::View::from_value(Value::Object(data), self.hub)?.into()
                }
            };
            let _ = self.finished.set(view);
        }
        let view = self.finished.get().expect("set above");
        if view.outside.get().is_none() {
            let _ = view.outside.set(rebuild::outside_rows(&stores, self.today)?);
        }
        let (accounts, others) = view.outside.get().expect("set above");
        Ok((view.d.at("txns").as_array().map_or(&[], Vec::as_slice), accounts, others))
    }
    /// The app's finished rows that this grant and these filters cover, newest first, without the accounts that its
    /// totals leave out.
    fn dollar_rows(&self, kind: &str, args: &Value) -> Result<Vec<&Value>> {
        let (rows, outside, _) = self.finished()?;
        let found = self.covered(rows, kind, args)?;
        if args.at("account").as_str().is_some_and(|a| outside.contains(a.trim())) {
            return Err("Totals need transactions in USD. Choose a USD account.".into());
        }
        Ok(found)
    }
    fn covered<'b>(&self, rows: &'b [Value], kind: &str, args: &Value) -> Result<Vec<&'b Value>> {
        let from = date_arg(args, "from")?;
        let to = date_arg(args, "to")?;
        let text = text_arg(args, "query", 200)?.map(|s| views::search::plain(s.trim())).filter(|s| !s.is_empty());
        let category = text_arg(args, "category", 80)?;
        let scopes = self.granted(kind, "read")?;
        let account = self.account(text_arg(args, "account", 120)?, &scopes)?;
        if from.zip(to).is_some_and(|(a, b)| a > b) {
            return Err("from is after to".into());
        }
        if category.is_some_and(|c| c.trim().is_empty()) {
            return Err("category must be text of at most 80 characters".into());
        }
        let nodes = category.map(|c| {
            let wanted = self.tax.normalise(Some(c));
            if self.tax.has(&wanted) { self.tax.descendants(&wanted) } else { vec![wanted] }
        });
        // Newest first, so the days asked for are one stretch.
        let start = to.map_or(0, |d| rows.partition_point(|r| r.s("date") > d));
        let end = from.map_or(rows.len(), |d| rows.partition_point(|r| r.s("date") >= d));
        Ok(rows[start..end]
            .iter()
            .filter(|r| {
                let (id, date) = (r.s("account_id"), r.s("date"));
                account.is_none_or(|a| id == a)
                    && nodes.as_ref().is_none_or(|n| n.iter().any(|c| c == r.s("category")))
                    && text.as_ref().is_none_or(|t| ["name", "merchant_name"].iter().any(|k| views::search::plain(r.s(k)).contains(t)))
                    && scopes.iter().any(|s| s.matches(kind, "read", Some(id), Some(date)))
            })
            .collect())
    }
    pub fn assert_transaction(&self, id: &str) -> Result<()> {
        if id.is_empty() || id.chars().count() > 200 {
            return Err("transaction_id must be text of at most 200 characters".into());
        }
        let row = sql(
            self.bank,
            "SELECT account_id,date FROM transactions WHERE transaction_id=?",
            &[json!(id)],
        )?
        .into_iter()
        .next()
        .ok_or_else(|| Error::from("no such transaction"))?;
        let scopes = self.granted("transactions", "write")?;
        self.redaction(
            &scopes,
            row.at("account_id").as_str(),
            row.at("date").as_str(),
        )
        .map(|_| ())
    }
    pub fn accounts(&self, kind: &str, filter: Option<&str>) -> Result<Value> {
        let scopes = self.granted(kind, "read")?;
        let filter = self.account(filter, &scopes)?;
        let rows = rebuild::classified_accounts(self.bank, self.hub)?;
        let mut items = Vec::new();
        let mut valued = Vec::new();
        for row in rows {
            if filter.is_some_and(|a| row.s("account_id") != a) {
                continue;
            }
            let redaction = match self.redaction(
                &scopes,
                row.at("account_id").as_str(),
                row.at("fetched_at").as_str().and_then(|s| s.get(..10)),
            ) {
                Ok(r) => r,
                Err(_) => continue,
            };
            let mut out = Map::new();
            out.insert(
                "account_id".into(),
                if redaction == "full" {
                    row.at("account_id").clone()
                } else {
                    json!(self.masked_id(row.s("account_id")))
                },
            );
            out.insert(
                "mask".into(),
                if redaction == "full" || !truthy(row.at("mask")) {
                    row.at("mask").clone()
                } else {
                    json!(mask(row.s("mask")))
                },
            );
            for k in [
                "type",
                "subtype",
                "source_type",
                "source_subtype",
                "classification_source",
                "classification_updated_at",
                "current_cents",
                "available_cents",
                "limit_cents",
                "currency",
                "fetched_at",
            ] {
                out.insert(k.into(), row.at(k).clone());
            }
            out.insert("redaction".into(), json!(redaction));
            out.insert(
                "untrusted".into(),
                untrusted(&row, &["name", "official_name", "item_id"]),
            );
            valued.push(row);
            items.push(Value::Object(out));
        }
        if kind == "accounts" {
            return Ok(json!({"count":items.len(),"accounts":items}));
        }
        let all = filter.is_none() && scopes.iter().any(|s| s.accounts.is_empty() && s.date_from.is_none() && s.date_to.is_none());
        let assets = if all { views::db::rows(self.hub, "SELECT * FROM assets ORDER BY id", [])? } else { vec![] };
        let debts = if all { sql(self.hub, "SELECT * FROM debts ORDER BY id", &[])? } else { vec![] };
        let mut total = views::valuation::totals(&valued, &json!({"rows":debts}), &assets);
        for exclusion in total["exclusions"].as_array_mut().into_iter().flatten() {
            if let Some(index) = valued.iter().position(|a| a.at("account_id") == exclusion.at("account_id")) {
                exclusion["account_id"] = items[index].at("account_id").clone();
            }
        }
        total["excluded_account_ids"] = json!(total.at("exclusions").as_array().into_iter().flatten().map(|a| a.at("account_id").clone()).collect::<Vec<_>>());
        total["scope"] = json!(if all { "all_accounts_and_manual_values" } else { "granted_linked_accounts_only" });
        Ok(json!({"count":items.len(),"balances":items,"net_worth_cents":total.at("total_cents"),"net_worth":total}))
    }
    pub fn transactions(&self, args: &Value) -> Result<Value> {
        let (rows, _, others) = self.finished()?;
        let mut found = self.covered(rows, "transactions", args)?;
        found.extend(self.covered(others, "transactions", args)?);
        found.sort_by(|a, b| b.s("date").cmp(a.s("date")));
        self.listed(found, args)
    }
    /// The charges a page card lists: the ones its total counts.
    pub fn card_transactions(&self, args: &Value) -> Result<Value> {
        self.listed(self.card_rows(args)?, args)
    }
    fn card_rows(&self, args: &Value) -> Result<Vec<&Value>> {
        let mut rows = self.dollar_rows("transactions", args)?;
        rows.retain(|r| !rebuild::engine::NOT_COUNTED.contains(&r.s("role")));
        Ok(rows)
    }
    fn listed(&self, mut rows: Vec<&Value>, args: &Value) -> Result<Value> {
        let limit = if args.at("limit").is_null() {
            100
        } else {
            args.at("limit")
                .as_i64()
                .filter(|n| (1..=500).contains(n))
                .ok_or("limit must be a whole number from 1 to 500")?
        } as usize;
        let total = rows.len();
        rows.truncate(limit);
        let scopes = self.granted("transactions", "read")?;
        let mut items = Vec::new();
        for row in rows {
            let redaction = self.redaction(
                &scopes,
                row.at("account_id").as_str(),
                row.at("date").as_str(),
            )?;
            let category = row.s("category");
            items.push(json!({"id":row.at("transaction_id"),"account_id":if redaction=="full"{row.at("account_id").clone()}else{json!(self.masked_id(row.s("account_id")))},
                "date":row.at("date"),"amount_cents":row.at("amount_cents"),"currency":row.at("currency"),"category":row.at("category"),"category_path":if self.tax.has(category){json!(self.tax.path(category))}else{row.at("category").clone()},
                "role":row.at("role"),"pending":truthy(row.at("pending")),"confirmed":truthy(row.at("confirmed")),"spend":rebuild::engine::is_spend(row),"split_of":row.at("split_of"),"redaction":redaction,"untrusted":untrusted(row,&["merchant","name","merchant_name","note"])}));
        }
        let mut answer =
            json!({"count":items.len(),"total":total,"truncated":total>items.len(),"items":items});
        let names: BTreeSet<_> = answer["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|i| {
                i["untrusted"]["merchant"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
            })
            .collect();
        if !names.is_empty() {
            answer
                .as_object_mut()
                .unwrap()
                .insert("untrusted".into(), json!({"merchant_names":names}));
        }
        Ok(answer)
    }
    pub fn transaction_summary(&self, args: &Value) -> Result<Value> {
        let metric = args.at("metric").as_str().unwrap_or("sum");
        if !["sum", "count"].contains(&metric) {
            return Err("metric must be sum or count".into());
        }
        let group = args.at("group").as_str();
        if group.is_some_and(|s| !["day", "week", "month", "category"].contains(&s)) {
            return Err("group must be day, week, month or category".into());
        }
        let rows = self.card_rows(args)?;
        let total = sum(rows.iter().copied(), |r| r.i("amount_cents"))?;
        let mut groups = BTreeMap::<String, (Cents, i64)>::new();
        if let Some(group) = group {
            for row in &rows {
                let date = Day::parse_iso(row.s("date")).map_err(|_| Error::from("bad date"))?;
                let key = match group {
                    "day" => date.iso(),
                    "week" => date
                        .add_days(-(date.weekday() as i64))
                        .map_err(|_| Error::from("bad date"))?
                        .iso(),
                    "month" => date.month(),
                    _ => row.s("category").to_string(),
                };
                let entry = groups.entry(key).or_insert((Cents::ZERO, 0));
                entry.0 = entry.0.checked_add(Cents(row.i("amount_cents")))?;
                entry.1 += 1;
            }
        }
        Ok(
            json!({"count":rows.len(),"value":if metric=="sum"{total}else{rows.len()as i64},"groups":groups.into_iter().map(|(k,(total,count))|json!({"key":k,"value":if metric=="sum"{total.0}else{count},"count":count})).collect::<Vec<_>>()}),
        )
    }
    /// The app's recurring charges and bill list, with the person's answers, over the rows this grant covers.
    fn projected(&self, scopes: &[&Scope]) -> Result<(Vec<Value>, rebuild::bills::BillsRecon)> {
        let start = scopes.iter().filter_map(|s| s.date_from.as_deref()).max();
        let end = scopes.iter().filter_map(|s| s.date_to.as_deref()).min();
        let apart = start.zip(end).is_some_and(|(a, b)| a > b);
        let rows = if apart { Vec::new() } else { self.dollar_rows("bills", &json!({"from":start,"to":end}))? };
        // A bill the bank dates ahead stays due until its day, as in the app.
        let rows = rows.into_iter().filter(|r| r.s("role") != rebuild::engine::UPCOMING);
        let detected = rebuild::engine::detect_recurring(rows.clone(), self.today)?;
        let marks = keyed(
            sql(self.hub, "SELECT * FROM recurring_marks", &[])?,
            "series_key",
        );
        let bill_rows = sql(
            self.hub,
            "SELECT * FROM bills WHERE active=1 AND state='confirmed' ORDER BY due_day, id",
            &[],
        )?;
        let (recurring, recon) = rebuild::project_bills(
            detected,
            &rebuild::tx::view(rows),
            &marks,
            &bill_rows,
            self.today,
        )?;
        Ok((recurring, recon))
    }
    /// The bills the app counts: bills and debt payments seen in the bank, plus bills on your list the
    /// bank doesn't show. A bill on your list that the bank shows appears once, as the bank's.
    pub fn bills(&self) -> Result<Value> {
        let scopes = self.granted("bills", "read")?;
        let today = self.today.iso();
        let (recurring, recon) = self.projected(&scopes)?;
        let mut items = Vec::new();
        let (mut bank, mut added) = (Vec::new(), Vec::new());
        for r in &recurring {
            if !rebuild::bills::bank_bill(r) {
                continue;
            }
            let Ok(redaction) = self.redaction(
                &scopes,
                r.at("account_id").as_str(),
                r.at("last_seen").as_str(),
            ) else {
                continue;
            };
            bank.push(r);
            let label = if truthy(r.at("merchant")) {
                json!({"label": r.at("merchant")})
            } else {
                json!({})
            };
            items.push(json!({
                "id": r.at("series_key"), "origin": "bank", "kind": r.at("kind"),
                "cadence": r.at("cadence"), "amount_cents": r.at("typical_cents"),
                "variable": truthy(r.at("variable")), "due_day": r.at("due_day"),
                "next_date": r.at("next_expected"), "category": r.at("category"),
                "paid_from": null, "ends_on": null, "active": true,
                "redaction": redaction, "untrusted": label,
            }));
        }
        for b in &recon.bills {
            if !rebuild::bills::added_bill(b, today.as_str()) {
                continue;
            }
            let Ok(redaction) = self.redaction(&scopes, None, listed_on(b)) else {
                continue;
            };
            let next_date = if truthy(b.at("next_date")) {
                b.at("next_date").clone()
            } else if truthy(b.at("due_day")) {
                json!(rebuild::engine::next_due(b.i("due_day"), self.today)?.iso())
            } else {
                Value::Null
            };
            added.push(b);
            items.push(json!({
                "id": b.at("id"), "origin": "list",
                "kind": if truthy(b.at("kind")) { b.at("kind").clone() } else { json!("bill") },
                "cadence": if truthy(b.at("cadence")) { b.at("cadence").clone() } else { json!("monthly") },
                "amount_cents": b.at("amount_cents"), "variable": truthy(b.at("variable")),
                "due_day": b.at("due_day"), "next_date": next_date, "category": b.at("category"),
                "paid_from": b.at("paid_from"), "ends_on": b.at("ends_on"), "active": true,
                "redaction": redaction, "untrusted": untrusted(b, &["label", "note", "source"]),
            }));
        }
        items.sort_by(|a, b| bill_sort_key(a, "next_date").cmp(&bill_sort_key(b, "next_date")));
        let monthly = rebuild::bills::bills_total(&bank, &added)["monthly_cents"].clone();
        Ok(json!({"count": items.len(), "bills": items, "monthly_cents": monthly}))
    }
    pub fn period(&self, key: Option<&str>) -> Result<(String, String, String)> {
        let key = key.unwrap_or("this_month").trim();
        let (y, m, _) = self.today.ymd();
        let first = Day::from_ymd(y, m, 1).map_err(|_| Error::from("bad period"))?;
        let (start, end) = match key {
            "this_month" => (first, self.today),
            "this_week" => (
                self.today
                    .add_days(-(self.today.weekday() as i64))
                    .map_err(|_| Error::from("bad period"))?,
                self.today,
            ),
            "last_month" => {
                let end = first.add_days(-1).map_err(|_| Error::from("bad period"))?;
                let (y, m, _) = end.ymd();
                (
                    Day::from_ymd(y, m, 1).map_err(|_| Error::from("bad period"))?,
                    end,
                )
            }
            "last_30_days" | "last_90_days" => (
                self.today
                    .add_days(if key == "last_30_days" { -29 } else { -89 })
                    .map_err(|_| Error::from("bad period"))?,
                self.today,
            ),
            "this_year" => (
                Day::from_ymd(y, 1, 1).map_err(|_| Error::from("bad period"))?,
                self.today,
            ),
            _ => {
                let err = || {
                    Error::from(
                        "period is this_month, last_month, last_30_days, last_90_days, this_year or YYYY-MM",
                    )
                };
                if key.len() != 7 {
                    return Err(err());
                }
                let first = Day::parse_iso(&format!("{key}-01")).map_err(|_| err())?;
                let (y, _, _) = first.ymd();
                if !(1900..=2999).contains(&y) {
                    return Err(err());
                }
                (
                    first,
                    first
                        .with_day(28)
                        .and_then(|d| d.add_days(4))
                        .and_then(|d| d.with_day(1))
                        .and_then(|d| d.add_days(-1))
                        .map_err(|_| err())?,
                )
            }
        };
        Ok((key.into(), start.iso(), end.iso()))
    }
    pub fn spending(&self, period: Option<&str>) -> Result<Value> {
        self.spending_with_counts(period, false)
    }
    pub fn spending_with_counts(
        &self,
        period: Option<&str>,
        include_counts: bool,
    ) -> Result<Value> {
        let (key, start, end) = self.period(period)?;
        let day = |s: &str| Day::parse_iso(s).map_err(|_| Error::from("bad period"));
        let mut rows = self.dollar_rows("transactions", &json!({"from":start,"to":end}))?;
        let today = self.today.iso();
        rows.retain(|r| r.s("date") <= today.as_str());
        let (categories, total, income) = views::spent_between(&rows, &self.tax, day(&start)?, day(&end)?, self.today);
        let low = rows.iter().map(|r| r.s("date")).min();
        let high = rows.iter().map(|r| r.s("date")).max();
        let mut category_counts = BTreeMap::<String, i64>::new();
        for row in rows.iter().filter(|r| rebuild::engine::is_spend(r)) {
            let cat = row.s("category");
            *category_counts.entry(self.tax.ancestors(cat).into_iter().next().unwrap_or_else(|| cat.into())).or_default() += 1;
        }
        let count: i64 = category_counts.values().sum();
        let (_, outside, _) = self.finished()?;
        let scopes = self.granted("transactions", "read")?;
        let left_out = self.account_ids().iter()
            .filter(|a| outside.contains(*a) && scopes.iter().any(|s| s.accounts.is_empty() || s.accounts.contains(a)))
            .count();
        Ok(
            json!({"period":key,"from":start,"to":end,"total_cents":total,"income_cents":income,"transaction_count":count,"accounts_left_out":left_out,"by_category":categories.into_iter().map(|(k,v)|{let mut row=json!({"category":k,"path":self.tax.path(&k),"label":self.tax.label(&k),"amount_cents":v});if include_counts{row["transaction_count"]=json!(category_counts.get(&k));}row}).collect::<Vec<_>>(),"observed_from":low,"observed_to":high}),
        )
    }
    pub fn subscriptions(&self) -> Result<Value> {
        let scopes = self.granted("bills", "read")?;
        if scopes.iter().all(|s| !s.accounts.is_empty()) {
            return Err(Error::denied("subscriptions are detected across accounts"));
        }
        let (recurring, recon) = self.projected(&scopes)?;
        let mut items = Vec::new();
        for row in &recurring {
            if !views::engine::is_subscription(row)
                || !truthy(row.at("active"))
                || row.at("counted").as_bool() == Some(false)
            {
                continue;
            }
            let redaction = match self.redaction(
                &scopes,
                row.at("account_id").as_str(),
                row.at("last_seen").as_str(),
            ) {
                Ok(r) => r,
                Err(_) => continue,
            };
            let mut out = Map::new();
            for k in [
                "series_key",
                "cadence",
                "typical_cents",
                "yearly_cents",
                "next_expected",
                "last_seen",
                "first_seen",
                "occurrences",
                "category",
            ] {
                out.insert(k.into(), row.at(k).clone());
            }
            out.insert("active".into(), json!(truthy(row.at("active"))));
            out.insert(
                "category_path".into(),
                if self.tax.has(row.s("category")) {
                    json!(self.tax.path(row.s("category")))
                } else {
                    row.at("category").clone()
                },
            );
            out.insert("redaction".into(), json!(redaction));
            out.insert(
                "untrusted".into(),
                untrusted(row, &["merchant", "merchant_key"]),
            );
            items.push(Value::Object(out));
        }
        // Subscriptions the person added that the bank doesn't show, as on the Bills page.
        for b in &recon.bills {
            if !truthy(b.at("keyed")) || truthy(b.at("matched")) || truthy(b.at("ended")) || b.s("kind") != "subscription" {
                continue;
            }
            let Ok(redaction) = self.redaction(&scopes, None, listed_on(b)) else {
                continue;
            };
            let known = !b.at("amount_cents").is_null();
            let yearly = if known { rebuild::bills::bills_total(&[], &[b])["yearly_cents"].clone() } else { Value::Null };
            let category = b.s("category");
            items.push(json!({
                "series_key": format!("bill:{}", fstr(b.at("id"))), "cadence": rebuild::bills::cadence_of(b),
                "typical_cents": b.at("amount_cents"), "yearly_cents": yearly, "next_expected": b.at("next_expected"),
                "last_seen": b.at("last_charge"), "first_seen": null, "occurrences": 0, "category": b.at("category"),
                "active": true, "category_path": if self.tax.has(category) { json!(self.tax.path(category)) } else { b.at("category").clone() },
                "redaction": redaction, "untrusted": if truthy(b.at("label")) { json!({"merchant": b.at("label")}) } else { json!({}) },
            }));
        }
        items.sort_by(|a, b| {
            b.i("yearly_cents")
                .cmp(&a.i("yearly_cents"))
                .then(a.s("series_key").cmp(b.s("series_key")))
        });
        let yearly = sum(&items, |i| i.i("yearly_cents"))?;
        Ok(
            json!({"count":items.len(),"subscriptions":items,"monthly_cents":yearly.div_euclid(12),"yearly_cents":yearly}),
        )
    }

    /// Safe to spend and the paycheck plan add up every checking account and every bill, so they need balances and
    /// bills read with no account or date limits: a narrower key would learn totals from outside its grant.
    pub fn whole_household(&self) -> Result<()> {
        for kind in ["balances", "bills"] {
            let found = self.granted(kind, "read")?;
            if !found.iter().any(|s| s.accounts.is_empty() && s.date_from.is_none() && s.date_to.is_none()) {
                return Err(Error::denied("safe to spend counts every account and bill, and this token sees only some"));
            }
        }
        Ok(())
    }
    /// Home's This paycheck card, from the app's own `safe`. Twin of Query.safe_to_spend.
    pub fn safe_to_spend(&self, s: &Value) -> Result<Value> {
        self.whole_household()?;
        let whole = complete(s);
        Ok(json!({
            "safe_cents": if whole { s.at("safe_cents").clone() } else { Value::Null }, "complete": whole,
            "available_cents": s.at("available_cents"), "bills_cents": s.at("bills_cents"), "bills_count": s.at("bills_count"),
            "unknown_bills_count": or_zero(s.at("unknown_bills_count")), "estimates": or_zero(s.at("estimates")),
            "until": s.at("until"), "payday_known": truthy(s.at("payday_known")), "payday_source": s.at("payday_source"),
            "bills": each(s.at("bills"), due), "basis": s.at("basis"),
        }))
    }
    /// The Paychecks tab, from the app's own `planner`. Twin of Query.paycheck_plan.
    pub fn paycheck_plan(&self, p: &Value) -> Result<Value> {
        self.whole_household()?;
        let cur = p.at("current");
        let whole = complete(cur);
        let paychecks: Vec<Value> = p.at("columns").as_array().into_iter().flatten().map(|c| {
            let mut out = Map::new();
            for k in ["payday", "next_payday", "pay_cents", "carry_in_cents", "start_cents", "bills_cents", "left_cents", "short_cents", "state"] {
                out.insert(k.into(), c.at(k).clone());
            }
            out.insert("pay_known".into(), json!(truthy(c.at("pay_known"))));
            out.insert("complete".into(), json!(complete(c)));
            out.insert("estimate".into(), json!(truthy(c.at("estimate"))));
            out.insert("bills".into(), each(c.at("bills"), planned));
            Value::Object(out)
        }).collect();
        Ok(json!({
            "as_of": p.at("as_of"), "needs_pay": truthy(p.at("needs_pay")), "carry": truthy(p.at("carry")),
            "this_paycheck": {
                "from": cur.at("from"), "until": cur.at("until"), "now_cents": cur.at("now_cents"),
                "bills_cents": cur.at("bills_cents"), "safe_cents": if whole { cur.at("safe_cents").clone() } else { Value::Null },
                "state": cur.at("state"), "complete": whole, "estimate": truthy(cur.at("estimate")),
                "bills": each(cur.at("bills"), planned),
            },
            "paychecks": paychecks, "short": p.at("short"), "basis": p.at("basis"),
        }))
    }
}
