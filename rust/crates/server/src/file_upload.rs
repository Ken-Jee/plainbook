//! `POST /api/files/upload?name=FILE[&account=NICKNAME][&preset=NAME]`: a bank file (CSV, OFX or QFX) sent as the raw
//! request body. The server drops it in the uploads inbox; the jobs worker imports it, or the server
//! does when no worker is running.
use crate::http::{App, Out};
use crate::permission::{Access, Channel, Operation};
use crate::upload::{locked, stream};
use axum::body::Body;
use axum::http::request::Parts;
use platform::intake::uploads;
use serde_json::json;
use std::os::unix::fs::OpenOptionsExt;
use std::sync::Arc;

fn param(query: &[(String, String)], key: &str) -> Option<String> {
    query.iter().rev().find(|(k, v)| k == key && !v.is_empty()).map(|(_, v)| v.clone())
}

fn allowed(app: &App, cookie: Option<&str>, csrf: Option<&str>, origin: bool) -> Result<(), Out> {
    let actor = app.sessions.resolve(cookie).map_err(|_| Out::error(401, "sign in"))?;
    if !origin {
        return Err(Out::error(403, "cross-site request refused"));
    }
    if !app.sessions.valid_request_token(cookie, csrf) {
        return Err(Out::error(403, crate::auth::REQUEST_TOKEN_ERROR));
    }
    Access { actor, channel: Channel::Browser }.check(&app.hub(), Some(Operation::Connections))
}

pub async fn route(app: &Arc<App>, parts: &Parts, query: &[(String, String)], body: Body) -> Out {
    let cfg = &app.cfg;
    let hdr = |k: &str| parts.headers.get(k).and_then(|v| v.to_str().ok());
    if parts.headers.contains_key("authorization") {
        return Out::error(401, "upload tokens work only for receipt uploads");
    }
    let cookie = crate::auth::token(hdr("cookie"));
    let csrf = hdr(crate::auth::REQUEST_TOKEN_HEADER).map(str::to_owned);
    let origin = crate::auth::origin_ok(&parts.headers, cfg, false);
    let check = move |a: &App| allowed(a, cookie.as_deref(), csrf.as_deref(), origin);
    match locked(app, check.clone()).await {
        Some(Ok(())) => {}
        Some(Err(out)) => return out,
        None => return Out::crash("PanicException"),
    }
    let name = param(query, "name").unwrap_or_default();
    let Some(ext) = uploads::kind(&name) else {
        return Out::error(415, "send a CSV, OFX or QFX file");
    };
    let account = param(query, "account").map(|s| s.trim().to_string()).filter(|s| !s.is_empty());
    if account.as_ref().is_some_and(|s| s.chars().count() > 80 || s.chars().any(char::is_control)) {
        return Out::error(400, "invalid account nickname");
    }
    let preset = param(query, "preset");
    if preset.as_ref().is_some_and(|p| !uploads::preset_names().contains(p)) {
        return Out::error(400, "unknown preset");
    }
    if parts.headers.contains_key("transfer-encoding") {
        return Out::error(411, "length required");
    }
    let Some(length) = hdr("content-length").and_then(views::unicode::int) else {
        return Out::error(411, "length required");
    };
    if length <= 0 {
        return Out::error(400, "empty upload");
    }
    if length as u64 > cfg.intake_max_mb.saturating_mul(1024 * 1024) {
        return Out::error(413, &format!("a bank file can be at most {} MB", cfg.intake_max_mb));
    }
    let inbox = uploads::inbox(&cfg.data_dir);
    let id = crate::auth::random_hex(16);
    let tmp = inbox.join(format!("{id}.part"));
    let file = hub_store::hubdb::private_dir(&inbox).and_then(|()| {
        std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(&tmp)
    });
    let Ok(mut file) = file else {
        return Out::crash("OSError");
    };
    let got = stream(body, length as usize, uploads::HEAD, |head| uploads::head_ok(ext, head), &mut file).await;
    drop(file);
    let refused = match got {
        Ok(Ok(_)) => match locked(app, check).await {
            Some(Ok(())) => None,
            Some(Err(out)) => Some(out),
            None => Some(Out::crash("PanicException")),
        },
        Ok(Err((status, message))) => Some(Out::error(status, message)),
        Err(_) => Some(Out::crash("OSError")),
    };
    if let Some(out) = refused {
        let _ = std::fs::remove_file(&tmp);
        return out;
    }
    match uploads::queue(&cfg.data_dir, &id, &name, preset.as_deref(), account.as_deref()) {
        Ok(()) => {
            let worker = uploads::worker_running(&cfg.data_dir);
            if !worker {
                let cfg = cfg.clone();
                std::thread::spawn(move || {
                    if let Err(e) = uploads::run(&cfg) {
                        eprintln!("uploads: {e}");
                    }
                });
            }
            Out::json(201, &json!({"id": id, "state": "queued", "worker": worker}))
        }
        Err(_) => Out::crash("OSError"),
    }
}

/// `GET /api/files/upload?id=ID`: queued, or the import's result.
pub fn status(app: &App, query: &[(String, String)]) -> Out {
    match uploads::status(&app.cfg.data_dir, &param(query, "id").unwrap_or_default()) {
        Some(got) => Out::json(200, &got),
        None => Out::error(404, "no such upload"),
    }
}
