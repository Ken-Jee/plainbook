pub(crate) mod bills;
pub(crate) mod feedback;
pub(crate) mod plan;
pub(crate) mod series;
pub(crate) mod settings;
pub(crate) mod transaction;
pub(crate) mod txn;
pub(crate) mod valuation;

use crate::hub::Hub;
use money_core::Day;
use serde_json::{Map, Value};
use views::Fail;

pub type Body = Map<String, Value>;
pub type R<T> = Result<T, Fail>;

pub fn api<T>(status: u16, msg: impl Into<String>) -> R<T> {
    Err(Fail::Api(status, msg.into(), None))
}

pub fn crash<T>(class: &'static str) -> R<T> {
    Err(Fail::Crash(class))
}

pub(crate) fn rb(e: rebuild::Error) -> Fail {
    Fail::Crash(match e {
        rebuild::Error::Py(name) => name,
        rebuild::Error::Money(_) => "OverflowError",
        rebuild::Error::Store(e) => return e.into(),
        rebuild::Error::Contract(_) => "ValueError",
    })
}

pub(crate) fn io_class(e: &std::io::Error) -> &'static str {
    use std::io::ErrorKind::*;
    match e.kind() {
        NotFound => "FileNotFoundError",
        PermissionDenied => "PermissionError",
        IsADirectory => "IsADirectoryError",
        _ => "OSError",
    }
}

pub fn str_field(body: &Body, key: &str, max_len: usize) -> R<Option<String>> {
    match body.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.chars().take(max_len).collect())),
        Some(_) => api(400, format!("{key} must be a string")),
    }
}

pub fn s200(body: &Body, key: &str) -> R<Option<String>> {
    str_field(body, key, 200)
}

pub fn int_field(body: &Body, key: &str, required: bool) -> R<Option<i64>> {
    let v = match body.get(key) {
        None | Some(Value::Null) if required => return api(400, format!("{key} required")),
        None | Some(Value::Null) => return Ok(None),
        Some(v) => v,
    };
    let bad = || api(400, format!("{key} must be a number"));
    let n: Option<i128> = match v {
        Value::Number(n) => match n.as_i64() {
            Some(i) => Some(i as i128),
            None => match n.as_u64() {
                Some(u) => Some(u as i128),
                None => {
                    let f = n.as_f64().unwrap_or(f64::NAN);
                    if !f.is_finite() {
                        return bad();
                    }
                    Some(if f.abs() >= 1e30 { f.signum() as i128 * 10i128.pow(30) } else { f.trunc() as i128 })
                }
            },
        },
        Value::String(s) => py_int(s),
        _ => return bad(),
    };
    match n {
        None => bad(),
        Some(n) if n.abs() > 10i128.pow(13) => api(400, format!("{key} out of range")),
        Some(n) => Ok(Some(n as i64)),
    }
}

pub fn py_int(s: &str) -> Option<i128> {
    let t = views::unicode::strip(s);
    let (neg, t) = match t.strip_prefix('-') {
        Some(r) => (true, r),
        None => (false, t.strip_prefix('+').unwrap_or(t)),
    };
    if t.is_empty() || t.starts_with('_') || t.ends_with('_') || t.contains("__") {
        return None;
    }
    let mut v: i128 = 0;
    for c in t.chars() {
        if c == '_' {
            continue;
        }
        let d = views::unicode::digit(c)? as i128;
        v = (v.saturating_mul(10).saturating_add(d)).min(10i128.pow(30));
    }
    Some(if neg { -v } else { v })
}

pub fn date_field(body: &Body, key: &str) -> R<Option<String>> {
    match str_field(body, key, 10)? {
        None => Ok(None),
        Some(v) if v.is_empty() => Ok(None),
        Some(v) => match Day::parse_iso(&v) {
            Ok(d) => Ok(Some(d.to_string())),
            Err(_) => api(400, format!("{key} must be YYYY-MM-DD")),
        },
    }
}

pub fn month(v: Option<&str>, default: &str) -> R<String> {
    views::month_arg(v.filter(|s| !s.is_empty()), default)
}

pub fn iso_shape(v: &str) -> bool {
    let c: Vec<char> = v.chars().collect();
    c.len() == 10
        && c.iter().enumerate().all(|(i, ch)| {
            if i == 4 || i == 7 { *ch == '-' } else { views::unicode::digit(*ch).is_some()
            }
        })
}

pub fn iso_ok(v: &str) -> bool {
    Day::parse_iso(v).is_ok()
}

pub fn truthy(body: &Body, k: &str) -> bool {
    body.get(k).is_some_and(views::py::truthy)
}

fn segment<'p>(path: &'p str, prefix: &str) -> Option<&'p str> {
    path.strip_prefix(prefix).filter(|s| !s.is_empty() && !s.contains('/'))
}

fn rest<'p>(path: &'p str, prefix: &str) -> Option<&'p str> {
    path.strip_prefix(prefix).filter(|s| !s.is_empty() && !s.contains('\n'))
}

fn digits(s: &str, hi: usize) -> Option<R<i64>> {
    let n = s.chars().count();
    if n == 0 || n > hi || !s.chars().all(|c| views::unicode::digit(c).is_some()) {
        return None;
    }
    Some(match py_int(s) {
        Some(v) if v <= i64::MAX as i128 => Ok(v as i64),
        _ => crash("OverflowError"),
    })
}

fn ascii_class(s: &str, ok: impl Fn(char) -> bool) -> bool {
    !s.is_empty() && s.chars().all(ok)
}

macro_rules! with {
    ($hub:ident, $access:ident, $operation:ident, $status:expr, $result:expr) => {
        Some(crate::permission::Protected::new(
            Some(crate::permission::Operation::$operation),
            move |$hub, $access| match $result {
                Ok(value) => crate::http::Out::json($status, &value),
                Err(error) => crate::http::fail(error),
            },
        ))
    };
}

pub fn select<'a>(
    method: &str,
    path: &'a str,
    query: &'a [(String, String)],
    body: &'a Body,
) -> Option<crate::permission::Protected<'a>> {
    let m = method;
    if m == "PUT" && let Some(aid) = path.strip_prefix("/api/account-classifications/") {
        return with!(hub, _access, FinancialWrite, 200, valuation::classify(hub, aid, body));
    }
    if m == "POST" && path == "/api/valuations/snapshots" {
        return with!(hub, _access, FinancialWrite, 201, valuation::snapshot(hub));
    }
    for (prefix, kind) in [("/api/manual-assets", "asset"), ("/api/manual-debts", "debt"),
    ] {
        if path == prefix && m == "POST" {
            return with!(hub, _access, FinancialWrite, 201, valuation::save(hub, kind, None, body)); }
        if let Some(id) = path.strip_prefix(&format!("{prefix}/")).and_then(|s| s.parse::<i64>().ok()) {
            if m == "PUT" { return with!(hub, _access, FinancialWrite, 200, valuation::save(hub, kind, Some(id), body)); }
            if m == "PATCH" { return with!(hub, _access, FinancialWrite, 200, valuation::change(hub, kind, id, body)); }
            if m == "DELETE" { return with!(hub, _access, FinancialWrite, 200, valuation::delete(hub, kind, id)); }
        }
    }
    if let Some(tid) = segment(path, "/api/transactions/")
        && m == "PATCH" {
            return with!(hub, _access, FinancialWrite, 200, txn::patch_transaction(hub, tid, body));
        }
    if let Some(key) = rest(path, "/api/merchants/")
        && m == "PATCH" {
            return with!(hub, _access, FinancialWrite, 200, txn::patch_merchant(hub, key, body));
        }
    match (m, path) {
        ("POST", "/api/taxonomy") => {
            return with!(hub, _access, FinancialWrite, 201, txn::add_node(hub, body));
        }
        ("POST", "/api/rules") => {
            return with!(hub, _access, FinancialWrite, 201, txn::add_rule(hub, body));
        }
        ("PUT", "/api/plan") => {
            return with!(hub, _access, FinancialWrite, 200, plan::set_budget(hub, body));
        }
        ("POST", "/api/plan/suggest") => {
            return with!(hub, _access, FinancialWrite, 200, plan::adopt_suggestions(hub));
        }
        ("POST", "/api/subscriptions/confirm") => {
            return with!(hub, _access, FinancialWrite, 200, plan::confirm_subs(hub, body));
        }
        ("POST", "/api/entries") => {
            return with!(hub, _access, FinancialWrite, 201, plan::add_entry(hub, body));
        }
        ("POST", "/api/planner/carry") => {
            return with!(hub, _access, FinancialWrite, 200, series::set_planner_carry(hub, body));
        }
        ("POST", "/api/series-rules") => {
            return with!(hub, _access, FinancialWrite, 201, series::add_series_rule(hub, body));
        }
        ("GET", "/api/series-rules/day-bounds") => {
            return with!(hub, _access, FinancialRead, 200, series::forward_day_bounds(hub, query));
        }
        ("POST", "/api/pay-series") => {
            return with!(hub, _access, FinancialWrite, 201, series::add_pay_series(hub, body));
        }
        ("POST", "/api/bills") => {
            return with!(hub, _access, FinancialWrite, 201, bills::add_bill(hub, body));
        }
        ("POST", "/api/feedback") => {
            return with!(hub, access, FinancialWrite, 201, feedback::feedback(hub, body, access));
        }
        ("POST", "/api/sync") => {
            return Some(crate::permission::Protected::new(
                Some(crate::permission::Operation::Connections),
                move |hub, _| match settings::sync_request(hub) {
                    Ok(value) => {
                        let accepted = value.get("accepted").is_some_and(views::py::truthy);
                        crate::http::Out::json(if accepted { 202 } else { 409 }, &value)
                    }
                    Err(error) => crate::http::fail(error),
                },
            ));
        }
        ("POST", "/api/goals") => {
            return with!(hub, _access, FinancialWrite, 201, settings::add_goal(hub, body));
        }
        ("POST", "/api/push/subscribe") => {
            return with!(hub, _access, Security, 200, settings::push_subscribe(hub, body));
        }
        ("POST", "/api/push/unsubscribe") => {
            return with!(hub, _access, Security, 200, settings::push_unsubscribe(hub, body));
        }
        ("PUT", "/api/push/prefs") => {
            return with!(hub, _access, Security, 200, settings::set_push_prefs(hub, body));
        }
        ("POST", "/api/push/test") => {
            return with!(hub, _access, Security, 202, settings::push_test(hub));
        }
        _ => {}
    }
    if let Some(nid) = segment(path, "/api/taxonomy/")
        && m == "PATCH" {
            return with!(hub, _access, FinancialWrite, 200, txn::patch_node(hub, nid, body));
        }
    if let Some(r) = path.strip_prefix("/api/rules/").and_then(|s| digits(s, usize::MAX))
        && m == "DELETE" {
            return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| txn::delete_rule(hub, id)));
        }
    if let Some(cat) = path.strip_prefix("/api/plan/")
        && m == "DELETE" && ascii_class(cat, |c| {
            c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '.'
        })
    {
        return with!(hub, _access, FinancialWrite, 200, plan::delete_budget(hub, cat, views::Q::new(query).get("month")));
        }
    if let Some(t) = path.strip_prefix("/api/trials/") {
        let (id, undo) = match t.strip_suffix("/undo") {
            Some(id) => (id, true),
            None => (t, false),
        };
        if let Some(r) = digits(id, 9)
            && m == "POST" {
                return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| if undo { plan::trial_undo(hub, id) } else { plan::trial_action(hub, id, body) }));
            }
    }
    if let Some(r) = path.strip_prefix("/api/entries/").and_then(|s| digits(s, 9))
        && m == "PATCH" {
            return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| plan::patch_entry(hub, id, body)));
        }
    if let Some(key) = rest(path, "/api/recurring/")
        && m == "PATCH" {
            return with!(hub, _access, FinancialWrite, 200, plan::mark_recurring(hub, key, body));
        }
    if let Some(t) = path.strip_prefix("/api/series-rules/") {
        for (suffix, redo) in [("/undo", false), ("/redo", true)] {
            if let Some(r) = t.strip_suffix(suffix).and_then(|s| digits(s, 12))
                && m == "POST" {
                    return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| series::undo_redo_series_rule(hub, id, redo)));
                }
        }
    }
    if let Some(r) = path.strip_prefix("/api/pay-series/").and_then(|s| digits(s, 12))
        && m == "PATCH" {
            return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| series::patch_pay_series(hub, id, body)));
        }
    if let Some(r) = path.strip_prefix("/api/bills/").and_then(|s| digits(s, usize::MAX)) {
        match m {
            "PATCH" => {
                return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| bills::patch_bill(hub, id, body)));
            }
            "DELETE" => {
                return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| bills::delete_bill(hub, id)));
            }
            _ => {}
        }
    }
    if let Some(key) = rest(path, "/api/checks/")
        && m == "POST" {
            return with!(hub, access, FinancialWrite, 200, feedback::check_action(hub, key, body, access));
        }
    if let Some(r) = path.strip_prefix("/api/feedback/").and_then(|s| s.strip_suffix("/undo")).and_then(|s| digits(s, 12))
        && m == "POST" {
            return with!(hub, access, FinancialWrite, 200, r.and_then(|id| feedback::undo_feedback(hub, id, access)));
        }
    if let Some(r) = path.strip_prefix("/api/goals/").and_then(|s| digits(s, usize::MAX)) {
        match m {
            "PATCH" => {
                return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| settings::patch_goal(hub, id, body)));
            }
            "DELETE" => {
                return with!(hub, _access, FinancialWrite, 200, r.and_then(|id| settings::delete_goal(hub, id)));
            }
            _ => {}
        }
    }

    None
}

pub fn view_json(hub: &mut Hub, path: &str, query: &[(String, String)]) -> R<Value> {
    let ctx = hub.ctx(today()?);
    let Some(reply) = views::get(&ctx, path, query) else {
        return crash("RuntimeError");
    };
    let v: Value = serde_json::from_slice(&reply.body).map_err(|_| Fail::Crash("ValueError"))?;
    if reply.status == 200 {
        return Ok(v);
    }
    let mut m = match v {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    if reply.status == 500 {
        return crash("RuntimeError");
    }
    let msg = match m.shift_remove("error") {
        Some(Value::String(s)) => s,
        _ => String::new(),
    };
    Err(Fail::Api(reply.status, msg, (!m.is_empty()).then_some(m)))
}

pub fn set_setting(hub: &Hub, key: &str, value: &str) -> R<()> {
    Ok(hub_store::hubdb::set_setting(&hub.hub, key, value)?)
}

pub fn now() -> String {
    hub_store::hubdb::now()
}

pub fn today() -> R<Day> {
    crate::hub::today_fail()
}

pub fn taxonomy(hub: &Hub) -> R<views::tax::Taxonomy> {
    Ok(views::tax::Taxonomy::load(&hub.hub)?)
}
