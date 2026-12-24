use crate::engine::{self, Projection, value_str};
use crate::py::{self, FastIndexMap, Obj, Py, add_days};
use crate::reconcile::{self, ReceiptSide, StatementSide};
use crate::store::{has_col, rows, rows_then, setting, setting_json};
use crate::taxonomy::Taxonomy;
use crate::tx::{self, Tx};
use crate::{Error, Stores, bills, entries, folders, planner, statements};
use indexmap::IndexMap;
use money_core::{Cents, Day};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::borrow::Cow;
use foldhash::{HashMap, HashMapExt, HashSet};
use std::collections::BTreeSet;

fn keyed(rows: Vec<Value>, key: &str) -> FastIndexMap<String, Value> {
    rows.into_iter().map(|r| (value_str(r.at(key)), r)).collect()
}

/// The bank's charges, newest first; with `only`, those of these accounts (a JSON list).
fn transactions(money: &Connection, only: Option<&str>) -> Result<Vec<Value>, Error> {
    let mut logo = Vec::new();
    for c in ["logo_url", "website"] {
        logo.push(if has_col(money, "transactions", c)? { c.to_string() } else { format!("NULL AS {c}") });
    }
    let sql = format!(
        "SELECT transaction_id, account_id, date, authorized_date, -amount_cents AS amount_cents, currency, name, merchant_name, pending, \
         pending_transaction_id, category_primary, category_detailed, payment_channel, updated_at, {} FROM transactions \
         WHERE {} {} ORDER BY date DESC, transaction_id",
        logo.join(", "), crate::store::USABLE, if only.is_some() { "AND account_id IN (SELECT value FROM json_each(?))" } else { "" }
    );
    rows_then(money, &sql, rusqlite::params_from_iter(only), &engine::OVERLAY_KEYS)
}

pub fn bank_view(money: &Connection, hub: &Connection) -> Result<Vec<Value>, Error> {
    let tax = Taxonomy::new(rows(hub, "SELECT * FROM taxonomy ORDER BY sort, label", [])?);
    let merchants = keyed(rows(hub, "SELECT * FROM merchants", [])?, "merchant_key");
    let overrides = keyed(rows(hub, "SELECT * FROM txn_overrides", [])?, "transaction_id");
    let rules = rows(hub, "SELECT * FROM rules ORDER BY id", [])?;
    Ok(engine::apply_overlays(transactions(money, None)?, &merchants, &overrides, &rules, &tax, &HashMap::new()))
}

// Older file imports could label a foreign balance USD. Check both sides of the ledger.
pub fn currency_exclusions(money: &Connection) -> rusqlite::Result<BTreeSet<String>> {
    let mut query = money.prepare(
        "SELECT account_id FROM balances WHERE currency IS NOT 'USD'
         UNION SELECT account_id FROM transactions WHERE currency IS NOT 'USD'",
    )?;
    query.query_map([], |row| row.get(0))?.collect()
}

pub fn classified_accounts(money: &Connection, hub: &Connection) -> Result<Vec<Value>, Error> {
    let mut accounts = accounts(money)?;
    let excluded = currency_exclusions(money)?;
    let classifications = rows(hub, "SELECT * FROM account_classifications", [])?;
    for a in &mut accounts {
        if excluded.contains(a.s("account_id")) {
            a["currency_excluded"] = json!(true);
            for key in ["current_cents", "available_cents", "limit_cents"] {
                a[key] = Value::Null;
            }
        }
        a["source_type"] = a.at("type").clone();
        a["source_subtype"] = a.at("subtype").clone();
        a["classification_source"] = json!("bank");
        if let Some(c) = classifications.iter().find(|c| c.at("account_id") == a.at("account_id")) {
            a["type"] = c.at("type").clone();
            a["subtype"] = c.at("subtype").clone();
            a["classification_source"] = json!("user_override");
            a["classification_updated_at"] = c.at("updated_at").clone();
        }
        // SimpleFIN and bank files send money owed as a negative number, and some banks as a positive one. Plaid's sign is defined.
        let env = py::obj_mut(a).shift_remove("env");
        if matches!(env.as_ref().and_then(Value::as_str), Some("simplefin" | "file")) && matches!(a.s("type"), "credit" | "loan") {
            a["owed_unsigned"] = json!(true);
            if let Some(cents) = a.at("current_cents").as_i64() {
                a["current_cents"] = json!(cents.abs());
            }
        }
    }
    Ok(accounts)
}

fn accounts(money: &Connection) -> Result<Vec<Value>, Error> {
    let order = crate::store::balance_order(money)?;
    let mask = if has_col(money, "accounts", "mask")? { "a.mask" } else { "NULL AS mask" };
    let sql = format!(
        "SELECT a.account_id, a.item_id, i.env, i.institution_id, a.name, a.official_name, a.type, a.subtype, a.updated_at, {mask}, \
         b.current_cents, b.available_cents, b.limit_cents, b.currency, b.fetched_at FROM accounts a \
         LEFT JOIN items i ON i.item_id = a.item_id LEFT JOIN balances b ON b.account_id = a.account_id \
         AND b.fetched_at = (SELECT fetched_at FROM balances WHERE account_id = a.account_id ORDER BY {order} LIMIT 1) ORDER BY a.type, a.subtype, a.name"
    );
    let mut accounts = rows(money, &sql, [])?;
    accounts.iter_mut().for_each(|a| crate::store::blank_huge(py::obj_mut(a)));
    Ok(accounts)
}

fn sync_status(money: &Connection) -> Result<Value, Error> {
    let item = rows(money, "SELECT institution_name, last_sync_at, last_sync_ok, last_error_code, item_error_code, bank_last_success \
                            FROM items ORDER BY last_sync_at DESC LIMIT 1", [])?.into_iter().next();
    let last_ok = money.query_row("SELECT MAX(finished_at) FROM sync_runs WHERE ok=1", [], |r| Ok(crate::store::cell(r.get_ref(0)?)))?;
    let counts: i64 = money.query_row("SELECT COUNT(*) FROM transactions", [], |r| r.get(0))?;
    // The bank synced last can be fine while another one needs a sign-in.
    let other = rows(money, "SELECT coalesce(item_error_code, last_error_code) AS code FROM items \
                             WHERE item_error_code IS NOT NULL OR last_sync_ok=0 ORDER BY last_sync_at DESC LIMIT 1", [])?.into_iter().next();
    let other = other.map_or(Value::Null, |i| i.at("code").clone());
    Ok(match item {
        Some(i) => json!({
            "institution": i.at("institution_name"), "last_sync_at": i.at("last_sync_at"),
            "last_sync_ok": if i.at("last_sync_ok").is_null() { Value::Null } else { json!(i.t("last_sync_ok")) },
            "last_ok_at": last_ok,
            "error_code": if i.t("last_error_code") { i.at("last_error_code").clone() } else if i.t("item_error_code") { i.at("item_error_code").clone() } else { other },
            "transactions": counts}),
        None => json!({"institution": null, "last_sync_at": null, "last_sync_ok": null, "last_ok_at": last_ok, "error_code": null,
                       "transactions": counts}),
    })
}

fn receipt_side(hub: &Connection) -> Result<ReceiptSide, Error> {
    let mut receipts = IndexMap::new();
    for mut r in rows(hub, "SELECT r.id, r.status, r.identity_key, r.duplicate_of, r.total_cents, r.checks, \
                           (SELECT sum(coalesce(i.line_cents,0) - i.discount_cents + i.tax_cents) FROM receipt_items i WHERE i.receipt_id=r.id) AS lines_cents \
                           FROM receipts r", [])? {
        let o = py::obj_mut(&mut r);
        let checks = o.shift_remove("checks").unwrap_or(Value::Null);
        let parsed: Value = match checks.as_str() {
            Some(s) if !s.is_empty() => serde_json::from_str(s).unwrap_or(Value::Null),
            _ => Value::Null,
        };
        let m = parsed.as_object().and_then(|p| p.get("match"));
        let kept = m.is_some_and(|m| m.is_object() && m.t("kept"));
        o.insert("kept".into(), json!(kept));
        o.insert("aliases".into(), json!([]));
        receipts.insert(o.i("id"), r);
    }
    for a in rows(hub, "SELECT receipt_id, alias FROM receipt_aliases", [])? {
        if let Some(r) = receipts.get_mut(&a.i("receipt_id")) {
            py::obj_mut(r)["aliases"].as_array_mut().expect("aliases").push(a.at("alias").clone());
        }
    }
    let links = rows(hub, "SELECT receipt_id, transaction_id, state, category FROM receipt_links ORDER BY receipt_id, transaction_id", [])?;
    Ok(ReceiptSide { receipts, links })
}

fn now_utc() -> String {
    let secs = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs()) as i64;
    let day = Day::from_ordinal(719_163 + secs.div_euclid(86_400) as i32).map_or_else(|_| "1970-01-01".into(), |d| d.iso());
    let t = secs.rem_euclid(86_400);
    format!("{day}T{:02}:{:02}:{:02}+00:00", t / 3600, t / 60 % 60, t % 60)
}

fn store_stamp(money: &Connection) -> String {
    use std::os::unix::fs::MetadataExt;
    let meta = money.path().and_then(|p| std::fs::metadata(p).ok());
    match meta {
        Some(m) => format!("{}:{}", m.mtime() as i128 * 1_000_000_000 + m.mtime_nsec() as i128, m.ino()),
        None => "0:0".into(),
    }
}

fn json_str(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out += "\\\"",
            '\\' => out += "\\\\",
            '\n' => out += "\\n",
            '\r' => out += "\\r",
            '\t' => out += "\\t",
            c if (c as u32) < 0x20 || (c as u32) > 0x7e => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    out += &format!("\\u{u:04x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn store_reconcile(hub: &Connection, money: &Connection, recon: &Value) -> Result<(), Error> {
    let last = setting_json(hub, "reconcile.last")?;
    let stamp = store_stamp(money);
    let ok = recon.t("ok");
    if last.at("store").as_str() == Some(stamp.as_str()) && last.at("ok") == &json!(ok) {
        return Ok(());
    }
    let failed: Vec<String> = py::arr(recon.at("checks")).iter().filter(|c| !c.t("ok")).map(|c| json_str(c.s("id"))).collect();
    let text = format!("{{\"store\": {}, \"ok\": {}, \"at\": {}, \"failed\": [{}]}}", json_str(&stamp), ok, json_str(&now_utc()), failed.join(", "));
    hub.execute("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ["reconcile.last", &text])?;
    Ok(())
}

struct Projected {
    proj: Projection,
    pay: Value,
    days: Vec<Value>,
    n: i64,
    drifts: Vec<Value>,
    rule_rows: Vec<Value>,
}

fn project(hub: &Connection, recurring: &mut [Value], listed: &mut [Value], txns: &[Tx], merged: &[Tx], hint: &Value, as_of: Day)
           -> Result<Projected, Error> {
    let rule_rows = rows(hub, "SELECT * FROM series_rules ORDER BY id", [])?;
    let pay = planner::pay_series(recurring, txns, &rows(hub, "SELECT * FROM pay_series ORDER BY id", [])?, hint, as_of)?;
    let mut series = planner::bill_series(recurring, listed, as_of)?;
    series.extend(py::arr(pay.at("series")).iter().filter(|p| p.t("next")).cloned());
    let mut proj = engine::project(&series, &rule_rows, as_of, add_days(as_of, planner::HORIZON_DAYS)?)?;
    let mut known: HashSet<String> = recurring.iter().map(|r| value_str(r.at("series_key"))).collect();
    known.extend(listed.iter().filter(|b| !b.at("id").is_null()).map(|b| format!("bill:{}", value_str(b.at("id")))));
    known.extend(py::arr(pay.at("series")).iter().map(|p| value_str(p.at("key"))));
    proj.unresolved = rule_rows
        .iter()
        .filter(|r| !r.t("undone_at") && !known.contains(&value_str(r.at("series_key"))))
        .map(|r| r.at("id").clone())
        .collect();
    let days = planner::paydays(&proj, py::arr(pay.at("active")), as_of)?;
    let n = planner::column_count(&days, as_of)?;
    planner::assign(&mut proj, &days, n)?;
    let drifts = planner::drift(recurring, &proj, &planner::last_charges(merged), as_of)?;
    planner::mark_drift(&mut proj, &drifts);
    planner::overlay(recurring, listed, &proj)?;
    Ok(Projected { proj, pay, days, n, drifts, rule_rows })
}

/// The bills the app shows: detected series with your marks applied, matched to your bill list.
/// The app (`data`) and the agent tool list_bills both use this.
pub fn project_bills(
    mut recurring: Vec<Value>,
    tv: &[Tx],
    marks: &FastIndexMap<String, Value>,
    bill_rows: &[Value],
    as_of: Day,
) -> Result<(Vec<Value>, bills::BillsRecon), Error> {
    for r in recurring.iter_mut() {
        let m = marks.get(r.s("series_key"));
        let o = py::obj_mut(r);
        let status = match m {
            Some(m) if m.t("status") => m.at("status").clone(),
            _ => Value::Null,
        };
        o.insert("status".into(), status);
        o.insert("note".into(), m.map_or(Value::Null, |m| m.at("note").clone()));
        let cancelled = match m {
            Some(m) if m.at("status").as_str() == Some("cancelled") => {
                if m.t("cancelled_on") { m.at("cancelled_on").clone() } else { json!(py::head(m.s("updated_at"), 10)) }
            }
            _ => Value::Null,
        };
        let after = py::truthy(&cancelled) && o.s("last_seen") > py::head(cancelled.as_str().unwrap_or(""), 10);
        o.insert("cancelled_at".into(), cancelled);
        o.insert("charged_after_cancel".into(), json!(after));
        if let Some(m) = m.filter(|m| m.at("kind").as_str().is_some_and(|k| bills::BILL_KINDS.contains(&k))) {
            let detected = o.get("kind").cloned().unwrap_or(Value::Null);
            o.insert("detected_kind".into(), detected);
            o.insert("kind".into(), m.at("kind").clone());
        }
        let counted = engine::counts_as_due(r);
        py::obj_mut(r).insert("counted".into(), json!(counted));
    }
    recurring.retain(|r| r.at("status").as_str() != Some("dismiss"));
    let mut merchant_text: py::FastIndexMap<String, String> = py::FastIndexMap::default();
    for t in tv {
        let mk = t.merchant_key_v.as_str().map_or_else(|| value_str(t.merchant_key_v).into(), std::borrow::Cow::Borrowed);
        if !merchant_text.contains_key(mk.as_ref()) {
            let text = format!("{} {} {}", value_str(t.v.at("merchant")), t.targets.name, t.targets.merchant_name);
            merchant_text.insert(mk.into_owned(), text);
        }
    }
    let mut recon_bills = bills::reconcile_bills(bill_rows, &recurring, &merchant_text)?;
    bills::apply_keyed(&mut recon_bills, &mut recurring, tv, &merchant_text, as_of)?;
    for r in recurring.iter_mut() {
        let counted = engine::counts_as_due(r);
        py::obj_mut(r).insert("counted".into(), json!(counted));
    }
    Ok((recurring, recon_bills))
}

/// Give charges dated after today the role that no total counts.
fn mark_upcoming(txns: &mut [Value], as_of: Day) {
    let today = as_of.iso();
    for t in txns.iter_mut().filter(|t| engine::is_upcoming(t.s("date"), t.s("role"), &today)) {
        py::obj_mut(t).insert("role".into(), json!(engine::UPCOMING));
    }
}

fn without_upcoming<'a, 'b>(rows: &'a [Tx<'b>]) -> Cow<'a, [Tx<'b>]> {
    let later = |t: &Tx| t.role_of() == engine::UPCOMING;
    if rows.iter().any(later) { Cow::Owned(rows.iter().filter(|t| !later(t)).cloned().collect()) } else { Cow::Borrowed(rows) }
}

struct Ledger {
    tax: Taxonomy,
    merchants: FastIndexMap<String, Value>,
    overrides: FastIndexMap<String, Value>,
    rules: Vec<Value>,
    accounts: Vec<Value>,
    bank_amounts: FastIndexMap<String, Cents>,
    entry_rows: Vec<Value>,
    entry_match: IndexMap<i64, String>,
    splits: FastIndexMap<String, Vec<Value>>,
    rside: ReceiptSide,
    txns: Vec<Value>,
}

/// The finished rows every figure is added up from: the bank's dollar charges and cash entries, with the person's
/// sorting, splits and receipts applied. With `outside`, the same for the accounts that the totals leave out.
fn ledger(stores: &Stores, as_of: Day, outside: Option<&BTreeSet<String>>) -> Result<Ledger, Error> {
    let (hub, money) = (stores.hub, stores.money);
    let tax = Taxonomy::new(rows(hub, "SELECT * FROM taxonomy ORDER BY sort, label", [])?);
    let merchants = keyed(rows(hub, "SELECT * FROM merchants", [])?, "merchant_key");
    let overrides = keyed(rows(hub, "SELECT * FROM txn_overrides", [])?, "transaction_id");
    let rules = rows(hub, "SELECT * FROM rules ORDER BY id", [])?;
    let accounts = classified_accounts(money, hub)?;
    let excluded: HashSet<_> = accounts.iter().filter(|a| a.t("currency_excluded")).map(|a| a.s("account_id")).collect();
    let mut raw = transactions(money, outside.map(|ids| json!(ids).to_string()).as_deref())?;
    if outside.is_none() {
        raw.retain(|t| t.s("currency") == "USD" && !excluded.contains(t.s("account_id")));
    }
    let bank = entries::Bank::view(&raw);
    let bank_amounts: FastIndexMap<String, Cents> = bank.iter().map(|b| (value_str(b.id), Cents(py::int_of(b.amount)))).collect();
    let entry_rows = if outside.is_some() { Vec::new() } else { rows(hub, "SELECT * FROM entries ORDER BY id", [])? };
    let entry_match = entries::match_bank(&entry_rows, &bank)?;
    let extra = entries::raw_rows(&entry_rows, &entry_match, as_of);
    let moved = engine::settle_days(&mut raw, &entry_match.values().map(String::as_str).collect(), &as_of.iso());
    if moved || !extra.is_empty() {
        raw.extend(extra);
        let order = py::order(&raw.iter().map(|t| std::cmp::Reverse(t.s("date"))).collect::<Vec<_>>());
        raw = py::permute(raw, order);
    }
    let mut splits: py::FastIndexMap<String, Vec<Value>> = py::FastIndexMap::default();
    for p in rows(hub, "SELECT * FROM txn_splits ORDER BY transaction_id, part", [])? {
        splits.entry(value_str(p.at("transaction_id"))).or_default().push(p);
    }
    let rside = receipt_side(hub)?;
    let empty = json!({});
    let mut receipt_cats: HashMap<String, String> = HashMap::new();
    for ln in &rside.links {
        if ln.s("state") == "linked" && ln.t("category")
            && engine::receipt_counts(ln.at("receipt_id").as_i64().and_then(|i| rside.receipts.get(&i)).unwrap_or(&empty))
        {
            receipt_cats.insert(value_str(ln.at("transaction_id")), ln.s("category").to_string());
        }
    }
    let mut txns = engine::apply_splits(engine::apply_overlays(raw, &merchants, &overrides, &rules, &tax, &receipt_cats), &splits, &overrides, &tax)?;
    mark_upcoming(&mut txns, as_of);
    Ok(Ledger { tax, merchants, overrides, rules, accounts, bank_amounts, entry_rows, entry_match, splits, rside, txns })
}

/// The `txns` of `data` alone, for a quick command that needs nothing else.
pub fn finished_rows(stores: &Stores, as_of: Day) -> Result<Vec<Value>, Error> {
    Ok(ledger(stores, as_of, None)?.txns)
}

/// The accounts that no total counts because they are not in US dollars, and their finished rows, newest first.
pub fn outside_rows(stores: &Stores, as_of: Day) -> Result<(BTreeSet<String>, Vec<Value>), Error> {
    let accounts = currency_exclusions(stores.money)?;
    let txns = if accounts.is_empty() { Vec::new() } else { ledger(stores, as_of, Some(&accounts))?.txns };
    Ok((accounts, txns))
}

pub fn data(stores: &Stores, as_of: Day, stamp: bool, shared_rows: bool) -> Result<Value, Error> {
    let (hub, money) = (stores.hub, stores.money);
    let Ledger { tax, merchants, overrides, rules, accounts, bank_amounts, entry_rows, entry_match, splits, rside, txns } = ledger(stores, as_of, None)?;
    let tv = tx::view(&txns);
    let merged = engine::merge_splits(&txns)?;
    let base = txns.as_ptr() as usize;
    let mv: Vec<Tx> = merged
        .iter()
        .map(|t| match t {
            Cow::Borrowed(v) => tv[(*v as *const Value as usize - base) / std::mem::size_of::<Value>()].clone(),
            Cow::Owned(v) => Tx::new(v),
        })
        .collect();
    // A bill the bank dates ahead stays due until its day.
    let (by_today, mv) = (without_upcoming(&tv), without_upcoming(&mv));
    let (recurring, recurring_members) = engine::detect_with_members(&mv, as_of)?;
    let marks = keyed(rows(hub, "SELECT * FROM recurring_marks", [])?, "series_key");
    let bill_rows = rows(hub, "SELECT * FROM bills WHERE active=1 AND state='confirmed' ORDER BY due_day, id", [])?;
    let (mut recurring, mut recon_bills) = project_bills(recurring, &by_today, &marks, &bill_rows, as_of)?;
    let stmt_rows = statements::load(hub)?;
    statements::attach(&mut recon_bills.bills, &stmt_rows)?;
    let stmt_nt = statements::not_tracked(hub)?;
    let stmt_items = statements::open_items(&stmt_rows, &bill_rows, &stmt_nt)?;
    let payday_hint = setting_json(hub, "paydays")?;
    let mut paydays = bills::confirm_paydays(&recurring, &payday_hint, as_of)?;
    let hint_date = if paydays.t("next") && paydays.at("source").as_str() == Some("calendar") { Some(py::day_of(paydays.at("next"))?) } else { None };
    let p = project(hub, &mut recurring, &mut recon_bills.bills, &by_today, &mv, &payday_hint, as_of)?;
    let src = p.days.first().and_then(|d0| {
        let in_first = py::arr(d0.at("series"));
        py::arr(p.pay.at("active")).iter().find(|pp| in_first.contains(pp.at("key"))).map(|pp| pp.at("source").clone())
    });
    if paydays.at("source").is_null() && src.as_ref().and_then(Value::as_str) == Some("hand") {
        let o = py::obj_mut(&mut paydays);
        o.insert("source".into(), json!("hand"));
        o.insert("next".into(), p.days[0].at("date").clone());
        o.insert("basis".into(), json!("your paycheck, entered by hand"));
    }
    let next_payday = match p.days.first() {
        Some(d0) => Some(py::day_of(d0.at("date"))?),
        None => None,
    };
    let src_label = match src.as_ref().and_then(Value::as_str) {
        Some("detected") => Some("deposits"),
        Some("hand") => Some("hand"),
        Some("calendar") => Some("calendar"),
        _ => None,
    };
    let safe = engine::safe_to_spend(&accounts, &recurring, as_of, &p.proj, hint_date, next_payday, src_label)?;
    let carry = setting(hub, planner::CARRY_SETTING)?.as_deref() != Some("0");
    let plan = planner::build(&p.proj, &p.pay, &p.days, &safe, &p.drifts, &p.rule_rows, as_of, carry, p.n)?;
    let ts = engine::true_spend(&tv, &tax, as_of)?;
    let fdata = folders::evaluate(&rows(hub, "SELECT * FROM folders", [])?, &rows(hub, "SELECT * FROM folder_members", [])?, &tv, &tax,
                                  &recurring, &recon_bills.bills, &rules)?;
    let mut refs: Vec<String> = Vec::new();
    refs.extend(merchants.values().filter(|r| r.t("category")).map(|r| value_str(r.at("category"))));
    refs.extend(overrides.values().filter(|r| r.t("category")).map(|r| value_str(r.at("category"))));
    refs.extend(rules.iter().filter(|r| r.t("category")).map(|r| value_str(r.at("category"))));
    refs.extend(rows(hub, "SELECT category FROM budgets", [])?.iter().map(|b| value_str(b.at("category"))));
    refs.extend(splits.values().flatten().map(|p| value_str(p.at("category"))));
    refs.extend(rows(hub, "SELECT category FROM item_rules UNION ALL SELECT category FROM receipt_items WHERE category IS NOT NULL \
                           UNION ALL SELECT category FROM receipt_links WHERE category IS NOT NULL", [])?
        .iter()
        .map(|r| value_str(r.at("category"))));
    refs.extend(folders::live_category_refs(&fdata));
    let mut history: HashMap<String, Vec<Value>> = HashMap::new();
    let snapshot = if has_col(money, "balances", "observed_at")? { "COALESCE(observed_at, fetched_at)" } else { "fetched_at" };
    for a in &accounts {
        if a.t("currency_excluded") { continue; }
        let aid = value_str(a.at("account_id"));
        let mut h = rows(money, &format!("SELECT {snapshot} AS fetched_at, current_cents, available_cents, limit_cents FROM balances WHERE account_id=? ORDER BY fetched_at, balances.fetched_at"), [&aid])?;
        h.iter_mut().for_each(|s| crate::store::blank_huge(py::obj_mut(s)));
        history.insert(aid, h);
    }
    let all_splits: Vec<Value> = splits.values().flatten().cloned().collect();
    let recon = reconcile::reconcile(&reconcile::Inputs {
        txns: &tv, accounts: &accounts, tax: &tax, as_of, ts: &ts, safe: &safe, refs: &refs, history: &history,
        recurring: &recurring, bank_amounts: &bank_amounts, receipts: &rside, splits: &all_splits,
        statements: StatementSide {
            billers: stmt_rows.iter().map(|s| value_str(s.at("biller_key"))).collect::<BTreeSet<_>>(),
            not_tracked: &stmt_nt,
            bill_keys: bill_rows.iter().filter(|b| b.t("statement_key")).map(|b| value_str(b.at("statement_key"))).collect(),
            open: stmt_items.iter().map(|i| value_str(i.at("biller_key"))).collect(),
        },
        folders: &fdata, projection: &p.proj, plan: &plan,
    })?;
    if stamp {
        store_reconcile(hub, money, &recon)?;
    }
    let mut fdata = fdata;
    if shared_rows {
        let fdata = py::obj_mut(&mut fdata);
        let index = fdata.shift_remove("rows").unwrap_or_default();
        fdata.insert("row_index".into(), index);
    } else {
        for v in py::obj_mut(&mut py::obj_mut(&mut fdata)["rows"]).values_mut() {
            *v = txns[py::int_of(v) as usize].clone();
        }
    }
    let bills_v = recon_bills.into_value(&recurring);
    let sync = sync_status(money)?;
    let fields: [(&str, Value); 24] = [
        ("recurring_members", recurring_members),
        ("txns", Value::Array(txns)), ("accounts", Value::Array(accounts)), ("recurring", Value::Array(recurring)),
        ("as_of", json!(as_of.iso())), ("tax", Value::Array(tax.as_list())),
        ("merchants", Value::Object(merchants.into_iter().collect())), ("sync", sync), ("bills", bills_v), ("paydays", paydays),
        ("safe", safe), ("ts", ts), ("reconcile", recon),
        ("bank_amounts", Value::Object(bank_amounts.into_iter().map(|(k, v)| (k, Value::from(v.0))).collect())),
        ("splits", Value::Object(splits.into_iter().map(|(k, v)| (k, Value::Array(v))).collect())),
        ("statement_items", Value::Array(stmt_items)), ("folders", fdata), ("rules", Value::Array(rules)),
        ("entries", Value::Array(entry_rows)),
        ("entry_match", Value::Object(entry_match.into_iter().map(|(k, v)| (k.to_string(), Value::String(v))).collect())),
        ("projection", p.proj.into_value()), ("planner", plan), ("pay", p.pay), ("series_rules", Value::Array(p.rule_rows)),
    ];
    Ok(Value::Object(fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect::<Obj>()))
}
