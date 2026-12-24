use crate::db::{self, loads, rows, Row};
use crate::dt::{self, Dt};
use crate::py::{truthy, Get};
use crate::tax::{role_label, Taxonomy, ROLES};
use crate::{Ctx, Fail, Q, Res};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

fn setting_json(ctx: &Ctx, key: &str) -> Result<Option<Value>, Fail> {
    Ok(loads(db::get_setting(ctx.hub, key)?.as_deref()))
}

pub fn money_sync(ctx: &Ctx) -> Result<Value, Fail> {
    let item = rows(ctx.money, "SELECT institution_name, last_sync_at, last_sync_ok, last_error_code, item_error_code, bank_last_success \
                                FROM items ORDER BY last_sync_at DESC LIMIT 1", [])?.into_iter().next();
    let last_ok = ctx.money.query_row("SELECT MAX(finished_at) FROM sync_runs WHERE ok=1", [], |r| Ok(db::value(r.get_ref(0)?)))?;
    let counts: i64 = ctx.money.query_row("SELECT COUNT(*) FROM transactions", [], |r| r.get(0))?;
    let f = |k: &str| item.as_ref().map_or(Value::Null, |i| i.at(k).clone());
    let ok = item.as_ref().filter(|i| !i.at("last_sync_ok").is_null()).map_or(Value::Null, |i| Value::from(truthy(i.at("last_sync_ok"))));
    // The bank synced last can be fine while another one needs a sign-in.
    let other = rows(ctx.money, "SELECT coalesce(item_error_code, last_error_code) AS code FROM items \
                                 WHERE item_error_code IS NOT NULL OR last_sync_ok=0 ORDER BY last_sync_at DESC LIMIT 1", [])?.into_iter().next();
    let other = other.map_or(Value::Null, |i| i.at("code").clone());
    let err = item.as_ref().map_or(Value::Null, |i| crate::py::or(crate::py::or(i.at("last_error_code"), i.at("item_error_code")), &other).clone());
    Ok(json!({"institution": f("institution_name"), "last_sync_at": f("last_sync_at"), "last_sync_ok": ok, "last_ok_at": last_ok,
              "error_code": err, "transactions": counts}))
}

fn parse_dt(v: &Value) -> Result<Option<Dt>, Fail> {
    match v.as_str() {
        Some(s) => Ok(Dt::parse(s)),
        None => Err(Fail::Crash("TypeError")),
    }
}

pub fn sync_state(ctx: &Ctx) -> Res {
    let mut st = match db::get_setting(ctx.hub, "sync.state")?.filter(|s| !s.is_empty()) {
        Some(raw) => serde_json::from_str::<Value>(&raw).map_err(|_| Fail::Crash("JSONDecodeError"))?,
        None => json!({"state": "idle"}),
    };
    let fin = st.at("finished_at").clone();
    let o = st.as_object_mut().ok_or(Fail::Crash("TypeError"))?;
    if truthy(&fin) {
        let f = parse_dt(&fin)?.ok_or(Fail::Crash("ValueError"))?;
        let until = f.plus(10 * 60 * 1_000_000).ok_or(Fail::Crash("OverflowError"))?;
        let now = Dt::now_utc().drop_micros();
        // A finish in the future comes from a clock that was wrong.
        let cool = (-10 * 60 * 1_000_000..0).contains(&now.minus(&until).ok_or(Fail::Crash("TypeError"))?);
        o.insert("cooldown_until".into(), Value::from(until.isoformat()));
        o.insert("cooldown".into(), Value::from(cool));
    } else {
        o.insert("cooldown".into(), Value::from(false));
    }
    Ok(st)
}

const BACKUP_LATE_H: i64 = 48;
const HOUR: i64 = 3_600_000_000;
/// How a backup says that a sync or import was running.
pub const BACKUP_BUSY: &str = "background job active";

/// The daily backup: null until the background jobs have tried one. `late` when none has worked for two days,
/// also when the jobs themselves stopped. Not when other jobs still run without it: then the owner turned it off.
fn backup_state(data_dir: &Path, now: &Dt) -> Value {
    let state = crate::json::read_state(&data_dir.join("schedule.json")).unwrap_or(Value::Null);
    let job = state.at("jobs").at("backup");
    if !job.is_object() {
        return Value::Null;
    }
    let parse = |v: &Value| v.as_str().and_then(Dt::parse).map(|d| d.with_utc());
    // Files the owner made by hand count too. A date from the future was saved while the clock was wrong.
    let files = std::fs::read_dir(data_dir.join("backups")).into_iter().flatten().flatten().filter_map(|entry| {
        let name = entry.file_name();
        let made = entry.metadata().ok()?.modified().ok()?.duration_since(std::time::UNIX_EPOCH).ok()?.as_secs() as i64;
        let s = name.to_str()?.strip_prefix("moneyhub-")?.strip_suffix("Z.tar.gz")?;
        if s.len() != 15 || !s.is_ascii() {
            return None;
        }
        // A name far ahead of the file's own time was given while the clock was wrong (see `backup::prune`).
        Dt::parse(&format!("{}-{}-{}T{}:{}:{}+00:00", &s[..4], &s[4..6], &s[6..8], &s[9..11], &s[11..13], &s[13..15]))
            .filter(|d| d.minus(&Dt::parse("1970-01-01T00:00:00+00:00").expect("a date")).is_some_and(|us| us / 1_000_000 - made <= 86_400))
    });
    let ran = if job.s("state") == "ok" { parse(job.at("at")) } else { None };
    let age = |d: &Dt| now.minus(d).unwrap_or(0);
    let last = files.chain(ran).chain(parse(job.at("ok_at"))).filter(|d| age(d) > -86_400_000_000).min_by_key(age);
    let failed = job.s("state") == "failed";
    let error = if failed { job.at("error").as_str().map(|e| e.trim_start_matches("RuntimeError: ")) } else { None };
    // Meeting a running sync is not a fault: the next try is a minute away.
    let busy = error.is_some_and(|e| e.contains(BACKUP_BUSY));
    let waiting = |d: Dt| busy && age(&d) <= BACKUP_LATE_H * HOUR;
    let late = match &last {
        Some(d) => age(d) > BACKUP_LATE_H * HOUR,
        None => !parse(job.at("since")).or_else(|| parse(job.at("at"))).is_some_and(waiting),
    };
    // A worker that has the backup on its list tries it at least once a day.
    let tried = [job.at("at"), job.at("started")].into_iter().filter_map(parse).min_by_key(age);
    let off = state.at("jobs").as_object().into_iter().flatten().any(|(name, other)| {
        name != "backup"
            && parse(other.at("at")).filter(|d| age(d) > -24 * HOUR).zip(tried.as_ref())
                .is_some_and(|(other, tried)| other.minus(tried).is_some_and(|gap| gap > 36 * HOUR))
    });
    let late = late && !off;
    let error = error.filter(|_| !off && (!busy || late));
    json!({"last_ok_at": last.map(|d| d.isoformat()), "late": late, "error": error})
}

pub fn meta(ctx: &Ctx) -> Res {
    let s = money_sync(ctx)?;
    let stamp = crate::py::or(s.at("last_ok_at"), s.at("last_sync_at")).clone();
    let mut stale_h: Option<f64> = None;
    if truthy(&stamp)
        && let Some(d) = parse_dt(&stamp)? {
            let us = Dt::now_utc().minus(&d.with_utc()).unwrap_or(0);
            stale_h = Some(dt::seconds(us) / 3600.0);
        }
    let tax = Taxonomy::load(ctx.hub)?;
    let last = setting_json(ctx, "reconcile.last")?.filter(truthy).unwrap_or_else(|| json!({}));
    Ok(json!({"as_of": stamp, "age_hours": stale_h.map(crate::py::round1),
        "stale": stale_h.is_none_or(|h| h > ctx.cfg.stale_hours), "sync_ok": s.at("last_sync_ok"),
        "error": s.at("error_code"), "institution": s.at("institution"), "transactions": s.at("transactions"),
        "currency_excluded_count": rebuild::currency_exclusions(ctx.money)?.len(),
        "failing_banks": failing_banks(ctx)?,
        "unusable_count": rebuild::store::unusable(ctx.money)?,
        "today": ctx.today.iso(),
        "categories": tax.as_list(), "roles": roles(),
        "sync": sync_state(ctx)?, "checks_ok": last.at("ok"), "checks_at": last.at("at"), "receipts": ctx.cfg.receipts,
        "backup": backup_state(&ctx.cfg.data_dir, &Dt::now_utc().drop_micros())}))
}

pub fn roles() -> Value {
    Value::Array(ROLES.iter().map(|r| json!({"id": r, "label": role_label(r)})).collect())
}

/// Banks whose own last sync failed. `sync_ok` tells only about the bank that synced last.
fn failing_banks(ctx: &Ctx) -> Res {
    Ok(rows(ctx.money, "SELECT coalesce(institution_name, 'Your bank') AS name FROM items \
                        WHERE last_sync_ok=0 OR item_error_code IS NOT NULL ORDER BY name", [])?.iter().map(|r| r.at("name").clone()).collect())
}

pub fn rules(ctx: &Ctx) -> Res {
    Ok(Value::Array(rows(ctx.hub, "SELECT * FROM rules ORDER BY id", [])?.into_iter().map(Value::Object).collect()))
}

pub fn feedback(ctx: &Ctx, q: &Q) -> Res {
    let limit = q.int("limit", 20)?.clamp(1, 100);
    let mut items = Vec::new();
    for mut r in rows(ctx.hub, "SELECT id, created_at, target, target_id, action, payload, summary, undone_at, applied_txns, applied_cents \
                               FROM feedback ORDER BY id DESC LIMIT ?", [limit])? {
        let p = r.shift_remove("payload").and_then(|p| loads(p.as_str())).filter(truthy).unwrap_or_else(|| json!({}));
        if !p.is_object() {
            return Err(Fail::Crash("AttributeError"));
        }
        for k in ["label", "category", "scope"] {
            r.insert(k.into(), p.at(k).clone());
        }
        items.push(Value::Object(r));
    }
    Ok(json!({"items": items}))
}

pub fn sync(ctx: &Ctx) -> Res {
    let mut st = sync_state(ctx)?;
    st.as_object_mut().unwrap().insert("bank".into(), money_sync(ctx)?);
    Ok(st)
}

pub fn reconcile(ctx: &Ctx) -> Res {
    Ok(ctx.view()?.d["reconcile"].clone())
}

pub fn debts_value(ctx: &Ctx) -> Res {
    let debts = rows(ctx.hub, "SELECT * FROM debts ORDER BY id", [])?;
    let total: i64 = debts.iter().map(|d| d.i("balance_cents")).sum();
    Ok(json!({"available": true, "count": debts.len(), "total_cents": total, "rows": debts}))
}

pub fn logos(ctx: &Ctx) -> Res {
    let d = ctx.cfg.data_dir.join("logos");
    let man: Value = std::fs::read(d.join("manifest.json")).ok().and_then(|b| serde_json::from_slice(&b).ok()).unwrap_or(Value::Null);
    let mut out = Map::new();
    if let Some(m) = man.as_object() {
        for (k, v) in m {
            if let Some(f) = v.at("file").as_str()
                && logo_name(f) && d.join(f).is_file() {
                    out.insert(k.clone(), Value::from(format!("/logos/{f}")));
                }
        }
    }
    Ok(json!({"logos": out}))
}

pub fn logo_name(f: &str) -> bool {
    let Some((h, ext)) = f.split_once('.') else { return false };
    h.len() == 16 && h.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)) && matches!(ext, "png" | "jpg" | "webp")
}

const TRIAL_ITEMS: i64 = 10;
const NOT_CONFIRMED: &str = "Your Plaid plan is not recorded yet, so the cost of another bank is not known. Add a bank asks for \
your plan first. Adding accounts at a bank you already connected is free.";
const UNKNOWN_PLAN: &str = "We can't estimate what Plaid will charge for another bank because your plan isn't known. Check your \
Plaid dashboard for the price.";
/// The plans Add a bank offers, in screen order.
pub const PLANS: [&str; 5] = ["trial", "pay-as-you-go", "growth", "custom", "unknown"];

/// How a plan bills: Pay as you go, Growth and Custom all bill each bank monthly, like the CLI's older `paid`.
pub fn plan_kind(name: &str) -> Option<&'static str> {
    match name {
        "trial" => Some("trial"),
        "paid" | "pay-as-you-go" | "growth" | "custom" => Some("paid"),
        "unknown" => Some("unknown"),
        _ => None,
    }
}

/// The `plaid.cost` setting for a plan choice.
pub fn plan_record(name: &str, used: i64, at: &str) -> Option<Value> {
    Some(json!({"plaid_plan": plan_kind(name)?, "plan_name": name, "production_items_used": used, "recorded_at": at}))
}

pub fn opaque(prefix: &str, raw: &str) -> String {
    let h = Sha256::digest(format!("mh:{raw}").as_bytes());
    let hex: String = h.iter().map(|b| format!("{b:02x}")).collect();
    format!("{prefix}_{}", &hex[..8])
}

fn money_accounts(ctx: &Ctx) -> Result<Vec<Row>, Fail> {
    let order = rebuild::store::balance_order(ctx.money)?;
    let cols: Vec<String> = ctx.money.prepare("SELECT * FROM accounts LIMIT 0")?.column_names().map(|s| s.to_string()).collect();
    let mask = if cols.iter().any(|c| c == "mask") { "a.mask" } else { "NULL AS mask" };
    let mut accounts = rows(ctx.money, &format!("SELECT a.account_id, a.item_id, i.institution_id, a.name, a.official_name, a.type, a.subtype, a.updated_at, {mask},
                        b.current_cents, b.available_cents, b.limit_cents, b.currency, b.fetched_at
                 FROM accounts a
                 LEFT JOIN items i ON i.item_id = a.item_id
                 LEFT JOIN balances b ON b.account_id = a.account_id
                   AND b.fetched_at = (SELECT fetched_at FROM balances WHERE account_id = a.account_id ORDER BY {order} LIMIT 1)
                 ORDER BY a.type, a.subtype, a.name"), [])?;
    let excluded = rebuild::currency_exclusions(ctx.money)?;
    for account in &mut accounts {
        rebuild::store::blank_huge(account);
        if excluded.contains(account.s("account_id")) {
            for key in ["current_cents", "available_cents", "limit_cents"] {
                account.insert(key.into(), Value::Null);
            }
        }
    }
    Ok(accounts)
}

fn age_text(iso: &Value, now: &Dt) -> Result<String, Fail> {
    if !truthy(iso) {
        return Ok("Not synced yet".into());
    }
    let s = iso.as_str().ok_or(Fail::Crash("AttributeError"))?;
    let Some(d) = Dt::parse(&s.replace('Z', "+00:00")) else { return Ok("Sync time unknown".into()) };
    let h = dt::seconds(now.minus(&d.with_utc()).unwrap_or(0)) / 3600.0;
    Ok(if h < 1.0 {
        "Just now".into()
    } else if h < 48.0 {
        let n = format!("{h:.0}");
        if n == "1" { "1 hour ago".into() } else { format!("{n} hours ago") }
    } else {
        format!("{:.0} days ago", h / 24.0)
    })
}

fn institutions(items: &[Row], accounts: &[Row], syncing: bool, now: &Dt) -> Result<Vec<Value>, Fail> {
    let mut out = Vec::new();
    for it in items {
        let failed = it.at("last_sync_ok").as_i64() == Some(0) || it.at("last_sync_ok").as_f64() == Some(0.0);
        let err = if it.is("item_error_code") {
            it.at("item_error_code").clone()
        } else if failed {
            it.at("last_error_code").clone()
        } else {
            Value::Null
        };
        let as_of = crate::py::or(it.at("bank_last_success"), it.at("last_sync_at")).clone();
        let login = err.as_str() == Some("ITEM_LOGIN_REQUIRED");
        let (status, text) = if syncing {
            ("syncing", "Syncing…".to_string())
        } else if truthy(&err) {
            ("needs_attention", if login || err.as_str() == Some("SIMPLEFIN_BANK_ERROR") { "Needs attention" } else { "Sync failed" }.to_string())
        } else {
            ("ok", age_text(&as_of, now)?)
        };
        let accts: Vec<Value> = accounts
            .iter()
            .filter(|a| a.at("item_id") == it.at("item_id"))
            .map(|a| json!({"id": opaque("a", &crate::py::fstr(a.at("account_id"))), "name": a.at("name"), "type": a.at("type"),
                "subtype": a.at("subtype"), "mask": a.at("mask"), "balance_cents": a.at("current_cents"),
                "available_cents": a.at("available_cents"), "limit_cents": a.at("limit_cents"), "as_of": a.at("fetched_at")}))
            .collect();
        let name = if it.is("institution_name") { it.at("institution_name").clone() } else { Value::from("Your bank") };
        out.push(json!({"id": opaque("c", &crate::py::fstr(it.at("item_id"))), "name": name, "status": status,
            "status_text": text, "as_of": as_of, "error_code": err,
            "actions": [if login { "reconnect" } else { "add_accounts" }], "accounts": accts}));
    }
    Ok(out)
}

pub fn recorded_plan(ctx: &Ctx) -> Result<Option<Value>, Fail> {
    let Some(rec) = setting_json(ctx, "plaid.cost")? else { return Ok(None) };
    let plan_ok = matches!(rec.at("plaid_plan").as_str(), Some("trial" | "paid" | "unknown"));
    if !rec.is_object() || !plan_ok || !rec.at("recorded_at").is_string() {
        return Ok(None);
    }
    let used = rec.at("production_items_used");
    if !(used.is_i64() || used.is_u64()) || !(0..=1000).contains(&used.as_i64().unwrap_or(-1)) {
        return Ok(None);
    }
    Ok(Some(rec))
}

pub fn current_cost(ctx: &Ctx, items: &[Row]) -> Res {
    let rec = recorded_plan(ctx)?;
    let used = match &rec {
        Some(r) => {
            let added: i64 = ctx.hub.query_row(
                "SELECT count(*) FROM link_requests WHERE mode='add_bank' AND state='done' AND requested_at > ?",
                [r.s("recorded_at")],
                |x| x.get(0),
            )?;
            let store = items.iter().filter(|it| it.at("env").as_str() == Some("production")).count() as i64;
            (r.i("production_items_used") + added).max(store)
        }
        None => 0,
    };
    let add_accounts = json!({"monthly_cents": 0, "available": true, "text": "Free: adds accounts to the bank you already connected (no new connection)."});
    Ok(json!({"add_accounts": add_accounts, "add_bank": add_bank_cost(rec.as_ref(), used), "sources": [
        {"url": "https://plaid.com/docs/account/billing/", "fetched_at": "2026-10-11T04:20:55Z"},
        {"url": "https://plaid.com/docs/link/update-mode/", "fetched_at": "2026-10-11T04:20:55Z"},
        {"url": "https://plaid.com/pricing/", "fetched_at": "2026-10-11T04:20:56Z"}]}))
}

/// What one more bank costs under the recorded plan (None: no plan yet), with `used` connections counted so far.
pub fn add_bank_cost(rec: Option<&Value>, used: i64) -> Value {
    let kind = rec.map(|r| r.s("plaid_plan"));
    let mut add_bank = match kind {
        None => json!({"confirmed": false, "available": false, "monthly_cents": null, "plan": null, "items_used": null,
                       "items_limit": TRIAL_ITEMS, "label": "Choose your Plaid plan", "text": NOT_CONFIRMED}),
        Some("trial") if used < TRIAL_ITEMS => json!({"confirmed": true, "available": true, "monthly_cents": 0, "plan": "trial",
            "items_used": used, "items_limit": TRIAL_ITEMS, "label": format!("free on the Trial plan · {used} of {TRIAL_ITEMS} used"),
            "text": format!("Free on your Plaid Trial plan; uses 1 of {TRIAL_ITEMS} bank connections ({used} used; lifetime, removing one \
does not free a slot). After that, Plaid's paid plan bills each bank monthly at a price shown only in the Plaid dashboard.")}),
        Some("trial") => json!({"confirmed": true, "available": false, "monthly_cents": null, "plan": "trial", "items_used": used,
            "items_limit": TRIAL_ITEMS, "label": format!("all {TRIAL_ITEMS} Trial connections used"),
            "text": format!("All {TRIAL_ITEMS} Trial connections are used: a new bank needs Plaid's paid plan, billed monthly per bank \
at a price shown only in the Plaid dashboard. That is your decision, outside this app.")}),
        Some("unknown") => json!({"confirmed": false, "available": true, "monthly_cents": null, "plan": "unknown", "items_used": used,
            "items_limit": null, "label": "plan not known · cost can't be estimated", "text": UNKNOWN_PLAN}),
        Some(_) => json!({"confirmed": true, "available": true, "monthly_cents": null, "plan": "paid", "items_used": used, "items_limit": null,
            "label": "billed monthly by Plaid",
            "text": "Plaid bills each bank connection monthly on your paid plan, at the price shown in your Plaid dashboard. This adds one more."}),
    };
    let name = rec.and_then(|r| r.at("plan_name").as_str()).filter(|n| plan_kind(n) == kind).or(kind);
    let o = add_bank.as_object_mut().unwrap();
    o.insert("plan_name".into(), name.map_or(Value::Null, Value::from));
    o.insert("after_trial_monthly_cents".into(), Value::Null);
    o.insert("recorded_at".into(), rec.map_or(Value::Null, |r| r.at("recorded_at").clone()));
    add_bank
}

fn link_dir(data_dir: &Path) -> std::path::PathBuf {
    let d = data_dir.join("link");
    let _ = std::fs::DirBuilder::new().recursive(true).create(&d);
    let _ = std::fs::set_permissions(&d, std::fs::Permissions::from_mode(0o700));
    d
}

pub fn session(ctx: &Ctx) -> Res {
    let Some(req) = rows(ctx.hub, "SELECT * FROM link_requests ORDER BY requested_at DESC, id DESC LIMIT 1", [])?.into_iter().next() else {
        return Ok(json!({"state": "idle"}));
    };
    let st: Value = crate::json::read_state(&link_dir(&ctx.cfg.data_dir).join("state.json")).unwrap_or_else(|| json!({}));
    let result = if req.is("result") {
        serde_json::from_str(req.s("result")).map_err(|_| Fail::Crash("JSONDecodeError"))?
    } else {
        Value::Null
    };
    let mut out = json!({"id": req.at("id"), "mode": req.at("mode"), "institution": req.at("institution"), "state": req.at("state"),
        "message": null, "error": req.at("error"), "result": result, "updated_at": req.at("updated_at")});
    let o = out.as_object_mut().unwrap();
    if st.at("id") == req.at("id") {
        for k in ["state", "message", "error", "result", "expires_at", "updated_at"] {
            if !st.at(k).is_null() {
                o.insert(k.into(), st.at(k).clone());
            }
        }
        if o.at("state").as_str() == Some("ready") && st.at("link_token").is_string() {
            o.insert("link_token".into(), st.at("link_token").clone());
        }
    }
    let now = Dt::now_utc().drop_micros();
    match o.at("state").as_str() {
        Some("requested") => {
            let at = parse_dt(req.at("requested_at"))?.ok_or(Fail::Crash("ValueError"))?;
            if dt::seconds(now.minus(&at).ok_or(Fail::Crash("TypeError"))?) > 120.0 {
                o.insert("state".into(), Value::from("failed"));
                o.insert("error".into(), Value::from("the sync helper did not start"));
            }
        }
        Some("ready") if o.is("expires_at") => {
            if let Some(exp) = parse_dt(o.at("expires_at"))?
                && exp.minus(&now).ok_or(Fail::Crash("TypeError"))? < 0 {
                    o.shift_remove("link_token");
                    o.insert("state".into(), Value::from("expired"));
                    o.insert("error".into(), Value::from("the Plaid window closed; start again"));
                }
        }
        _ => {}
    }
    if o.at("state").as_str() != Some("ready") {
        o.shift_remove("link_token");
    }
    let done = matches!(o.at("state").as_str(), Some("done" | "failed" | "cancelled" | "expired"));
    if o.at("state") != req.at("state") && done {
        let error = if o.is("error") {
            Some(crate::py::fstr(o.at("error")).chars().take(200).collect::<String>())
        } else {
            None
        };
        let res = o.at("result").as_object().map(|r| crate::json::dumps_spaced(&Value::Object(r.clone())));
        ctx.hub.execute(
            "UPDATE link_requests SET state=?, error=?, result=?, updated_at=? WHERE id=?",
            rusqlite::params![o.s("state"), error, res, now.isoformat(), crate::db::sql_value(req.at("id"))],
        )?;
    }
    Ok(out)
}

/// Seconds a helper heartbeat stays fresh; the helper writes one every 30.
pub const HELPER_FRESH_S: f64 = 90.0;

/// The commands the app shows for printing the bank key. The helper only says which applies: text it
/// wrote is never shown as a command.
pub const BANK_KEY_DOCKER: &str = "docker compose exec sync plainbook bank-key --show";
pub const BANK_KEY_LOCAL: &str = "plainbook bank-key --show";

/// Where the sync helper publishes `helper.json`: `MONEYHUB_HELPER_DIR`, else `~/.config/plainbook/helper`.
/// The app reads it; only the sync helper should be able to write it (a read-only mount under Compose).
pub fn helper_dir() -> std::path::PathBuf {
    let home = std::path::PathBuf::from(std::env::var_os("HOME").unwrap_or_default());
    match std::env::var("MONEYHUB_HELPER_DIR").ok().filter(|v| !v.is_empty()) {
        Some(v) if v == "~" || v.starts_with("~/") => home.join(v.trim_start_matches('~').trim_start_matches('/')),
        Some(v) => v.into(),
        None => home.join(".config/plainbook/helper"),
    }
}

fn hexes(v: &Value, len: usize) -> bool {
    v.as_str().is_some_and(|s| s.len() == len && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')))
}

/// When the helper saved the recovery code copy it lists, or null.
fn code_at(key: &Value) -> Value {
    key.at("code_at").as_str().filter(|s| (1..=40).contains(&s.len())).map_or(Value::Null, Value::from)
}

/// The sync helper as its heartbeat file (`helper.json` in `helper_dir()`) shows it. `running` is null
/// when there is no heartbeat file, which an older helper behind `MONEYHUB_LINK_HELPER=1` never writes.
pub fn helper(ctx: &Ctx) -> Res {
    let Some(file) = crate::json::read_state(&helper_dir().join("helper.json")) else {
        return Ok(json!({"installed": ctx.cfg.link_helper, "running": null, "heartbeat_at": null, "public_key": null,
            "nonce": null, "sources": {}, "bank_key": null}));
    };
    let age = file.at("heartbeat_at").as_str().and_then(Dt::parse).and_then(|at| Dt::now_utc().minus(&at)).map(dt::seconds);
    let running = age.is_some_and(|a| (-HELPER_FRESH_S..=HELPER_FRESH_S).contains(&a));
    let key = file.at("bank_key");
    let command = if key.at("docker") == &Value::Bool(true) { BANK_KEY_DOCKER } else { BANK_KEY_LOCAL };
    let bank_key = if running && key.at("missing") == &Value::Bool(true) {
        json!({"fingerprint": null, "missing": true, "command": command, "saved": false, "code_at": code_at(key)})
    } else if running && hexes(key.at("fingerprint"), 12) {
        let kept = code_at(key);
        // The helper lists only a recovery code copy it made itself (platform::pairing), sent only after the owner
        // said they kept the code. Or the owner copied the key file with the server command.
        let saved = db::get_setting(ctx.hub, "bank_key.saved")?.as_deref() == key.at("fingerprint").as_str() || !kept.is_null();
        json!({"fingerprint": key.at("fingerprint"), "missing": false, "command": command, "saved": saved, "code_at": kept})
    } else {
        Value::Null
    };
    let sources: Map<String, Value> = ["simplefin", "plaid"]
        .iter()
        .map(|k| (k.to_string(), file.at("sources").at(k).as_str().filter(|v| ["env", "app"].contains(v)).map_or(Value::Null, Value::from)))
        .collect();
    let live = |name: &str| if running { file.at(name).as_str().filter(|v| v.len() <= 128).map_or(Value::Null, Value::from) } else { Value::Null };
    Ok(json!({"installed": true, "running": running, "heartbeat_at": file.at("heartbeat_at"),
        "public_key": live("public_key"), "nonce": live("nonce"), "sources": sources, "bank_key": bank_key}))
}

pub fn connections(ctx: &Ctx) -> Res {
    let items = rows(ctx.money, "SELECT item_id, env, institution_id, institution_name, last_sync_at, last_sync_ok, last_error_code, \
                                 item_error_code, bank_last_success FROM items ORDER BY institution_name, item_id", [])?;
    let link = session(ctx)?;
    let syncing = link.at("state").as_str() == Some("syncing") || sync_state(ctx)?.at("state").as_str() == Some("syncing");
    let env = items.first().map_or(Value::Null, |i| i.at("env").clone());
    let now = Dt::now_utc().drop_micros();
    Ok(json!({"env": env, "institutions": institutions(&items, &money_accounts(ctx)?, syncing, &now)?, "link": link,
        "cost": current_cost(ctx, &items)?, "helper": helper(ctx)?}))
}

#[repr(C)]
struct Tm {
    sec: i32,
    min: i32,
    hour: i32,
    mday: i32,
    mon: i32,
    year: i32,
    wday: i32,
    yday: i32,
    isdst: i32,
    gmtoff: i64,
    zone: *const i8,
}

unsafe extern "C" {
    fn localtime_r(t: *const i64, out: *mut Tm) -> *mut Tm;
    fn mktime(tm: *mut Tm) -> i64;
}

fn local_midnight() -> i64 {
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0);
    unsafe {
        let mut tm: Tm = std::mem::zeroed();
        localtime_r(&now, &mut tm);
        tm.sec = 0;
        tm.min = 0;
        tm.hour = 0;
        tm.isdst = -1;
        mktime(&mut tm)
    }
}

fn utc_stamp(unix: i64) -> String {
    let d = Dt { ord: 719_163 + unix.div_euclid(86_400), us: unix.rem_euclid(86_400) * 1_000_000, off: Some(0) };
    d.isoformat()
}

fn valid_public_key(s: &str) -> bool {
    if s.is_empty() || s.chars().count() > 2048 {
        return false;
    }
    let s = crate::unicode::strip(s);
    let mut bits: u32 = 0;
    let mut n = 0;
    let mut out = Vec::new();
    for c in s.chars() {
        let v = match c {
            'A'..='Z' => c as u32 - 'A' as u32,
            'a'..='z' => c as u32 - 'a' as u32 + 26,
            '0'..='9' => c as u32 - '0' as u32 + 52,
            '-' | '+' => 62,
            '_' | '/' => 63,
            '=' => break,
            _ => continue,
        };
        bits = (bits << 6) | v;
        n += 6;
        if n >= 8 {
            n -= 8;
            out.push((bits >> n) as u8);
            bits &= (1 << n) - 1;
        }
    }
    n < 6 && out.len() == 65 && out[0] == 4
}

fn hostname(url: &str) -> String {
    let rest = url.split_once("://").map_or("", |(_, r)| r);
    let net = rest.split(['/', '?', '#']).next().unwrap_or("");
    let host = net.rsplit_once('@').map_or(net, |(_, h)| h);
    let host = if let Some(h) = host.strip_prefix('[') { h.split(']').next().unwrap_or("") } else { host.split(':').next().unwrap_or("") };
    host.to_lowercase()
}

pub fn push(ctx: &Ctx) -> Res {
    let pub_key = std::fs::read(ctx.cfg.data_dir.join("vapid-public.txt"))
        .ok()
        .and_then(|b| String::from_utf8(b).ok())
        .map(|s| crate::unicode::strip(&s).to_string())
        .filter(|s| valid_public_key(s));
    let last = setting_json(ctx, "push.last_run")?;
    let mut devices = rows(ctx.hub, "SELECT endpoint, device, created_at, last_ok_at, last_status FROM push_subscriptions ORDER BY id", [])?;
    for dev in devices.iter_mut() {
        let host = hostname(dev.s("endpoint"));
        dev.insert("service".into(), Value::from(host));
    }
    let prefs = notification_prefs(ctx.hub)?;
    let mut delivered = rows(ctx.hub, "SELECT title, sent_at, CASE kind WHEN 'low_balance' THEN '#/accounts' WHEN 'high_credit' THEN '#/accounts' WHEN 'budget' THEN '#/plan' WHEN 'large_charge' THEN '#/activity' ELSE '#/home' END AS url FROM push_events WHERE state='sent' AND kind != 'test' ORDER BY sent_at DESC, rowid DESC LIMIT 30", [])?;
    for event in &mut delivered {
        event.insert("body".into(), json!("A money alert is ready. Open Plainbook to review it."));
        if !prefs.get("names").is_some_and(truthy) {
            event.insert("body".into(), json!("A money update is ready. Open Plainbook to review it."));
            event.insert("url".into(), json!("#/home"));
        }
    }
    let now = utc_stamp(std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0));
    let queued: i64 = ctx.hub.query_row("SELECT count(*) FROM push_events WHERE state='queued' AND expires_at > ?", [&now], |r| r.get(0))?;
    let sent: i64 = ctx.hub.query_row("SELECT count(*) FROM push_events WHERE state='sent' AND kind != 'test' AND sent_at >= ?",
                                      [utc_stamp(local_midnight())], |r| r.get(0))?;
    let ready = pub_key.is_some();
    Ok(json!({"ready": ready, "public_key": pub_key,
        "reason": if ready { Value::Null } else { Value::from("The server has no push key yet: run `plainbook push-key --generate` and follow its steps.") },
        "prefs": prefs, "delivered": delivered, "stale_hours": ctx.cfg.stale_hours, "devices": devices, "last_run": last, "queued": queued, "sent_today": sent, "cap": 3, "quiet": "22:00–07:00",
        "test_requested": ctx.cfg.data_dir.join("push-request").exists()}))
}

pub const NOTIFICATION_KEYS: [&str; 10] = ["bill", "unusual", "recap", "amounts", "names", "low_balance", "high_credit", "large_charge", "budget", "safe"];

pub fn notification_prefs(conn: &rusqlite::Connection) -> rusqlite::Result<Map<String, Value>> {
    let stored = crate::db::get_setting(conn, "push.prefs")?.and_then(|s| serde_json::from_str::<Value>(&s).ok());
    let mut out: Map<String, Value> = NOTIFICATION_KEYS.iter().map(|k| (k.to_string(), Value::Bool(stored.as_ref().and_then(|s| s.get(*k)).map(truthy).unwrap_or(matches!(*k, "bill" | "unusual" | "recap" | "amounts" | "names"))))).collect();
    for (k, default) in [("accounts", json!({})), ("large_charge_cents", json!(50000)), ("safe_cents", json!(10000)), ("budget_percent", json!(80))] {
        out.insert(k.into(), stored.as_ref().and_then(|s| s.get(k)).cloned().unwrap_or(default));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cost(name: Option<&str>, used: i64) -> Value {
        let rec = name.map(|n| plan_record(n, 0, "2030-01-01T00:00:00+00:00").expect("known plan"));
        add_bank_cost(rec.as_ref(), used)
    }

    #[test]
    fn each_plan_says_what_another_bank_costs() {
        let paid = "Plaid bills each bank connection monthly on your paid plan, at the price shown in your Plaid dashboard. This adds one more.";
        for (name, plan, confirmed, available, start) in [
            (None, Value::Null, false, false, "Your Plaid plan is not recorded yet"),
            (Some("trial"), "trial".into(), true, true, "Free on your Plaid Trial plan; uses 1 of 10 bank connections (3 used;"),
            (Some("pay-as-you-go"), "paid".into(), true, true, paid),
            (Some("growth"), "paid".into(), true, true, paid),
            (Some("custom"), "paid".into(), true, true, paid),
            (Some("paid"), "paid".into(), true, true, paid),
            (Some("unknown"), "unknown".into(), false, true,
             "We can't estimate what Plaid will charge for another bank because your plan isn't known. Check your Plaid dashboard for the price."),
        ] {
            let c = cost(name, 3);
            assert_eq!((&c["plan"], &c["confirmed"], &c["available"]), (&plan, &Value::from(confirmed), &Value::from(available)), "{name:?}");
            assert_eq!(c["plan_name"], name.map_or(Value::Null, Value::from), "{name:?}");
            assert!(c["text"].as_str().unwrap().starts_with(start), "{name:?}: {}", c["text"]);
        }
        let c = cost(None, 0);
        assert_eq!(c["label"], "Choose your Plaid plan");
    }

    #[test]
    fn trial_turns_add_a_bank_off_at_ten_connections() {
        let c = cost(Some("trial"), 10);
        assert_eq!((&c["available"], &c["label"]), (&Value::Bool(false), &Value::from("all 10 Trial connections used")));
    }

    #[test]
    fn sync_age_reads_plainly() {
        let now = Dt::parse("2030-01-10T12:00:00+00:00").unwrap();
        for (iso, want) in [
            (Value::Null, "Not synced yet"),
            (Value::from("not a time"), "Sync time unknown"),
            (Value::from("2030-01-10T11:30:00Z"), "Just now"),
            (Value::from("2030-01-10T11:00:00+00:00"), "1 hour ago"),
            (Value::from("2030-01-10T09:00:00+00:00"), "3 hours ago"),
            (Value::from("2030-01-07T12:00:00+00:00"), "3 days ago"),
        ] {
            assert_eq!(age_text(&iso, &now).unwrap(), want, "{iso}");
        }
    }

    #[test]
    fn only_listed_plans_make_a_record() {
        assert!(plan_record("free", 0, "x").is_none());
        assert_eq!(plan_record("growth", 0, "x").unwrap()["plaid_plan"], "paid");
        assert_eq!(PLANS.iter().filter_map(|p| plan_kind(p)).count(), PLANS.len());
    }
}
