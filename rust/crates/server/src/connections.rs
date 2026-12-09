use receipts::pyv::head;
use serde_json::{Map, Value, json};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use views::status::{PLANS, current_cost, helper, opaque, plan_record, session};
use views::{Ctx, Fail};

const MODES: [&str; 3] = ["add_accounts", "add_bank", "reconnect"];
const OPEN_STATES: [&str; 5] = ["requested", "preparing", "ready", "exchanging", "syncing"];

type Res = Result<(u16, Value), Fail>;

fn link_err(status: u16, msg: impl Into<String>, link: Option<Value>) -> Fail {
    let extra = link
        .filter(|l| l.as_object().is_some_and(|o| !o.is_empty()))
        .map(|l| {
            let mut m = Map::new();
            m.insert("link".into(), l);
            m
        });
    Fail::Api(status, msg.into(), extra)
}

fn link_dir(data_dir: &Path) -> std::io::Result<PathBuf> {
    let d = data_dir.join("link");
    hub_store::hubdb::private_dir(&d)?;
    Ok(d)
}

fn write_link(ctx: &Ctx, name: &str, v: &Value) -> Result<(), Fail> {
    let d = link_dir(&ctx.cfg.data_dir).map_err(|_| Fail::Crash("OSError"))?;
    write_json(&d.join(name), v)
}

fn write_json(path: &Path, v: &Value) -> Result<(), Fail> {
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("x");
    let tmp = path.with_file_name(format!(".{name}.{}", crate::auth::random_hex(4)));
    let io = |_| Fail::Crash("OSError");
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)
        .map_err(io)?;
    f.write_all(views::json::dumps_spaced(v).as_bytes())
        .map_err(io)?;
    std::fs::rename(&tmp, path).map_err(io)
}

fn state(cur: &Value) -> &str {
    cur["state"].as_str().unwrap_or("")
}

fn items(ctx: &Ctx) -> Result<Vec<views::db::Row>, Fail> {
    Ok(views::db::rows(
        ctx.money,
        "SELECT item_id, env, institution_id, institution_name, last_sync_at, last_sync_ok, \
        last_error_code, item_error_code, bank_last_success FROM items ORDER BY institution_name, item_id",
        [],
    )?)
}

fn request(ctx: &Ctx, body: &Map<String, Value>) -> Res {
    let h = helper(ctx)?;
    if h["installed"] != Value::Bool(true) {
        return Err(link_err(
            503,
            "connections are not set up on the server yet",
            None,
        ));
    }
    if h["running"] == Value::Bool(false) {
        return Err(link_err(503, NOT_RUNNING, None));
    }
    let mode = body
        .get("mode")
        .and_then(Value::as_str)
        .filter(|m| MODES.contains(m));
    let Some(mode) = mode else {
        return Err(link_err(
            400,
            "mode must be add_accounts, add_bank or reconnect",
            None,
        ));
    };
    let cur = session(ctx)?;
    if OPEN_STATES.contains(&state(&cur)) {
        return Err(link_err(
            409,
            "a connection is already in progress",
            Some(cur),
        ));
    }
    let items = items(ctx)?;
    let (mut item_id, mut institution, mut cost_at, mut cost_text) =
        (Value::Null, Value::Null, Value::Null, Value::Null);
    if mode == "add_bank" {
        if body.get("confirm_cost") != Some(&Value::Bool(true)) {
            return Err(link_err(400, "confirm the cost first", None));
        }
        let text = body.get("cost_text").and_then(Value::as_str);
        let Some(text) =
            text.filter(|t| !views::unicode::strip(t).is_empty() && t.chars().count() <= 600)
        else {
            return Err(link_err(
                400,
                "cost_text: the cost sentence the screen showed",
                None,
            ));
        };
        let served = current_cost(ctx, &items)?["add_bank"].clone();
        if served["plan"].is_null() {
            return Err(link_err(409, "choose your Plaid plan first", None));
        }
        if served["available"] != Value::Bool(true) {
            return Err(link_err(409, served["text"].as_str().unwrap_or(""), None));
        }
        if served["text"].as_str() != Some(text) {
            return Err(link_err(409, "the cost changed; read it again", None));
        }
        cost_at = hub_store::hubdb::now().into();
        cost_text = text.into();
    } else {
        let want = match body.get("institution") {
            None | Some(Value::Null) => None,
            Some(Value::String(s)) => Some(s.as_str()),
            Some(_) => return Err(link_err(400, "bad institution", None)),
        };
        let pick: Vec<_> = items
            .iter()
            .filter(|it| want.is_none_or(|w| opaque("c", &views::py::fstr(&it["item_id"])) == w))
            .collect();
        match pick.as_slice() {
            [] => return Err(link_err(404, "no such bank connection", None)),
            [one] => {
                item_id = one["item_id"].clone();
                institution = opaque("c", &views::py::fstr(&one["item_id"])).into();
            }
            _ => {
                return Err(link_err(
                    400,
                    "institution required: more than one bank is connected",
                    None,
                ));
            }
        }
    }
    let now = hub_store::hubdb::now();
    let compact: String = now[..19]
        .chars()
        .filter(|c| *c != '-' && *c != ':')
        .collect();
    let rid = format!("lr_{compact}_{}", crate::auth::random_hex(2));
    ctx.hub.execute(
        "INSERT INTO link_requests(id, mode, institution, requested_at, cost_confirmed_at, cost_text, state, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        rusqlite::params![rid, mode, views::db::sql_value(&institution), now, views::db::sql_value(&cost_at),
            views::db::sql_value(&cost_text), "requested", now],
    )?;
    let d = link_dir(&ctx.cfg.data_dir).map_err(|_| Fail::Crash("OSError"))?;
    for stale in ["result.json", "exit.json"] {
        let _ = std::fs::remove_file(d.join(stale));
    }
    write_link(
        ctx,
        "request.json",
        &json!({"id": rid, "mode": mode, "item_id": item_id, "requested_at": now,
        "cost_confirmed_at": cost_at, "cost_text": cost_text}),
    )?;
    Ok((202, session(ctx)?))
}

/// Records the Plaid plan the owner picked; the answer is the cost Add a bank shows next.
fn save_plan(ctx: &Ctx, body: &Map<String, Value>) -> Res {
    let Some(name) = body.get("plan").and_then(Value::as_str).filter(|p| PLANS.contains(p)) else {
        return Err(link_err(400, "plan must be trial, pay-as-you-go, growth, custom or unknown", None));
    };
    let used = match body.get("items_used") {
        None | Some(Value::Null) if name != "trial" => 0,
        Some(v) if v.as_i64().is_some_and(|u| (0..=1000).contains(&u)) => v.as_i64().unwrap_or(0),
        _ => {
            return Err(link_err(400, "items_used: the banks already connected on this Plaid account, 0 to 1000", None));
        }
    };
    let rec = plan_record(name, used, &hub_store::hubdb::now()).ok_or(Fail::Crash("ValueError"))?;
    hub_store::hubdb::set_setting(ctx.hub, "plaid.cost", &views::json::dumps_spaced(&rec))?;
    Ok((200, current_cost(ctx, &items(ctx)?)?))
}

const NOT_RUNNING: &str = "the sync helper is not running; start it and try again";

fn setup_name(id: &str) -> Option<String> {
    (id.len() == 32 && id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))).then(|| format!("setup-{id}"))
}

/// Relays bank keys to the sync helper. The browser seals them to the helper's public key; on a page
/// that can't (plain http on a LAN address), `plain` keys are sealed here on arrival and never stored.
fn setup(ctx: &Ctx, body: &Map<String, Value>) -> Res {
    let Some(kind) = body.get("source").and_then(Value::as_str)
        .filter(|k| platform::setup::KINDS.contains(k) || platform::setup::KEY_REQUESTS.contains(k)) else {
        return Err(link_err(400, "source must be simplefin or plaid", None));
    };
    // The bank key's copies are locked by the browser only: the web server never sees a recovery code.
    if platform::setup::KEY_REQUESTS.contains(&kind) && !(body.contains_key("sealed") && !body.contains_key("plain")) {
        return Err(link_err(400, "your browser must lock this itself; open Plainbook over https", None));
    }
    let plain = match (body.get("sealed"), body.get("plain")) {
        (Some(sealed), None) => {
            platform::setup::check(sealed).map_err(|(status, msg)| link_err(status, msg, None))?;
            None
        }
        (None, Some(Value::Object(keys)))
            if keys.len() <= 8 && keys.values().all(|v| v.as_str().is_some_and(|s| s.len() <= 4096)) =>
        {
            Some(keys.clone())
        }
        _ => return Err(link_err(400, "send the keys sealed, or as plain text to seal on the server", None)),
    };
    let h = helper(ctx)?;
    if h["running"] != Value::Bool(true) {
        return Err(link_err(503, NOT_RUNNING, None));
    }
    if h["sources"][kind] == "env" {
        return Err(link_err(409, "set by server settings", None));
    }
    let dir = ctx.cfg.data_dir.join("link");
    let waiting = |n: &str| {
        n.strip_prefix(".claimed-")
            .or_else(|| n.strip_prefix("setup-").and_then(|rest| rest.strip_suffix(".json")))
            .is_some_and(|id| setup_name(id).is_some())
    };
    let pending = std::fs::read_dir(&dir)
        .map_or(0, |entries| entries.flatten().filter(|e| e.file_name().to_str().is_some_and(waiting)).count());
    if pending >= platform::setup::MAX_PENDING {
        return Err(link_err(429, "Too many keys are waiting for the sync helper. Try again in a minute.", None));
    }
    let (sealed, by) = match plain {
        None => (body["sealed"].clone(), "browser"),
        Some(mut keys) => {
            if !keys.contains_key("nonce") {
                keys.insert("nonce".into(), h["nonce"].clone());
            }
            let text = Value::Object(keys).to_string();
            if text.len() > platform::setup::MAX_PLAIN {
                return Err(link_err(413, "the keys are too large", None));
            }
            let public = h["public_key"].as_str().unwrap_or("");
            (platform::setup::seal(public, &text).map_err(|_| link_err(503, NOT_RUNNING, None))?, "server")
        }
    };
    let id = crate::auth::random_hex(16);
    write_link(ctx, &format!("setup-{id}.json"),
        &json!({"id": id, "source": kind, "sealed": sealed, "sealed_by": by, "requested_at": hub_store::hubdb::now()}))?;
    Ok((202, json!({"id": id, "source": kind, "state": "waiting", "sealed_by": by, "error": null})))
}

/// Where a setup request stands: waiting for the helper, done, or failed with a plain reason.
pub fn setup_status(ctx: &Ctx, id: &str) -> Res {
    let dir = ctx.cfg.data_dir.join("link");
    let Some(name) = setup_name(id) else { return Err(link_err(404, "no such setup request", None)) };
    let done = dir.join(format!("{name}.result.json"));
    if let Some(result) = platform::link_job::read_json(&done) {
        // Read once: the browser stops asking after an answer.
        let _ = std::fs::remove_file(&done);
        return Ok((200, json!({"id": id, "source": result["source"], "state": result["state"], "error": result["error"]})));
    }
    let waiting = [format!("{name}.json"), format!(".claimed-{id}")].iter().find_map(|f| platform::link_job::read_json(&dir.join(f)));
    let Some(waiting) = waiting else {
        return Err(link_err(404, "no such setup request", None));
    };
    Ok((200, json!({"id": id, "source": waiting["source"], "state": "waiting", "error": null})))
}

/// Records that the owner saved a copy of the bank key with this fingerprint.
fn bank_key_saved(ctx: &Ctx, body: &Map<String, Value>) -> Res {
    let h = helper(ctx)?;
    let current = h["bank_key"]["fingerprint"].as_str();
    if current.is_none() || body.get("fingerprint").and_then(Value::as_str) != current {
        return Err(link_err(409, "the bank key changed; look at it again", None));
    }
    hub_store::hubdb::set_setting(ctx.hub, "bank_key.saved", current.unwrap_or(""))?;
    Ok((200, helper(ctx)?))
}

fn id_ok(rid: &str) -> bool {
    let b = rid.as_bytes();
    b.len() == 23
        && rid.starts_with("lr_")
        && b[3..11].iter().all(u8::is_ascii_digit)
        && b[11] == b'T'
        && b[12..18].iter().all(u8::is_ascii_digit)
        && b[18] == b'_'
        && b[19..23]
            .iter()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(c))
}

fn open(ctx: &Ctx, rid: &str) -> Result<Value, Fail> {
    if !id_ok(rid) {
        return Err(link_err(404, "no such link session", None));
    }
    let cur = session(ctx)?;
    if cur["id"].as_str() != Some(rid) {
        return Err(link_err(404, "no such link session", None));
    }
    Ok(cur)
}

fn public_token_ok(t: &str) -> bool {
    let rest = t
        .strip_prefix("public-sandbox-")
        .or_else(|| t.strip_prefix("public-production-"));
    let Some(rest) = rest else { return false };
    let parts: Vec<&str> = rest.split('-').collect();
    parts.len() == 5
        && parts.iter().zip([8, 4, 4, 4, 12]).all(|(p, n)| {
            p.len() == n
                && p.bytes()
                    .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
        })
}

fn result(ctx: &Ctx, rid: &str, body: &Map<String, Value>) -> Res {
    let cur = open(ctx, rid)?;
    if state(&cur) != "ready" {
        return Err(link_err(
            409,
            "this connection is not waiting for Plaid",
            Some(cur),
        ));
    }
    let Some(token) = body
        .get("public_token")
        .and_then(Value::as_str)
        .filter(|t| public_token_ok(t))
    else {
        return Err(link_err(400, "bad public_token", None));
    };
    let empty = Map::new();
    let inst = body
        .get("institution")
        .and_then(Value::as_object)
        .unwrap_or(&empty);
    let accts = body
        .get("accounts")
        .and_then(Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let clean: Vec<Value> = accts
        .iter()
        .take(50)
        .filter_map(Value::as_object)
        .map(|a| {
            let mut o = Map::new();
            for k in ["name", "mask", "type", "subtype"] {
                if let Some(v) = a.get(k).filter(|v| !v.is_null()) {
                    o.insert(k.into(), head(&views::py::fstr(v), 40).into());
                }
            }
            Value::Object(o)
        })
        .collect();
    let iid = inst
        .get("institution_id")
        .and_then(Value::as_str)
        .filter(|i| {
            i.strip_prefix("ins_").is_some_and(|d| {
                (1..=12).contains(&d.len()) && d.bytes().all(|c| c.is_ascii_digit())
            })
        });
    let name = inst
        .get("name")
        .filter(|n| views::py::truthy(n))
        .map(|n| head(&views::py::fstr(n), 80).to_string());
    write_link(
        ctx,
        "result.json",
        &json!({"id": rid, "public_token": token, "accounts": clean, "institution_id": iid,
        "institution_name": name}),
    )?;
    Ok((200, session(ctx)?))
}

fn exit(ctx: &Ctx, rid: &str, body: &Map<String, Value>) -> Res {
    let cur = open(ctx, rid)?;
    if !OPEN_STATES.contains(&state(&cur)) {
        return Ok((200, cur));
    }
    let code = match body.get("error_code") {
        None | Some(Value::Null) => Value::Null,
        Some(Value::String(c))
            if (1..=64).contains(&c.len())
                && c.bytes()
                    .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_') =>
        {
            c.clone().into()
        }
        Some(_) => return Err(link_err(400, "bad error_code", None)),
    };
    write_link(ctx, "exit.json", &json!({"id": rid, "error_code": code}))?;
    Ok((200, session(ctx)?))
}

pub fn select<'a>(
    method: &str,
    path: &'a str,
    body: &'a Map<String, Value>,
) -> Option<crate::permission::Protected<'a>> {
    if method != "POST" {
        return None;
    }
    let step: fn(&Ctx, &str, &Map<String, Value>) -> Res =
        match path.strip_prefix("/api/connections/link") {
            None if path == "/api/connections/plan" => |ctx, _, body| save_plan(ctx, body),
            None if path == "/api/connections/setup" => |ctx, _, body| setup(ctx, body),
            None if path == "/api/connections/bank-key" => |ctx, _, body| bank_key_saved(ctx, body),
            Some("") => |ctx, _, body| request(ctx, body),
            Some(rest) => match rest.strip_prefix('/')?.split_once('/')? {
                (rid, "result") if !rid.is_empty() => result,
                (rid, "exit") if !rid.is_empty() => exit,
                _ => return None,
            },
            None => return None,
        };
    let rid = path
        .trim_start_matches("/api/connections/link")
        .trim_start_matches('/')
        .split('/')
        .next()
        .unwrap_or("");
    Some(crate::permission::Protected::new(
        Some(crate::permission::Operation::Connections),
        move |hub, _| {
            let res = crate::hub::today_fail().and_then(|today| step(&hub.ctx(today), rid, body));
    if res.is_ok() {
        hub.bump();
    }
            res.map_or_else(crate::http::fail, |(status, value)| {
                crate::http::Out::json(status, &value)
            })
        },
    ))
}
