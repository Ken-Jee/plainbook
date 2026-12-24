use super::txn::{Sql, fetch, sql_int, sql_truthy, str_or_none, text};
use super::{Body, R, api, crash, int_field, now, s200, set_setting, str_field};
use crate::hub::Hub;
use rusqlite::params;
use serde_json::{Map, Value, json};
use std::path::Path;
use views::dt::Dt;
use views::py::Get;

const MAX_SUBSCRIPTIONS: i64 = 6;
const TEST_COOLDOWN_US: i64 = 2 * 60 * 1_000_000;
const ALLOWED_HOSTS: [&str; 3] = [
    "web.push.apple.com",
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
];
const ALLOWED_SUFFIXES: [&str; 3] = [
    ".push.apple.com",
    ".notify.windows.com",
    ".push.services.mozilla.com",
];

fn io_fail(e: std::io::Error) -> views::Fail {
    views::Fail::Crash(super::io_class(&e))
}

fn write_marker(dir: &Path, name: &str, body: &str) -> R<()> {
    std::fs::write(dir.join(name), body).map_err(io_fail)
}

fn now_utc_s() -> Dt {
    Dt::now_utc().drop_micros()
}

fn parse_dt(v: &Value) -> R<Dt> {
    match v.as_str() {
        Some(s) => Dt::parse(s).map_or_else(|| crash("ValueError"), Ok),
        None => crash("TypeError"),
    }
}

fn sync_state(hub: &Hub) -> R<Map<String, Value>> {
    let st = match views::db::get_setting(&hub.hub, "sync.state")?.filter(|s| !s.is_empty()) {
        Some(raw) => serde_json::from_str::<Value>(&raw)
            .map_err(|_| views::Fail::Crash("JSONDecodeError"))?,
        None => json!({"state": "idle"}),
    };
    let Value::Object(mut st) = st else {
        return crash("AttributeError");
    };
    let fin = st.at("finished_at").clone();
    if views::py::truthy(&fin) {
        let until = parse_dt(&fin)?
            .plus(10 * 60 * 1_000_000)
            .ok_or(views::Fail::Crash("OverflowError"))?;
        // A finish in the future comes from a clock that was wrong.
        let left = until.minus(&now_utc_s()).ok_or(views::Fail::Crash("TypeError"))?;
        let cool = left > 0 && left <= 10 * 60 * 1_000_000;
        st.insert("cooldown_until".into(), until.isoformat().into());
        st.insert("cooldown".into(), cool.into());
    } else {
        st.insert("cooldown".into(), false.into());
    }
    Ok(st)
}

fn sync_marker_request(hub: &Hub) -> R<Value> {
    let mut st = sync_state(hub)?;
    let configured = if hub.cfg.bank_source.is_some() {
        hub.cfg.bank_source.clone()
    } else {
        hub_store::hubdb::get_setting(&hub.hub, "sync.source")?
    };
    if configured.as_deref().is_none_or(str::is_empty) {
        st.insert("accepted".into(), false.into());
        st.insert("reason".into(), crate::oss_jobs::NO_SOURCE.into());
        return Ok(Value::Object(st));
    }
    let running = matches!(st.at("state").as_str(), Some("requested" | "syncing"));
    if running {
        let started = views::py::or(st.at("requested_at"), st.at("started_at")).clone();
        let stale = views::py::truthy(&started) && {
            let span = now_utc_s()
                .minus(&parse_dt(&started)?)
                .ok_or(views::Fail::Crash("TypeError"))?;
            views::dt::seconds(span).abs() > 1800.0
        };
        if !stale {
            st.insert("accepted".into(), false.into());
            st.insert("reason".into(), "already running".into());
            return Ok(Value::Object(st));
        }
        let mut fresh = Map::new();
        fresh.insert("state".into(), "failed".into());
        fresh.insert("error".into(), "the previous request never finished".into());
        fresh.insert("finished_at".into(), now_utc_s().isoformat().into());
        st = fresh;
    }
    if st.is("cooldown") {
        st.insert("accepted".into(), false.into());
        st.insert("reason".into(), "cooldown".into());
        return Ok(Value::Object(st));
    }
    let ts = now_utc_s().isoformat();
    hub.hub.execute(
        "INSERT INTO sync_requests(requested_at, state) VALUES(?,?)",
        params![ts, "requested"],
    )?;
    let new = json!({"state": "requested", "requested_at": ts});
    set_setting(hub, "sync.state", &views::json::dumps_spaced(&new))?;
    write_marker(&hub.cfg.data_dir, "sync-request", &format!("{ts}\n"))?;
    Ok(json!({"state": "requested", "requested_at": ts, "accepted": true, "cooldown": false}))
}

pub fn sync_request(hub: &mut Hub) -> R<Value> {
    let res = sync_marker_request(hub)?;
    hub.bump();
    Ok(res)
}

fn goal_view(hub: &mut Hub, gid: i64) -> R<Value> {
    let goals = super::view_json(hub, "/api/goals", &[])?;
    let found = goals
        .as_array()
        .and_then(|gs| gs.iter().find(|g| g["id"].as_i64() == Some(gid)).cloned());
    found.map_or_else(|| crash("StopIteration"), Ok)
}

fn goal_schedule(body: &Body, row: Option<&super::txn::Row>) -> R<(i64, String, Option<String>)> {
    for key in ["target_cents", "saved_cents", "contribution_cents"] {
        if body.get(key).is_some_and(|v| v.as_i64().is_none()) { return api(400, format!("{key} must be whole cents")); }
    }
    let amount = if body.contains_key("contribution_cents") {
        int_field(body, "contribution_cents", true)?.unwrap_or(0)
    } else { row.map_or(0, |r| sql_int(r.get("contribution_cents")).unwrap_or(0)) };
    let cadence = if body.contains_key("contribution_cadence") {
        s200(body, "contribution_cadence")?.unwrap_or_default()
    } else { row.and_then(|r| match r.get("contribution_cadence") { Sql::Text(s) => Some(s.as_str()), _ => None }).unwrap_or("monthly").to_owned() };
    let date = if body.contains_key("contribution_date") { str_or_none(body, "contribution_date")? }
        else { row.and_then(|r| match r.get("contribution_date") { Sql::Text(s) => Some(s.as_str()), _ => None }).map(str::to_owned) };
    if !(0..=10_000_000_000_000).contains(&amount) || !["weekly", "biweekly", "monthly"].contains(&cadence.as_str()) {
        return api(400, "choose a nonnegative contribution and valid frequency");
    }
    if let Some(d) = &date {
        if money_core::Day::parse_iso(d).ok().is_none_or(|day| day.iso() != *d) {
            return api(400, "invalid contribution date");
        }
    }
    if amount > 0 && date.is_none() { return api(400, "choose a contribution date"); }
    Ok((amount, cadence, date))
}

pub fn add_goal(hub: &mut Hub, body: &Body) -> R<Value> {
    let name = s200(body, "name")?.unwrap_or_default();
    let name: String = views::unicode::strip(&name).chars().take(60).collect();
    if name.is_empty() {
        return api(400, "name required");
    }
    let Some(target) = int_field(body, "target_cents", true)? else {
        return crash("TypeError");
    };
    if target <= 0 {
        return api(400, "target must be positive");
    }
    let kind = if s200(body, "kind")?.as_deref() == Some("emergency") {
        "emergency"
    } else {
        "custom"
    };
    let account = str_or_none(body, "account_id")?;
    let saved = int_field(body, "saved_cents", false)?.unwrap_or(0);
    if saved < 0 { return api(400, "saved amount must be nonnegative"); }
    let (amount, cadence, date) = goal_schedule(body, None)?;
    hub.hub.execute(
        "INSERT INTO goals(name, kind, target_cents, account_id, saved_cents, created_at, contribution_cents, contribution_cadence, contribution_date) VALUES(?,?,?,?,?,?,?,?,?)",
        params![name, kind, target, account, saved, now(), amount, cadence, date],
    )?;
    let id = hub.hub.last_insert_rowid();
    hub.bump();
    goal_view(hub, id)
}

pub fn patch_goal(hub: &mut Hub, gid: i64, body: &Body) -> R<Value> {
    let Some(mut row) = fetch(&hub.hub, "SELECT * FROM goals WHERE id=?", [gid])? else {
        return api(404, "no such goal");
    };
    let (amount, cadence, date) = goal_schedule(body, Some(&row))?;
    for k in ["name", "account_id"] {
        if body.contains_key(k) {
            row.set(k, text(s200(body, k)?));
        }
    }
    for k in ["target_cents", "saved_cents"] {
        if body.contains_key(k) {
            row.set(
                k,
                int_field(body, k, false)?.map_or(Sql::Null, Sql::Integer),
            );
        }
    }
    let blank = match row.get("name") {
        Sql::Null => true,
        Sql::Text(t) => views::unicode::strip(t).is_empty(),
        _ => return crash("AttributeError"),
    };
    if blank {
        return api(400, "name required");
    }
    let target = row.get("target_cents").clone();
    let positive = match &target {
        Sql::Integer(i) => *i > 0,
        Sql::Real(f) => *f > 0.0,
        Sql::Null => false,
        _ => return crash("TypeError"),
    };
    if !positive {
        return api(400, "target must be positive");
    }
    if let Some(done) = body.get("done") {
        let v = if views::py::truthy(done) {
            Sql::Text(super::today()?.iso())
        } else {
            Sql::Null
        };
        row.set("done_at", v);
    }
    let account = if sql_truthy(row.get("account_id")) {
        row.get("account_id").clone()
    } else {
        Sql::Null
    };
    let saved = sql_int(row.get("saved_cents"))?;
    if saved < 0 { return api(400, "saved amount must be nonnegative"); }
    hub.hub.execute(
        "UPDATE goals SET name=?, target_cents=?, account_id=?, saved_cents=?, done_at=?, contribution_cents=?, contribution_cadence=?, contribution_date=? WHERE id=?",
        params![row.get("name"), sql_int(&target)?, account, saved, row.get("done_at"), amount, cadence, date, gid],
    )?;
    hub.bump();
    goal_view(hub, gid)
}

pub fn delete_goal(hub: &mut Hub, gid: i64) -> R<Value> {
    let n = hub.hub.execute("DELETE FROM goals WHERE id=?", [gid])?;
    if n == 0 {
        return api(404, "no such goal");
    }
    hub.bump();
    Ok(json!({"deleted": gid}))
}

fn b64u_dec(s: &str) -> Option<Vec<u8>> {
    if s.is_empty() || s.chars().count() > 2048 {
        return None;
    }
    let s = views::unicode::strip(s);
    if !s.is_ascii() {
        return None;
    }
    let padded = format!("{s}{}", "=".repeat((4 - s.len() % 4) % 4));
    let (mut quad, mut pads, mut left, mut out) = (0u32, 0u32, 0u32, Vec::new());
    for c in padded.bytes() {
        if c == b'=' {
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    return Some(out);
                }
            }
            continue;
        }
        let v = match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'-' | b'+' => 62,
            b'_' | b'/' => 63,
            _ => continue,
        } as u32;
        pads = 0;
        match quad {
            0 => {
                left = v;
                quad = 1;
            }
            1 => {
                out.push(((left << 2) | (v >> 4)) as u8);
                left = v & 0x0f;
                quad = 2;
            }
            2 => {
                out.push(((left << 4) | (v >> 2)) as u8);
                left = v & 0x03;
                quad = 3;
            }
            _ => {
                out.push(((left << 6) | v) as u8);
                quad = 0;
            }
        }
    }
    (quad == 0).then_some(out)
}

fn valid_public_key(s: Option<&str>) -> bool {
    b64u_dec(s.unwrap_or("")).is_some_and(|r| r.len() == 65 && r[0] == 4)
}

fn valid_auth(s: Option<&str>) -> bool {
    b64u_dec(s.unwrap_or("")).is_some_and(|r| r.len() == 16)
}

fn public_key(data_dir: &Path) -> R<Option<String>> {
    let raw = match std::fs::read(data_dir.join("vapid-public.txt")) {
        Ok(b) => b,
        Err(_) => return Ok(None),
    };
    let s = String::from_utf8(raw).map_err(|_| views::Fail::Crash("UnicodeDecodeError"))?;
    let s = views::unicode::strip(&s).to_string();
    Ok(valid_public_key(Some(&s)).then_some(s))
}

fn ipv4(s: &str) -> bool {
    let parts: Vec<&str> = s.split('.').collect();
    parts.len() == 4
        && parts.iter().all(|o| {
            !o.is_empty()
                && o.len() <= 3
                && o.bytes().all(|b| b.is_ascii_digit())
                && !(o.len() > 1 && o.starts_with('0'))
                && o.parse::<u32>().is_ok_and(|n| n <= 255)
        })
}

fn ipv6(s: &str) -> bool {
    let addr = match s.split_once('%') {
        Some((a, z)) if !z.is_empty() && !z.contains('%') => a,
        Some(_) => return false,
        None => s,
    };
    let mut parts: Vec<&str> = addr.split(':').collect();
    if parts.len() < 3 {
        return false;
    }
    if parts.last().is_some_and(|p| p.contains('.')) {
        if !parts.pop().is_some_and(ipv4) {
            return false;
        }
        parts.extend(["0", "0"]);
    }
    if parts.len() > 9 {
        return false;
    }
    let n = parts.len();
    let empties: Vec<usize> = (1..n - 1).filter(|&i| parts[i].is_empty()).collect();
    let (hi, lo) = match empties.as_slice() {
        [] => {
            if n != 8 || parts[0].is_empty() || parts[n - 1].is_empty() {
                return false;
            }
            (n, 0)
        }
        [skip] => {
            let (mut hi, mut lo) = (*skip, n - skip - 1);
            if parts[0].is_empty() {
                if hi != 1 {
                    return false;
                }
                hi = 0;
            }
            if parts[n - 1].is_empty() {
                if lo != 1 {
                    return false;
                }
                lo = 0;
            }
            if hi + lo >= 8 {
                return false;
            }
            (hi, lo)
        }
        _ => return false,
    };
    let hextet =
        |h: &&str| !h.is_empty() && h.len() <= 4 && h.bytes().all(|b| b.is_ascii_hexdigit());
    parts[..hi].iter().all(hextet) && parts[n - lo..].iter().all(hextet)
}

fn ip_address(s: &str) -> bool {
    ipv4(s) || ipv6(s)
}

const NFKC_DELIMS: [u32; 19] = [
    0x2047, 0x2048, 0x2049, 0x2100, 0x2101, 0x2105, 0x2106, 0x2a74, 0xfe13, 0xfe16, 0xfe55, 0xfe56,
    0xfe5f, 0xfe6b, 0xff03, 0xff0f, 0xff1a, 0xff1f, 0xff20,
];

struct Split {
    scheme: String,
    netloc: String,
}

fn urlsplit(url: &str) -> Result<Split, ()> {
    let url = url.trim_start_matches(|c: char| c <= ' ');
    let url: String = url
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = String::new();
    let mut rest = url.as_str();
    if let Some(i) = url.find(':') {
        let head = &url[..i];
        let first = head.chars().next();
        if i > 0
            && first.is_some_and(|c| c.is_ascii_alphabetic())
            && head
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
        {
            scheme = head.to_ascii_lowercase();
            rest = &url[i + 1..];
        }
    }
    let mut netloc = String::new();
    if let Some(r) = rest.strip_prefix("//") {
        let end = r.find(['/', '?', '#']).unwrap_or(r.len());
        netloc = r[..end].to_string();
        let (open, close) = (netloc.contains('['), netloc.contains(']'));
        if open != close {
            return Err(());
        }
        if open {
            check_bracketed_netloc(&netloc)?;
        }
    }
    if !netloc.is_ascii() {
        let n: String = netloc
            .chars()
            .filter(|c| !matches!(c, '@' | ':' | '#' | '?'))
            .collect();
        if n.chars().any(|c| NFKC_DELIMS.contains(&(c as u32))) {
            return Err(());
        }
    }
    Ok(Split { scheme, netloc })
}

fn check_bracketed_netloc(netloc: &str) -> Result<(), ()> {
    let hp = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let host = match hp.split_once('[') {
        Some((before, bracketed)) => {
            if !before.is_empty() {
                return Err(());
            }
            let (host, port) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            if !port.is_empty() && !port.starts_with(':') {
                return Err(());
            }
            host
        }
        None => hp.split_once(':').map_or(hp, |(h, _)| h),
    };
    if host.starts_with(['v', 'V']) {
        let b = host.as_bytes();
        let hex = b[1..].iter().take_while(|c| c.is_ascii_hexdigit()).count();
        let ok = hex > 0
            && b.get(1 + hex) == Some(&b'.')
            && !host[2 + hex..].is_empty()
            && !host[2 + hex..].contains('\n');
        return if ok { Ok(()) } else { Err(()) };
    }
    if ipv6(host) { Ok(()) } else { Err(()) }
}

fn hostinfo(netloc: &str) -> (&str, Option<&str>) {
    let hp = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let (host, port) = match hp.split_once('[') {
        Some((_, bracketed)) => {
            let (h, after) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            (h, after.split_once(':').map_or("", |(_, p)| p))
        }
        None => hp.split_once(':').unwrap_or((hp, "")),
    };
    (host, (!port.is_empty()).then_some(port))
}

fn check_endpoint(url: &str) -> Result<(), Option<&'static str>> {
    if url.chars().count() > 1024 || url.contains(['\r', '\n', '\t', ' ']) {
        return Err(Some("bad endpoint"));
    }
    let p = urlsplit(url).map_err(|_| None)?;
    if p.scheme != "https" {
        return Err(Some("endpoint must be https"));
    }
    if p.netloc.contains('@') {
        return Err(Some("endpoint must not carry user info"));
    }
    let (raw_host, port) = hostinfo(&p.netloc);
    let host = raw_host.to_lowercase();
    let port = match port {
        None => 443,
        Some(t) if t.bytes().all(|b| b.is_ascii_digit()) => match t.trim_start_matches('0').len() {
            0 => 443,
            n if n > 5 => return Err(Some("bad port")),
            _ => match t.parse::<u32>() {
                Ok(n) if n <= 65535 => n,
                _ => return Err(Some("bad port")),
            },
        },
        Some(_) => return Err(Some("bad port")),
    };
    if port != 443 {
        return Err(Some("endpoint must use port 443"));
    }
    if ip_address(&host) {
        return Err(Some("endpoint must be a push service name, not an address"));
    }
    let h = host.trim_end_matches('.');
    let allowed = ALLOWED_HOSTS.contains(&h)
        || ALLOWED_SUFFIXES
            .iter()
            .any(|s| h.ends_with(s) && h.len() > s.len());
    if !allowed {
        return Err(Some("not a known push service"));
    }
    Ok(())
}

fn push_status(hub: &mut Hub) -> R<Value> {
    super::view_json(hub, "/api/push", &[])
}

pub fn push_subscribe(hub: &mut Hub, body: &Body) -> R<Value> {
    let Some(pub_key) = public_key(&hub.cfg.data_dir)? else {
        return api(409, "push is not set up on the server yet");
    };
    let sub = match body.get("subscription") {
        Some(Value::Object(s)) if matches!(s.get("keys"), Some(Value::Object(_))) => s,
        _ => return api(400, "subscription required"),
    };
    let endpoint = str_field(sub, "endpoint", 1024)?.unwrap_or_default();
    match check_endpoint(&endpoint) {
        Ok(()) => {}
        Err(Some(why)) => return api(400, format!("endpoint refused: {why}")),
        Err(None) => return crash("ValueError"),
    }
    let Some(Value::Object(keys)) = sub.get("keys") else {
        return crash("TypeError");
    };
    let p256dh = str_field(keys, "p256dh", 200)?;
    let auth = str_field(keys, "auth", 100)?;
    if !valid_public_key(p256dh.as_deref()) || !valid_auth(auth.as_deref()) {
        return api(400, "bad subscription keys");
    }
    let device = str_field(body, "device", 40)?.unwrap_or_default();
    let device = views::unicode::strip(&device);
    let device = (!device.is_empty()).then_some(device);
    hub.hub.execute(
        "INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, device, created_at) VALUES(?,?,?,?,?,?) \
         ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth, vapid_pub=excluded.vapid_pub, \
         device=excluded.device, failures=0",
        params![endpoint, p256dh, auth, pub_key, device, now()],
    )?;
    let n: i64 = hub
        .hub
        .query_row("SELECT count(*) FROM push_subscriptions", [], |r| r.get(0))?;
    if n > MAX_SUBSCRIPTIONS {
        hub.hub.execute(
            "DELETE FROM push_subscriptions WHERE id IN (SELECT id FROM push_subscriptions ORDER BY id LIMIT ?)",
            [n - MAX_SUBSCRIPTIONS],
        )?;
    }
    push_status(hub)
}

pub fn push_unsubscribe(hub: &mut Hub, body: &Body) -> R<Value> {
    let Some(endpoint) = str_field(body, "endpoint", 1024)?.filter(|e| !e.is_empty()) else {
        return api(400, "endpoint required");
    };
    hub.hub.execute(
        "DELETE FROM push_subscriptions WHERE endpoint=?",
        [&endpoint],
    )?;
    push_status(hub)
}

fn set_prefs(hub: &Hub, changes: &Body) -> R<()> {
    if let Err(message) = workers::notify::validate_prefs(changes) {
        return api(400, message);
    }
    let tx = rusqlite::Transaction::new_unchecked(&hub.hub, rusqlite::TransactionBehavior::Immediate)?;
    let mut cur =
        workers::notify::prefs(&tx).map_err(|_| views::Fail::Crash("OperationalError"))?;
    let changed = |key: &str| changes.get(key).is_some_and(|v| cur.get(key) != Some(v));
    let affected: Vec<&str> = [
        ("low_balance", changed("low_balance")),
        ("high_credit", changed("high_credit")),
        ("budget", changed("budget") || changed("budget_percent")),
        ("safe", changed("safe") || changed("safe_cents")),
    ]
    .into_iter()
    .filter_map(|(kind, on)| on.then_some(kind))
    .collect();
    if !affected.is_empty() || changed("accounts") {
        let mut states: Value = views::db::get_setting(&tx, "push.crossings")?
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or(json!({}));
        if let Some(states) = states.as_object_mut() {
            for (id, state) in states {
                let kind = id.split(':').next().unwrap_or(id);
                let account_changed = id.split_once(':').is_some_and(|(_, account)| {
                    let field = match kind {
                        "low_balance" => "low_balance_cents",
                        "high_credit" => "high_credit_cents",
                        _ => return false,
                    };
                    changes.get("accounts").is_some_and(|next| next[account][field] != cur["accounts"][account][field])
                });
                if affected.contains(&kind) || account_changed {
                    state["active"] = json!(false);
                    tx.execute(
                        "UPDATE push_events SET state='off' WHERE state='queued' AND key=?",
                        [format!("threshold::{id}:{}", state["n"])],
                    )?;
                }
            }
        }
        for kind in affected {
            tx.execute(
                "UPDATE push_events SET state='off' WHERE state='queued' AND kind=?",
                [kind],
            )?;
        }
        tx.execute("INSERT INTO settings(key,value) VALUES('push.crossings',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [states.to_string()])?;
    }
    for (k, v) in changes {
        cur.insert(k.clone(), v.clone());
    }
    set_setting(
        hub,
        "push.prefs",
        &views::json::dumps_spaced(&Value::Object(cur)),
    )?;
    tx.commit()?;
    Ok(())
}

pub fn set_push_prefs(hub: &mut Hub, body: &Body) -> R<Value> {
    set_prefs(hub, body)?;
    push_status(hub)
}

pub fn push_test(hub: &mut Hub) -> R<Value> {
    let any: Option<i64> = hub
        .hub
        .query_row("SELECT 1 FROM push_subscriptions LIMIT 1", [], |r| r.get(0))
        .ok();
    if any.is_none() {
        return api(409, "no device has notifications on");
    }
    let last = views::db::get_setting(&hub.hub, "push.test_at")?.filter(|s| !s.is_empty());
    let now = Dt::now_utc();
    if let Some(last) = last {
        let last = Dt::parse(&last).ok_or(views::Fail::Crash("ValueError"))?;
        if now.minus(&last).ok_or(views::Fail::Crash("TypeError"))? < TEST_COOLDOWN_US {
            return api(409, "a test was just requested; wait a minute");
        }
    }
    set_setting(hub, "push.test_at", &now.drop_micros().isoformat())?;
    write_marker(
        &hub.cfg.data_dir,
        "push-request",
        &format!("{}\n", now.isoformat()),
    )?;
    let Value::Object(mut out) = push_status(hub)? else {
        return crash("TypeError");
    };
    out.insert("test".into(), "requested".into());
    Ok(Value::Object(out))
}
