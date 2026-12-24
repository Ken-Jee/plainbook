use std::collections::HashMap;
use std::io::Read;
use std::path::{Path, PathBuf};

use indexmap::IndexMap;
use money_core::Cents;
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::categorize::{FOOD, NONFOOD, STATUSES, resolve};
use crate::matching::{LIVE, match_info};
use crate::py;
use crate::pyv::{
    Fail, Obj, R, api, cents, epoch_of, exists, head, i, int_str, loads, now, one_i64, rows, s,
    truthy,
};
use crate::tax::Tax;

pub const TOKEN_DAY_LIMIT: i64 = 30;
pub const COOKIE_DAY_LIMIT: i64 = 200;
pub const SESSION_S: i64 = 180;
pub const MAX_SHOTS: i64 = 6;
pub const MAX_TOKENS: i64 = 10;
pub const ITEM_SCOPES: [&str; 3] = ["this", "store", "everywhere"];
pub const INBOX: &str = "receipts-inbox";
pub const PHOTOS: &str = "receipts";
pub const MARKER: &str = "receipts-request";

pub struct View<'a> {
    pub txns: &'a [Value],
    pub names: HashMap<String, Value>,
    pub bank_amounts: HashMap<String, Value>,
}

impl<'a> View<'a> {
    pub fn from_json(txns: &'a Value, accounts: &Value, bank_amounts: &Value) -> View<'a> {
        let names = accounts
            .as_array()
            .map_or(&[][..], Vec::as_slice)
            .iter()
            .filter_map(|a| {
                Some((
                    a.get("account_id")?.as_str()?.to_string(),
                    a.get("name").cloned().unwrap_or(Value::Null),
                ))
            })
            .collect();
        let bank_amounts = bank_amounts.as_object().map_or(HashMap::new(), |m| {
            m.iter().map(|(k, v)| (k.clone(), v.clone())).collect()
        });
        View {
            txns: txns.as_array().map_or(&[][..], Vec::as_slice),
            names,
            bank_amounts,
        }
    }

    fn amount(&self, tid: &str, t: &Value) -> Value {
        self.bank_amounts
            .get(tid)
            .cloned()
            .unwrap_or_else(|| t.get("amount_cents").cloned().unwrap_or(Value::Null))
    }
}

pub fn str_field(body: &Obj, key: &str, max_len: usize) -> R<Option<String>> {
    match body.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(v)) => Ok(Some(head(v, max_len).to_string())),
        Some(_) => api(400, format!("{key} must be a string")),
    }
}

pub fn qint(q: &Obj, key: &str, default: i64) -> R<i64> {
    let v = match q.get(key) {
        None | Some(Value::Null) => return Ok(default),
        Some(Value::String(x)) if x.is_empty() => return Ok(default),
        Some(v) => v,
    };
    let n = match v {
        Value::String(x) => int_str(x),
        Value::Number(n) => n.as_i64().map(i128::from),
        Value::Bool(b) => Some(*b as i128),
        _ => return Err(Fail::Py("TypeError")),
    };
    match n {
        None => api(400, format!("{key} must be a number")),
        Some(n) => Ok(n.clamp(i64::MIN as i128, i64::MAX as i128) as i64).and_then(|v| {
            if v as i128 == n {
                Ok(v)
            } else {
                Err(Fail::Py("OverflowError"))
            }
        }),
    }
}

pub fn upc_ok(upc: Option<&Value>) -> R<bool> {
    match upc {
        Some(Value::String(u)) if !u.is_empty() => Ok(crate::parse::upc_ok(Some(u))?),
        _ => Ok(false),
    }
}

pub fn line_total(it: &Obj) -> Cents {
    let c = |k: &str| cents(it, k).unwrap_or(Cents::ZERO);
    c("line_cents") - c("discount_cents") + c("tax_cents")
}

pub fn store_label(store: Option<&str>) -> String {
    match store {
        None | Some("") | Some("generic") => "the store".into(),
        Some(st) => st
            .split(py::isspace)
            .filter(|w| !w.is_empty())
            .map(|w| {
                let first: String = w.chars().take(1).collect();
                let rest: String = w.chars().skip(1).collect();
                py::upper(&first) + &rest.to_lowercase()
            })
            .collect::<Vec<_>>()
            .join(" "),
    }
}

fn sha256_hex(b: &[u8]) -> String {
    Sha256::digest(b)
        .iter()
        .map(|x| format!("{x:02x}"))
        .collect()
}

fn token_urlsafe(n: usize) -> R<String> {
    let mut buf = vec![0u8; n];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut buf))
        .map_err(|_| Fail::Py("OSError"))?;
    const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut out = String::new();
    for c in buf.chunks(3) {
        let v = c
            .iter()
            .enumerate()
            .fold(0u32, |acc, (k, b)| acc | (*b as u32) << (16 - 8 * k));
        for k in 0..=c.len() {
            out.push(A[(v >> (18 - 6 * k) & 63) as usize] as char);
        }
    }
    Ok(out)
}

pub fn receipt_token(conn: &Connection, raw: &str) -> R<Option<Obj>> {
    let want = sha256_hex(raw.as_bytes());
    let mut found = None;
    for row in rows(
        conn,
        "SELECT id, token_hash, revoked_at FROM device_tokens",
        [],
    )? {
        let have = s(&row, "token_hash").unwrap_or("").as_bytes();
        let diff = have.len() != want.len()
            || have
                .iter()
                .zip(want.as_bytes())
                .fold(0u8, |acc, (a, b)| acc | (a ^ b))
                != 0;
        if !diff {
            found = Some(row);
        }
    }
    Ok(found)
}

pub fn receipt_quota(
    conn: &Connection,
    token_id: Option<i64>,
    consume: bool,
    today: &str,
) -> R<()> {
    if let Some(tid) = token_id {
        let row = rows(
            conn,
            "SELECT uses_today, day, revoked_at FROM device_tokens WHERE id=?",
            [tid],
        )?
        .pop();
        let Some(row) = row.filter(|r| !truthy(r.get("revoked_at"))) else {
            return api(401, "this upload token was revoked");
        };
        let used = if s(&row, "day") == Some(today) {
            i(&row, "uses_today").unwrap_or(0)
        } else {
            0
        };
        if used >= TOKEN_DAY_LIMIT {
            return api(
                429,
                format!(
                    "this device has sent {TOKEN_DAY_LIMIT} receipts today; try again tomorrow"
                ),
            );
        }
        if consume {
            conn.execute(
                "UPDATE device_tokens SET uses_today=?, day=?, last_used_at=? WHERE id=?",
                params![used + 1, today, now(), tid],
            )?;
        }
        return Ok(());
    }
    let st = loads(crate::pyv::get_setting(conn, "receipts.cookie_uploads")?.as_deref())
        .filter(|v| truthy(Some(v)));
    let used = match &st {
        Some(Value::Object(o)) if o.get("day").and_then(Value::as_str) == Some(today) => {
            match o.get("n") {
                None => 0,
                Some(n) => n.as_i64().ok_or(Fail::Py("TypeError"))?,
            }
        }
        Some(Value::Object(_)) | None => 0,
        Some(_) => return Err(Fail::Py("AttributeError")),
    };
    if used >= COOKIE_DAY_LIMIT {
        return api(
            429,
            format!("{COOKIE_DAY_LIMIT} receipts today already; try again tomorrow"),
        );
    }
    if consume {
        crate::pyv::set_setting(
            conn,
            "receipts.cookie_uploads",
            &crate::pyv::dumps(&json!({"day": today, "n": used + 1})),
        )?;
    }
    Ok(())
}

pub fn receipt_upload_allowed(conn: &Connection, token_id: Option<i64>, today: &str) -> R<()> {
    receipt_quota(conn, token_id, false, today)
}

pub struct Upload<'a> {
    pub mime: &'a str,
    pub size: i64,
    pub raw_sha: &'a str,
    pub token_id: Option<i64>,
    pub session: Option<&'a str>,
}

pub fn receipt_upload(
    conn: &Connection,
    up: &Upload,
    today: &str,
    finalize: &mut dyn FnMut() -> R<String>,
) -> R<(Value, String)> {
    crate::categorize::in_tx(conn, || {
        receipt_quota(conn, up.token_id, true, today)?;
        let stamp = now();
        let source = if up.token_id.is_some() {
            "token"
        } else {
            "camera"
        };
        let (mut rid, mut seq) = (None, 1i64);
        if let Some(session) = up.session.filter(|x| !x.is_empty()) {
            let row = rows(
                conn,
                "SELECT r.id, max(f.seq) AS seq, max(f.created_at) AS last FROM receipts r JOIN receipt_files f ON f.receipt_id=r.id \
                 WHERE r.session_id=? AND r.source=? AND r.status='received' GROUP BY r.id ORDER BY r.id DESC LIMIT 1",
                params![session, source],
            )?
            .pop();
            if let Some(row) = row {
                let a = epoch_of(&stamp).ok_or(Fail::Py("ValueError"))?;
                let b = epoch_of(s(&row, "last").ok_or(Fail::Py("TypeError"))?)
                    .ok_or(Fail::Py("ValueError"))?;
                if a.1 != b.1 {
                    return Err(Fail::Py("TypeError"));
                }
                if a.0 - b.0 <= SESSION_S {
                    let last_seq = i(&row, "seq").unwrap_or(0);
                    if last_seq >= MAX_SHOTS {
                        return api(409, format!("one receipt takes at most {MAX_SHOTS} photos"));
                    }
                    rid = i(&row, "id");
                    seq = last_seq + 1;
                }
            }
        }
        let rid = match rid {
            Some(r) => r,
            None => {
                conn.execute(
                    "INSERT INTO receipts(created_at, updated_at, status, source, session_id) VALUES(?,?,?,?,?)",
                    params![stamp, stamp, "received", source, up.session],
                )?;
                conn.last_insert_rowid()
            }
        };
        let fin = finalize()?;
        conn.execute(
            "INSERT INTO receipt_files(receipt_id, seq, inbox_name, raw_sha256, mime, bytes, created_at) VALUES(?,?,?,?,?,?,?)",
            params![rid, seq, fin, up.raw_sha, up.mime, up.size, stamp],
        )?;
        conn.execute(
            "UPDATE receipts SET updated_at=? WHERE id=?",
            params![stamp, rid],
        )?;
        Ok((
            json!({"id": rid, "status": "received", "photos": seq}),
            stamp,
        ))
    })
}

pub fn mint_receipt_token(conn: &Connection, body: &Obj) -> R<Value> {
    let label = py::strip(&str_field(body, "label", 40)?.unwrap_or_default()).to_string();
    if label.is_empty() {
        return api(400, "label required");
    }
    if one_i64(
        conn,
        "SELECT count(*) FROM device_tokens WHERE revoked_at IS NULL",
        [],
    )? >= MAX_TOKENS
    {
        return api(
            409,
            format!("at most {MAX_TOKENS} live upload tokens; revoke one first"),
        );
    }
    let raw = format!("mhr_{}", token_urlsafe(32)?);
    let stamp = now();
    conn.execute(
        "INSERT INTO device_tokens(label, token_hash, created_at) VALUES(?,?,?)",
        params![label, sha256_hex(raw.as_bytes()), stamp],
    )?;
    Ok(
        json!({"id": conn.last_insert_rowid(), "label": label, "token": raw, "created_at": stamp, "shown_once": true}),
    )
}

pub fn receipt_tokens(conn: &Connection, today: &str) -> R<Value> {
    let items: Vec<Value> = rows(
        conn,
        "SELECT id, label, created_at, last_used_at, revoked_at, uses_today, day FROM device_tokens ORDER BY id",
        [],
    )?
    .into_iter()
    .map(|r| {
        let g = |k: &str| r.get(k).cloned().unwrap_or(Value::Null);
        let uses = if s(&r, "day") == Some(today) { g("uses_today") } else { json!(0) };
        json!({"id": g("id"), "label": g("label"), "created_at": g("created_at"), "last_used_at": g("last_used_at"),
               "revoked_at": g("revoked_at"), "uses_today": uses, "limit_per_day": TOKEN_DAY_LIMIT})
    })
    .collect();
    Ok(json!({ "items": items }))
}

pub fn revoke_receipt_token(conn: &Connection, tid: i64) -> R<Value> {
    let Some(row) = rows(
        conn,
        "SELECT id, revoked_at FROM device_tokens WHERE id=?",
        [tid],
    )?
    .pop() else {
        return api(404, "no such token");
    };
    let stamp = match row.get("revoked_at") {
        Some(v) if truthy(Some(v)) => v.clone(),
        _ => Value::String(now()),
    };
    conn.execute(
        "UPDATE device_tokens SET revoked_at=? WHERE id=?",
        params![crate::pyv::sql_value(&stamp), tid],
    )?;
    Ok(json!({"id": tid, "revoked_at": stamp}))
}

pub fn receipts(conn: &Connection, q: &Obj) -> R<Value> {
    let limit = qint(q, "limit", 50)?.clamp(1, 200);
    let before = qint(q, "before", 0)?;
    let mut out = rows(
        conn,
        "SELECT r.id, r.status, r.source, r.store, r.purchased_at, r.total_cents, r.created_at, r.updated_at, r.duplicate_of, \
         coalesce(r.item_count, (SELECT count(*) FROM receipt_items i WHERE i.receipt_id=r.id)) AS item_count, \
         (SELECT count(*) FROM receipt_files f WHERE f.receipt_id=r.id) AS photos \
         FROM receipts r WHERE r.status != 'deleted' AND (? <= 0 OR r.id < ?) ORDER BY r.id DESC LIMIT ?",
        [before, before, limit + 1],
    )?;
    let more = out.len() > limit as usize;
    out.truncate(limit as usize);
    let rank = |st: Option<&str>| match st {
        Some("linked") => 3,
        Some("pending_hint") => 2,
        Some("asked") => 1,
        _ => 0,
    };
    let mut best: HashMap<String, String> = HashMap::new();
    for ln in rows(
        conn,
        "SELECT receipt_id, state FROM receipt_links WHERE state != 'rejected'",
        [],
    )? {
        let k = ln
            .get("receipt_id")
            .map(Value::to_string)
            .unwrap_or_default();
        if rank(s(&ln, "state")) > rank(best.get(&k).map(String::as_str)) {
            best.insert(k, s(&ln, "state").unwrap_or("").to_string());
        }
    }
    for r in &mut out {
        let k = r.get("id").map(Value::to_string).unwrap_or_default();
        r.insert(
            "link_state".into(),
            best.get(&k).map_or(Value::Null, |v| json!(v)),
        );
    }
    // Totals over every receipt, not only the rows on this page.
    let to_check: i64 = conn.query_row(
        "SELECT count(*) FROM receipts WHERE status IN ('asked','needs_look')",
        [],
        |r| r.get(0),
    )?;
    let mut months = Obj::new();
    for r in rows(
        conn,
        &format!(
            "SELECT substr(purchased_at,1,7) AS month, count(*) AS n, coalesce(sum(total_cents),0) AS cents \
             FROM receipts WHERE coalesce(purchased_at,'')!='' AND status IN ({}) GROUP BY 1 ORDER BY 1 DESC",
            vec!["?"; crate::matching::COUNTING.len()].join(",")
        ),
        rusqlite::params_from_iter(crate::matching::COUNTING),
    )? {
        months.insert(
            s(&r, "month").unwrap_or("").to_string(),
            json!({"count": r.get("n"), "cents": r.get("cents")}),
        );
    }
    let next_before = if more { out.last().and_then(|r| r.get("id")).cloned() } else { None };
    let mut m = Obj::new();
    let count = out.len();
    m.insert("items".into(), Value::Array(out.into_iter().map(Value::Object).collect()));
    m.insert("count".into(), json!(count));
    m.insert("next_before".into(), next_before.unwrap_or(Value::Null));
    m.insert("to_check".into(), json!(to_check));
    m.insert("months".into(), Value::Object(months));
    Ok(Value::Object(m))
}

fn sha_ok(sha: Option<&str>) -> bool {
    sha.is_some_and(|x| {
        x.len() == 64
            && x.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

pub fn receipt(conn: &Connection, rid: i64, view: &View, tax: &Tax) -> R<Value> {
    let Some(row) = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?.pop() else {
        return api(404, "no such receipt");
    };
    let mut r = row.clone();
    r.shift_remove("identity_key");
    let chk = loads(s(&r, "checks")).unwrap_or(Value::Null);
    if let Some(c) = r.get_mut("checks") {
        *c = chk;
    }
    let deleted = s(&r, "status") == Some("deleted");
    let files: Vec<Value> = rows(
        conn,
        "SELECT seq, mime, bytes, created_at, sha256, stripped_at FROM receipt_files WHERE receipt_id=? ORDER BY seq",
        [rid],
    )?
    .into_iter()
    .map(|f| {
        let g = |k: &str| f.get(k).cloned().unwrap_or(Value::Null);
        let photo = truthy(f.get("sha256")) && truthy(f.get("stripped_at")) && !deleted;
        json!({"seq": g("seq"), "mime": g("mime"), "bytes": g("bytes"), "created_at": g("created_at"), "photo": photo})
    })
    .collect();
    r.insert("files".into(), Value::Array(files));
    let items = rows(
        conn,
        "SELECT line, raw_text, description, upc, qty, unit_cents, line_cents, discount_cents, tax_cents, flag, taxed, \
         category, cat_source, confidence FROM receipt_items WHERE receipt_id=? ORDER BY line",
        [rid],
    )?;
    r.insert(
        "items".into(),
        Value::Array(items.into_iter().map(Value::Object).collect()),
    );
    let links = rows(
        conn,
        "SELECT transaction_id, state, category, created_at, updated_at FROM receipt_links WHERE receipt_id=? ORDER BY created_at",
        [rid],
    )?;
    r.insert(
        "links".into(),
        Value::Array(links.iter().cloned().map(Value::Object).collect()),
    );
    r.insert("match".into(), Value::Null);
    r.insert("charge".into(), Value::Null);
    if !deleted {
        let card = match_checks(conn, view, tax)?
            .into_iter()
            .find(|c| c.get("receipt_id").and_then(Value::as_i64) == Some(rid));
        if let Some(mut card) = card {
            let key = card
                .get("key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let mark = rows(conn, "SELECT action FROM check_marks WHERE key=?", [key])?.pop();
            let later = mark.is_some_and(|m| s(&m, "action") == Some("later"));
            if let Value::Object(o) = &mut card {
                o.insert("later".into(), json!(later));
            }
            r.insert("match".into(), card);
        }
        if let Some(live) = links
            .iter()
            .find(|x| LIVE.contains(&s(x, "state").unwrap_or("")))
        {
            let tid = s(live, "transaction_id").unwrap_or("");
            r.insert(
                "charge".into(),
                receipt_charge(view, tax, tid, s(live, "state").unwrap_or(""), &row),
            );
        }
    }
    Ok(Value::Object(r))
}

fn path_of(tax: &Tax, cat: Option<&Value>) -> Value {
    match cat {
        Some(Value::String(c)) => json!(tax.path(c)),
        other => other.cloned().unwrap_or(Value::Null),
    }
}

pub fn pystr(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => "None".into(),
        Some(Value::String(x)) => x.clone(),
        Some(Value::Bool(b)) => if *b { "True" } else { "False" }.into(),
        Some(other) => other.to_string(),
    }
}

pub fn receipt_charge(view: &View, tax: &Tax, tid: &str, state: &str, row: &Obj) -> Value {
    let parts: Vec<&Value> = view
        .txns
        .iter()
        .filter(|x| x.get("split_of").and_then(Value::as_str) == Some(tid))
        .collect();
    let t = view
        .txns
        .iter()
        .find(|x| x.get("transaction_id").and_then(Value::as_str) == Some(tid))
        .or(parts.first().copied());
    let mut out = Obj::new();
    out.insert("transaction_id".into(), json!(tid));
    out.insert("state".into(), json!(state));
    out.insert("found".into(), json!(t.is_some()));
    let Some(t) = t else {
        return Value::Object(out);
    };
    let g = |k: &str| t.get(k).cloned().unwrap_or(Value::Null);
    let has_parts = !parts.is_empty();
    let split_by = if has_parts {
        json!(if parts.iter().any(|p| truthy(p.get("receipt_id"))) {
            "receipt"
        } else {
            "user"
        })
    } else {
        Value::Null
    };
    let acct = t
        .get("account_id")
        .and_then(Value::as_str)
        .and_then(|a| view.names.get(a))
        .cloned()
        .unwrap_or(Value::Null);
    let kept = match_info(row).is_some_and(|m| truthy(m.get("kept")));
    let fields = [
        ("merchant", g("merchant")),
        ("merchant_key", g("merchant_key")),
        ("date", g("date")),
        ("pending", json!(truthy(t.get("pending")))),
        ("account", acct),
        ("amount_cents", view.amount(tid, t)),
        ("category", if has_parts { Value::Null } else { g("category") }),
        ("path", if has_parts { Value::Null } else { path_of(tax, t.get("category")) }),
        ("category_source", if has_parts { Value::Null } else { g("category_source") }),
        ("split_by", split_by),
        ("kept", json!(kept)),
        (
            "parts",
            Value::Array(
                parts
                    .iter()
                    .map(|p| {
                        json!({"category": p.get("category").cloned().unwrap_or(Value::Null), "path": path_of(tax, p.get("category")),
                               "amount_cents": p.get("amount_cents").cloned().unwrap_or(Value::Null)})
                    })
                    .collect(),
            ),
        ),
    ];
    for (k, v) in fields {
        out.insert(k.into(), v);
    }
    Value::Object(out)
}

pub fn match_checks(conn: &Connection, view: &View, tax: &Tax) -> R<Vec<Value>> {
    let _ = tax;
    let mut first: IndexMap<String, &Value> = IndexMap::new();
    for t in view.txns {
        let k = [t.get("split_of"), t.get("transaction_id")]
            .into_iter()
            .find(|v| truthy(*v))
            .flatten()
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        first.entry(k).or_insert(t);
    }
    let mut out = vec![];
    for r in rows(
        conn,
        "SELECT id, store, purchased_at, total_cents, checks FROM receipts WHERE status='asked' AND duplicate_of IS NULL ORDER BY id",
        [],
    )? {
        let m = match loads(s(&r, "checks")) {
            Some(Value::Object(mut o)) => match o.shift_remove("match") {
                Some(Value::Object(m)) => m,
                _ => continue,
            },
            _ => continue,
        };
        let rid = i(&r, "id").unwrap_or(0);
        let store = store_label(s(&r, "store"));
        let total = r
            .get("total_cents")
            .filter(|v| truthy(Some(v)))
            .cloned()
            .unwrap_or(json!(0));
        let mut cands: Vec<Value> = vec![];
        for ln in rows(
            conn,
            "SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='asked' ORDER BY transaction_id",
            [rid],
        )? {
            let tid = s(&ln, "transaction_id").unwrap_or("");
            let Some(t) = first.get(tid) else { continue };
            let g = |k: &str| t.get(k).cloned().unwrap_or(Value::Null);
            let acct = t
                .get("account_id")
                .and_then(Value::as_str)
                .and_then(|a| view.names.get(a))
                .filter(|v| truthy(Some(v)))
                .map_or_else(|| "account".to_string(), |v| pystr(Some(v)));
            let merchant = pystr(t.get("merchant"));
            let date = pystr(t.get("date"));
            let pending = truthy(t.get("pending"));
            let label = format!(
                "{merchant} · {date} · {acct}{}",
                if pending { " · pending" } else { "" }
            );
            cands.push(json!({"action": "link", "id": format!("{rid}:{tid}"), "transaction_id": tid, "label": label,
                "merchant": g("merchant"), "date": g("date"), "amount_cents": view.amount(tid, t), "pending": pending}));
        }
        let reason = m.get("reason").cloned().unwrap_or(Value::Null);
        let rs = reason.as_str();
        let relabel = |c: &Value, label: String| {
            let mut o = c.as_object().cloned().unwrap_or_default();
            o.insert("label".into(), json!(label));
            Value::Object(o)
        };
        let none_opt =
            |label: &str| json!({"action": "none", "id": rid.to_string(), "label": label});
        let (question, options) = if matches!(rs, Some("user_split" | "user_category"))
            && !cands.is_empty()
        {
            let c = &cands[0];
            let what = if rs == Some("user_split") {
                "split"
            } else {
                "category"
            };
            let verb = if what == "split" { "split" } else { "filed" };
            (
                format!(
                    "You {verb} this {store} charge yourself. Use the receipt's {what} instead?"
                ),
                vec![
                    relabel(c, format!("Use the receipt's {what}")),
                    json!({"action": "keep_mine", "id": c["id"].clone(), "label": format!("Keep my {what}")}),
                ],
            )
        } else if rs == Some("amount") && !cands.is_empty() {
            (
                format!(
                    "The {store} charge you picked posted at a different amount than the receipt. Not this charge, or keep waiting for the bank to correct it?"
                ),
                vec![
                    none_opt("Not this charge"),
                    json!({"action": "later", "label": "Keep waiting"}),
                ],
            )
        } else if rs == Some("lines") && !cands.is_empty() {
            (
                format!(
                    "Your {store} receipt has a return or coupon that leaves a category below zero. Match it to this charge and net it into the biggest category?"
                ),
                vec![
                    relabel(&cands[0], "Yes, match it".into()),
                    none_opt("Not this charge"),
                ],
            )
        } else {
            let q = if cands.is_empty() {
                format!("Your {store} charge left the bank's list; no posted charge matches it yet")
            } else {
                format!("Which charge is your {store} receipt?")
            };
            let mut opts = cands.clone();
            opts.push(none_opt(if cands.is_empty() {
                "Stop looking"
            } else {
                "None of these"
            }));
            (q, opts)
        };
        let date = s(&r, "purchased_at")
            .map(|p| head(p, 10).to_string())
            .filter(|d| !d.is_empty());
        out.push(json!({"kind": "match", "key": format!("match:{rid}"), "receipt_id": rid, "merchant": store, "date": date,
            "cents": total, "total_cents": total, "count": cands.len(), "category": null, "path": null, "reason": reason,
            "pending_snapshot": truthy(m.get("pending")), "impact_cents": total, "impact_basis": "the receipt's total",
            "guess": null, "options": options, "candidates": cands, "question": question}));
    }
    Ok(out)
}

pub fn receipt_checks(conn: &Connection, tax: &Tax) -> R<Vec<Value>> {
    let mut by_rid: IndexMap<i64, Vec<Obj>> = IndexMap::new();
    for it in rows(
        conn,
        "SELECT i.* FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id WHERE r.status IN (?,?,?,?,?) \
         AND i.confidence='unconfirmed' ORDER BY i.receipt_id, i.line",
        rusqlite::params_from_iter(STATUSES),
    )? {
        by_rid
            .entry(i(&it, "receipt_id").unwrap_or(0))
            .or_default()
            .push(it);
    }
    if by_rid.is_empty() {
        return Ok(vec![]);
    }
    let marks = vec!["?"; by_rid.len()].join(",");
    let heads: HashMap<i64, Obj> = rows(
        conn,
        &format!("SELECT id, store, purchased_at, total_cents FROM receipts WHERE id IN ({marks})"),
        rusqlite::params_from_iter(by_rid.keys()),
    )?
    .into_iter()
    .map(|r| (i(&r, "id").unwrap_or(0), r))
    .collect();
    let food = resolve(tax, FOOD.0, FOOD.1);
    let nonfood = resolve(tax, NONFOOD.0, NONFOOD.1);
    let mut out = vec![];
    for (rid, its) in &by_rid {
        let r = &heads[rid];
        let store = store_label(s(r, "store"));
        let mut lines: Vec<Value> = vec![];
        let mut totals: Vec<Cents> = vec![];
        for it in its {
            let cat = s(it, "category").filter(|c| tax.has(c)).map(String::from);
            let mut opts = vec![];
            if let Some(c) = &cat {
                opts.push(json!({"action": "category", "category": c, "label": format!("Yes, {}", tax.label(c))}));
            }
            for alt in [&food, &nonfood].into_iter().flatten() {
                if Some(alt) != cat.as_ref() && tax.active(alt) {
                    opts.push(
                        json!({"action": "category", "category": alt, "label": tax.label(alt)}),
                    );
                }
            }
            let src = s(it, "cat_source");
            let basis = match src {
                Some("flag") => json!("how this store's tax letter reads"),
                Some("store_default") => json!(format!("what {store} is filed under")),
                _ => Value::Null,
            };
            let desc = [it.get("description"), it.get("raw_text")]
                .into_iter()
                .find(|v| truthy(*v))
                .flatten()
                .cloned()
                .unwrap_or_else(|| it.get("raw_text").cloned().unwrap_or(Value::Null));
            let guess = cat.as_ref().map_or(Value::Null, |c| {
                json!({"action": "category", "category": c, "label": tax.label(c), "confidence": null,
                       "source": it.get("cat_source").cloned().unwrap_or(Value::Null), "basis": basis})
            });
            opts.truncate(3);
            let total = line_total(it);
            totals.push(total);
            lines.push(json!({"id": format!("{rid}:{}", i(it, "line").unwrap_or(0)), "line": it.get("line").cloned().unwrap_or(Value::Null),
                "description": desc, "cents": total, "category": cat, "path": cat.as_ref().map(|c| tax.path(c)),
                "cat_source": it.get("cat_source").cloned().unwrap_or(Value::Null), "confidence": "unconfirmed", "guess": guess,
                "options": opts, "scopes": ITEM_SCOPES}));
        }
        let cents: Cents = totals.iter().copied().sum();
        let top =
            lines
                .iter()
                .zip(&totals)
                .fold(None::<(&Value, Cents)>, |best, (x, c)| match best {
                    Some(b) if b.1 >= *c => Some(b),
                    _ => Some((x, *c)),
                });
        let top = top.expect("a card has a line").0;
        let n = lines.len();
        let pl = if n != 1 { "s" } else { "" };
        let date = s(r, "purchased_at")
            .map(|p| head(p, 10).to_string())
            .filter(|d| !d.is_empty());
        out.push(json!({"kind": "receipt", "key": format!("receipt:{rid}"), "receipt_id": rid, "merchant": store, "date": date,
            "cents": cents, "count": n, "total_cents": r.get("total_cents").cloned().unwrap_or(Value::Null),
            "category": top["category"].clone(), "path": top["path"].clone(), "impact_cents": cents,
            "impact_basis": format!("{n} unconfirmed line{pl} on this receipt, tax included"), "guess": top["guess"].clone(),
            "options": top["options"].clone(), "lines": lines.clone(),
            "question": format!("{n} line{pl} on your {store} receipt {} a category", if n != 1 { "need" } else { "needs" })}));
    }
    Ok(out)
}

pub fn receipt_photo(conn: &Connection, rid: i64, q: &Obj, data_dir: &Path) -> R<PathBuf> {
    let seq = qint(q, "seq", 1)?;
    let row = rows(
        conn,
        "SELECT f.sha256, f.stripped_at, r.status FROM receipt_files f JOIN receipts r ON r.id=f.receipt_id WHERE f.receipt_id=? AND f.seq=?",
        params![rid, seq],
    )?
    .pop();
    let Some(row) = row else {
        return api(404, "no photo yet");
    };
    let sha = s(&row, "sha256").filter(|x| !x.is_empty());
    if s(&row, "status") == Some("deleted") || !truthy(row.get("stripped_at")) || !sha_ok(sha) {
        return api(404, "no photo yet");
    }
    let p = data_dir
        .join(PHOTOS)
        .join(format!("{}.jpg", sha.unwrap_or("")));
    if !p.is_file() {
        return api(404, "no photo yet");
    }
    Ok(p)
}

pub fn delete_receipt(conn: &Connection, rid: i64, data_dir: &Path) -> R<Vec<PathBuf>> {
    let Some(row) = rows(conn, "SELECT id, status FROM receipts WHERE id=?", [rid])?.pop() else {
        return api(404, "no such receipt");
    };
    if exists(
        conn,
        "SELECT 1 FROM receipt_links WHERE receipt_id=? AND state='linked'",
        [rid],
    )? {
        return api(409, "undo the receipt's match first");
    }
    let stamp = now();
    if s(&row, "status") != Some("deleted") {
        conn.execute(
            "UPDATE receipts SET status='deleted', deleted_at=?, updated_at=? WHERE id=?",
            params![stamp, stamp, rid],
        )?;
    }
    let mut out = vec![];
    for f in rows(
        conn,
        "SELECT inbox_name, sha256 FROM receipt_files WHERE receipt_id=?",
        [rid],
    )? {
        if let Some(name) = s(&f, "inbox_name").filter(|n| !n.is_empty() && !n.contains('/')) {
            out.push(data_dir.join(INBOX).join(name));
        }
        let sha = s(&f, "sha256");
        if sha.is_some_and(|x| !x.is_empty())
            && sha_ok(sha)
            && !exists(
                conn,
                "SELECT 1 FROM receipt_files f JOIN receipts r ON r.id=f.receipt_id WHERE f.sha256=? AND r.status != 'deleted'",
                [sha],
            )?
        {
            out.push(
                data_dir
                    .join(PHOTOS)
                    .join(format!("{}.jpg", sha.unwrap_or(""))),
            );
        }
    }
    Ok(out)
}

pub fn delete_result(rid: i64, removed: usize) -> Value {
    json!({"id": rid, "status": "deleted", "files_removed": removed})
}

pub fn item_changes(before: &[Value], after: &[Value]) -> (i64, Cents, usize) {
    let key = |e: &Value, r: &Value| (e["key"].to_string(), r["line"].to_string());
    let mut old: HashMap<(String, String), &Value> = HashMap::new();
    for e in before.iter().filter(|e| e["table"] == "receipt_items") {
        for r in e["rows"].as_array().map_or(&[][..], Vec::as_slice) {
            old.insert(key(e, r), r);
        }
    }
    let (mut lines, mut cents) = (0, Cents::ZERO);
    let mut receipts: Vec<String> = vec![];
    for e in after.iter().filter(|e| e["table"] == "receipt_items") {
        for r in e["rows"].as_array().map_or(&[][..], Vec::as_slice) {
            let moved = match old.get(&key(e, r)) {
                None => true,
                Some(o) => ["category", "cat_source", "confidence"]
                    .iter()
                    .any(|k| !crate::pyv::py_eq(&o[*k], &r[*k])),
            };
            if moved {
                lines += 1;
                cents += line_total(r.as_object().unwrap_or(&Obj::new()));
                let k = e["key"].to_string();
                if !receipts.contains(&k) {
                    receipts.push(k);
                }
            }
        }
    }
    (lines, cents, receipts.len())
}

pub fn same_rows(stored: &[Value], now: &[Value]) -> bool {
    if stored.len() != now.len() {
        return false;
    }
    let key_str = |v: &Value| match v {
        Value::String(x) => x.clone(),
        other => other.to_string(),
    };
    for (a, b) in stored.iter().zip(now) {
        let (ra, rb) = (a["rows"].as_array(), b["rows"].as_array());
        if a["table"] != b["table"]
            || key_str(&a["key"]) != key_str(&b["key"])
            || ra.map(Vec::len) != rb.map(Vec::len)
        {
            return false;
        }
        for (x, y) in ra.into_iter().flatten().zip(rb.into_iter().flatten()) {
            let x = x.as_object().cloned().unwrap_or_default();
            if x.iter()
                .any(|(k, v)| !crate::pyv::py_eq(v, y.get(k).unwrap_or(&Value::Null)))
            {
                return false;
            }
        }
    }
    true
}

pub fn fmt_cents(cents: Cents) -> String {
    let f = cents.0 as f64 / 100.0;
    let text = if cents.0.unsigned_abs() >= 10000 {
        format!("{f:.0}")
    } else {
        format!("{f:.2}")
    };
    let (sign, body) = text
        .strip_prefix('-')
        .map_or(("", text.as_str()), |b| ("-", b));
    let (int, frac) = body
        .split_once('.')
        .map_or((body, None), |(a, b)| (a, Some(b)));
    let mut grouped = String::new();
    for (k, c) in int.chars().enumerate() {
        if k > 0 && (int.len() - k) % 3 == 0 {
            grouped.push(',');
        }
        grouped.push(c);
    }
    format!(
        "${sign}{grouped}{}",
        frac.map_or(String::new(), |f| format!(".{f}"))
    )
}

pub fn receipt_summary(
    action: &str,
    payload: &Obj,
    imp: &Obj,
    conn: &Connection,
    rid: i64,
    tax: &Tax,
) -> R<String> {
    let n = imp.get("transactions").and_then(Value::as_i64).unwrap_or(0);
    let cents = imp
        .get("cents")
        .and_then(Value::as_i64)
        .map_or(Cents::ZERO, Cents);
    let charges = format!(
        "{n} charge{} ({})",
        if n != 1 { "s" } else { "" },
        fmt_cents(cents)
    );
    Ok(match action {
        "link" => {
            let r = rows(conn, "SELECT status FROM receipts WHERE id=?", [rid])?.pop();
            let ln = rows(
                conn,
                "SELECT category FROM receipt_links WHERE receipt_id=? AND state IN ('linked','pending_hint')",
                [rid],
            )?
            .into_iter()
            .next();
            let parts = one_i64(
                conn,
                "SELECT count(*) FROM txn_splits WHERE receipt_id=? AND source='receipt'",
                [rid],
            )?;
            let merchant = payload
                .get("merchant")
                .filter(|v| truthy(Some(v)))
                .and_then(Value::as_str)
                .unwrap_or("bank");
            let mut text = format!("Matched to the {merchant} charge");
            if r.is_some_and(|r| s(&r, "status") == Some("pending_hint")) {
                text.push_str("; waiting for it to post before splitting");
            } else if parts != 0 {
                text.push_str(&format!("; split into {parts} parts"));
            } else if let Some(c) = ln
                .as_ref()
                .and_then(|l| s(l, "category"))
                .filter(|c| !c.is_empty())
            {
                text.push_str(&format!("; filed as {}", tax.label(c)));
            }
            text
        }
        "keep_mine" => "Kept yours; the receipt stays matched to this charge".into(),
        "none" => {
            let k = payload.get("rejected").and_then(Value::as_i64).unwrap_or(0);
            if k != 0 {
                format!(
                    "None of these: {k} charge{} won't be suggested again",
                    if k != 1 { "s" } else { "" }
                )
            } else {
                "Stopped looking for this receipt's charge".into()
            }
        }
        "unlink" => format!(
            "Not this charge: the receipt's match came off {charges}{}",
            if truthy(payload.get("restored")) {
                "; your own split is back"
            } else {
                ""
            }
        ),
        _ => "This photo is now the receipt that counts; the other one is its duplicate".into(),
    })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Route {
    List,
    Tokens,
    Mint,
    Revoke(i64),
    Detail(i64),
    Photo(i64),
    Delete(i64),
    NotFound,
}

static TOKEN_REVOKE: std::sync::LazyLock<py::Rx> =
    std::sync::LazyLock::new(|| py::Rx::full(r"/api/receipts/tokens/(\d{1,12})/revoke"));
static DETAIL: std::sync::LazyLock<py::Rx> =
    std::sync::LazyLock::new(|| py::Rx::full(r"/api/receipts/(\d{1,12})"));
static PHOTO: std::sync::LazyLock<py::Rx> =
    std::sync::LazyLock::new(|| py::Rx::full(r"/api/receipts/(\d{1,12})/photo"));
static DELETE: std::sync::LazyLock<py::Rx> =
    std::sync::LazyLock::new(|| py::Rx::full(r"/api/receipts/(\d{1,12})/delete"));

pub fn route(method: &str, path: &str) -> Route {
    let m = method.to_uppercase();
    let id = |rx: &py::Rx, want: &str| {
        let c = rx.caps(path).filter(|_| m == want)?;
        Some(py::group(&c, 1).chars().fold(0i64, |acc, ch| {
            acc * 10 + py::decimal(ch).unwrap_or(0) as i64
        }))
    };
    if path == "/api/receipts" && m == "GET" {
        Route::List
    } else if path == "/api/receipts/tokens" && m == "GET" {
        Route::Tokens
    } else if path == "/api/receipts/tokens" && m == "POST" {
        Route::Mint
    } else if let Some(n) = id(&TOKEN_REVOKE, "POST") {
        Route::Revoke(n)
    } else if let Some(n) = id(&DETAIL, "GET") {
        Route::Detail(n)
    } else if let Some(n) = id(&PHOTO, "GET") {
        Route::Photo(n)
    } else if let Some(n) = id(&DELETE, "POST") {
        Route::Delete(n)
    } else {
        Route::NotFound
    }
}
