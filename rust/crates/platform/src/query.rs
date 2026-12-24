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
        })
    }
    /// The masked id for an account: distinct for every account and the same on every call.
    pub fn masked_id(&self, account: &str) -> String {
        let known = self.ids.get_or_init(|| {
            let Ok(mut stmt) = self.bank.prepare("SELECT account_id FROM accounts") else {
                return Vec::new();
            };
            let ids: rusqlite::Result<Vec<String>> = match stmt.query_map([], |r| r.get::<_, String>(0)) {
                Ok(rows) => rows.collect(),
                Err(e) => Err(e),
            };
            ids.unwrap_or_default()
        });
        alias(account, known)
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
    fn category_expr(&self) -> (String, Vec<Value>) {
        let mut parts = Vec::new();
        let mut args = Vec::new();
        for (prefix, node) in views::tax::PLAID_MAP {
            parts.push("WHEN category_detailed LIKE ? OR category_primary = ? THEN ?");
            args.extend([
                json!(format!("{prefix}%")),
                json!(prefix),
                json!(if self.tax.has(node) { *node } else { "other" }),
            ]);
        }
        (format!("CASE {} ELSE 'other' END", parts.join(" ")), args)
    }
    fn where_clause(
        &self,
        kind: &str,
        account: Option<&str>,
        from: Option<&str>,
        to: Option<&str>,
        text: Option<&str>,
        category: Option<&str>,
    ) -> Result<(String, Vec<Value>)> {
        let scopes = self.granted(kind, "read")?;
        let account = self.account(account, &scopes)?;
        if from.zip(to).is_some_and(|(a, b)| a > b) {
            return Err("from is after to".into());
        }
        let mut clauses = Vec::new();
        let mut args = Vec::new();
        for s in scopes {
            let mut parts = Vec::new();
            let mut params = Vec::new();
            if let Some(account) = account {
                if !s.accounts.is_empty() && !s.accounts.iter().any(|a| a == account) {
                    continue;
                }
                parts.push("account_id=?".to_string());
                params.push(json!(account));
            } else if !s.accounts.is_empty() {
                parts.push(format!(
                    "account_id IN ({})",
                    vec!["?"; s.accounts.len()].join(",")
                ));
                params.extend(s.accounts.iter().map(|a| json!(a)));
            }
            let start = from.into_iter().chain(s.date_from.as_deref()).max();
            let end = to.into_iter().chain(s.date_to.as_deref()).min();
            if start.zip(end).is_some_and(|(a, b)| a > b) {
                continue;
            }
            if let Some(start) = start {
                parts.push("date>=?".into());
                params.push(json!(start));
            }
            if let Some(end) = end {
                parts.push("date<=?".into());
                params.push(json!(end));
            }
            clauses.push(format!(
                "({})",
                if parts.is_empty() {
                    "1=1".into()
                } else {
                    parts.join(" AND ")
                }
            ));
            args.extend(params);
        }
        if clauses.is_empty() {
            return Ok((String::new(), Vec::new()));
        }
        let mut statement = format!("({})", clauses.join(" OR "));
        if let Some(category) = category {
            if category.trim().is_empty() || category.chars().count() > 80 {
                return Err("category must be text of at most 80 characters".into());
            }
            let wanted = self.tax.normalise(Some(category));
            let mut nodes = if self.tax.has(&wanted) {
                self.tax.descendants(&wanted)
            } else {
                vec![wanted]
            };
            nodes.sort();
            nodes.dedup();
            let (expr, params) = self.category_expr();
            statement.push_str(&format!(
                " AND {expr} IN ({})",
                vec!["?"; nodes.len()].join(",")
            ));
            args.extend(params);
            args.extend(nodes.into_iter().map(Value::String));
        }
        if let Some(text) = text {
            let pattern = format!(
                "%{}%",
                text.replace('\\', "\\\\")
                    .replace('%', "\\%")
                    .replace('_', "\\_")
            );
            statement
                .push_str(" AND (name LIKE ? ESCAPE '\\' OR merchant_name LIKE ? ESCAPE '\\')");
            args.extend([json!(pattern), json!(pattern)]);
        }
        Ok((statement, args))
    }
    fn raw(&self, kind: &str, args: &Value) -> Result<Vec<Value>> {
        let from = date_arg(args, "from")?;
        let to = date_arg(args, "to")?;
        let account = text_arg(args, "account", 120)?;
        let text = text_arg(args, "query", 200)?
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let category = text_arg(args, "category", 80)?;
        let (clause, params) = self.where_clause(kind, account, from, to, text, category)?;
        if clause.is_empty() {
            return Ok(Vec::new());
        }
        sql(
            self.bank,
            &format!(
                "SELECT transaction_id,account_id,date,-amount_cents AS amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,payment_channel,updated_at FROM transactions WHERE ({clause}) AND {} ORDER BY date DESC,transaction_id", rebuild::store::USABLE
            ),
            &params,
        )
    }
    fn dollar_rows(&self, kind: &str, args: &Value) -> Result<Vec<Value>> {
        let rows = self.raw(kind, args)?;
        if rows.iter().any(|r| r.at("currency") != "USD") {
            return Err("Totals need transactions in USD. Choose a USD account.".into());
        }
        Ok(rows)
    }
    fn overlays(&self, raw: Vec<Value>) -> Result<Vec<Value>> {
        if raw.is_empty() {
            return Ok(raw);
        }
        let merchants = keyed(
            sql(self.hub, "SELECT * FROM merchants", &[])?,
            "merchant_key",
        );
        let overrides = keyed(
            sql(self.hub, "SELECT * FROM txn_overrides", &[])?,
            "transaction_id",
        );
        let rules = sql(self.hub, "SELECT * FROM rules ORDER BY id", &[])?;
        let mut receipts = sql(self.hub, "SELECT * FROM receipts", &[])?
            .into_iter()
            .map(|r| (fstr(r.at("id")), r))
            .collect::<FastIndexMap<_, _>>();
        for r in receipts.values_mut() {
            if let Some(checks) = r
                .at("checks")
                .as_str()
                .and_then(|s| serde_json::from_str::<Value>(s).ok())
            {
                r.as_object_mut()
                    .unwrap()
                    .insert("kept".into(), json!(truthy(checks.at("match").at("kept"))));
            }
        }
        let mut cats = foldhash::HashMap::default();
        for link in sql(
            self.hub,
            "SELECT * FROM receipt_links WHERE state='linked' AND category IS NOT NULL",
            &[],
        )? {
            if receipts
                .get(&fstr(link.at("receipt_id")))
                .is_some_and(rebuild::engine::receipt_counts)
            {
                cats.insert(
                    link.s("transaction_id").to_string(),
                    link.s("category").to_string(),
                );
            }
        }
        let tax = rebuild::taxonomy::Taxonomy::new(sql(
            self.hub,
            "SELECT * FROM taxonomy ORDER BY sort,label",
            &[],
        )?);
        let txns =
            rebuild::engine::apply_overlays(raw, &merchants, &overrides, &rules, &tax, &cats);
        let mut splits: FastIndexMap<String, Vec<Value>> = FastIndexMap::default();
        for row in sql(
            self.hub,
            "SELECT * FROM txn_splits ORDER BY transaction_id,part",
            &[],
        )? {
            splits
                .entry(row.s("transaction_id").to_string())
                .or_default()
                .push(row);
        }
        Ok(rebuild::engine::apply_splits(txns, &splits, &tax)?)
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
        let limit = if args.at("limit").is_null() {
            100
        } else {
            args.at("limit")
                .as_i64()
                .filter(|n| (1..=500).contains(n))
                .ok_or("limit must be a whole number from 1 to 500")?
        } as usize;
        let mut raw = self.raw("transactions", args)?;
        let total = raw.len();
        raw.truncate(limit);
        let rows = self.overlays(raw)?;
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
                "role":row.at("role"),"pending":truthy(row.at("pending")),"confirmed":truthy(row.at("confirmed")),"spend":rebuild::engine::is_spend(&row),"split_of":row.at("split_of"),"redaction":redaction,"untrusted":untrusted(&row,&["merchant","name","merchant_name","note"])}));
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
        let rows = self.dollar_rows("transactions", args)?;
        let total = sum(&rows, |r| r.i("amount_cents"))?;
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
                    _ => self.tax.leaf_for_plaid(
                        row.at("category_primary").as_str(),
                        row.at("category_detailed").as_str(),
                    ),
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
    /// The bills the app counts: bills and debt payments seen in the bank, plus bills on your list the
    /// bank doesn't show. A bill on your list that the bank shows appears once, as the bank's.
    pub fn bills(&self) -> Result<Value> {
        let scopes = self.granted("bills", "read")?;
        let floor = self
            .today
            .add_days(-800)
            .map_err(|_| Error::from("date overflow"))?
            .iso();
        let today = self.today.iso();
        let start = scopes
            .iter()
            .map(|s| s.date_from.as_deref().unwrap_or(&floor))
            .max()
            .unwrap_or(&floor);
        let end = scopes
            .iter()
            .map(|s| s.date_to.as_deref().unwrap_or(&today))
            .min()
            .unwrap_or(&today);
        // A grant that starts after today sees no history (the Python twin's _merge_window returns no rows).
        let raw = if start > end { Vec::new() } else { self.dollar_rows("bills", &json!({"from":start,"to":end}))? };
        let rows: Vec<Value> = self
            .overlays(raw)?
            .into_iter()
            .filter(|r| {
                self.redaction(&scopes, r.at("account_id").as_str(), r.at("date").as_str())
                    .is_ok()
            })
            .collect();
        let detected = rebuild::engine::detect_recurring(&rows, self.today)?;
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
            &rebuild::tx::view(&rows),
            &marks,
            &bill_rows,
            self.today,
        )?;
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
            let date = b
                .at("next_date")
                .as_str()
                .filter(|s| !s.is_empty())
                .or_else(|| b.at("created_at").as_str().and_then(|s| s.get(..10)));
            let Ok(redaction) = self.redaction(&scopes, None, date) else {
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
        let rows = self.overlays(self.dollar_rows("transactions", &json!({"from":start,"to":end}))?)?;
        let mut buckets = BTreeMap::<String, Cents>::new();
        let mut category_counts = BTreeMap::<String, i64>::new();
        let (mut total, mut income) = (Cents::ZERO, Cents::ZERO);
        let (mut count, mut low, mut high) = (0, None::<String>, None::<String>);
        for row in rows {
            let d = row.s("date");
            low = Some(low.map_or_else(|| d.to_string(), |old| old.min(d.to_string())));
            high = Some(high.map_or_else(|| d.to_string(), |old| old.max(d.to_string())));
            let amount = Cents(row.i("amount_cents"));
            if amount.0 > 0 {
                income = income.checked_add(amount)?;
                continue;
            }
            if !rebuild::engine::is_spend(&row) {
                continue;
            }
            let cat = self.tax.normalise(Some(row.s("category")));
            let root = self.tax.ancestors(&cat).into_iter().next().unwrap_or(cat);
            *category_counts.entry(root.clone()).or_default() += 1;
            let entry = buckets.entry(root).or_default();
            *entry = entry.checked_sub(amount)?;
            total = total.checked_sub(amount)?;
            count += 1;
        }
        let mut categories: Vec<_> = buckets.into_iter().collect();
        categories.sort_by(|a, b| b.1.0.cmp(&a.1.0).then(a.0.cmp(&b.0)));
        Ok(
            json!({"period":key,"from":start,"to":end,"total_cents":total.0,"income_cents":income.0,"transaction_count":count,"by_category":categories.into_iter().map(|(k,v)|{let mut row=json!({"category":k,"path":self.tax.path(&k),"label":self.tax.label(&k),"amount_cents":v.0});if include_counts{row["transaction_count"]=json!(category_counts[&k]);}row}).collect::<Vec<_>>(),"observed_from":low,"observed_to":high}),
        )
    }
    pub fn subscriptions(&self) -> Result<Value> {
        let scopes = self.granted("bills", "read")?;
        if scopes.iter().all(|s| !s.accounts.is_empty()) {
            return Err(Error::denied("subscriptions are detected across accounts"));
        }
        let floor = self
            .today
            .add_days(-800)
            .map_err(|_| Error::from("date overflow"))?
            .iso();
        let today = self.today.iso();
        let start = scopes
            .iter()
            .map(|s| s.date_from.as_deref().unwrap_or(&floor))
            .max()
            .unwrap_or(&floor);
        let end = scopes
            .iter()
            .map(|s| s.date_to.as_deref().unwrap_or(&today))
            .min()
            .unwrap_or(&today);
        let rows = self.overlays(self.dollar_rows("bills", &json!({"from":start,"to":end}))?)?;
        let mut items = Vec::new();
        for row in rebuild::engine::detect_recurring(&rows, self.today)? {
            if !views::engine::is_subscription(&row)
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
                untrusted(&row, &["merchant", "merchant_key"]),
            );
            items.push(Value::Object(out));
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
