use crate::http::{Out, fail};
use crate::hub::Hub;
use receipts::pyv::{Fail as RFail, Obj};
use receipts::routes::{self as rr, Route};
use serde_json::{Map, Value};

pub fn rfail(f: RFail) -> Out {
    match f {
        RFail::Api(status, msg) => Out::error(status, &msg),
        RFail::Py(name) => Out::crash(name),
        RFail::Sql(_) => Out::crash("OperationalError"),
    }
}

fn query_obj(query: &[(String, String)]) -> Obj {
    query.iter().map(|(k, v)| (k.clone(), Value::String(v.clone()))).collect()
}

pub fn tax(hub: &Hub) -> Result<receipts::tax::Tax, RFail> {
    Ok(receipts::tax::Tax::from_rows(&receipts::pyv::rows(&hub.hub, "SELECT * FROM taxonomy ORDER BY sort, label", [])?
        .into_iter()
        .map(Value::Object)
        .collect::<Vec<_>>()))
}

fn is_live(hub: &Hub, rid: i64) -> Result<bool, RFail> {
    let rows = receipts::pyv::rows(&hub.hub, "SELECT status FROM receipts WHERE id=?", [rid])?;
    Ok(rows.first().is_some_and(|r| r.get("status").and_then(Value::as_str) != Some("deleted")))
}

fn detail(hub: &Hub, rid: i64) -> Result<Value, Out> {
    let view = if is_live(hub, rid).map_err(rfail)? {
        let d = hub.data().map_err(fail)?;
        rr::View::from_json(&d.d["txns"], &d.d["accounts"], &d.d["bank_amounts"])
    } else {
        rr::View::from_json(&Value::Null, &Value::Null, &Value::Null)
    };
    let t = tax(hub).map_err(rfail)?;
    rr::receipt(&hub.hub, rid, &view, &t).map_err(rfail)
}

pub fn route(hub: &mut Hub, method: &str, path: &str, query: &[(String, String)], body: &Map<String, Value>, access: &crate::permission::Access) -> Out {
    use crate::permission::Operation;
    let route = rr::route(method, path);
    let operation = match route {
        Route::List | Route::Detail(_) | Route::Photo(_) => Operation::ReceiptRead,
        Route::Tokens | Route::Mint | Route::Revoke(_) => Operation::Security,
        Route::Delete(_) => Operation::ReceiptChange,
        Route::NotFound => return Out::error(404, "not found"),
    };
    if let Err(out) = access.check(hub, Some(operation)) { return out; }
    let ok = |v: Result<Value, RFail>, status: u16| v.map_or_else(rfail, |v| Out::json(status, &v));
    match route {
        Route::List => ok(rr::receipts(&hub.hub, &query_obj(query)), 200),
        Route::Tokens => match crate::hub::today_fail() {
            Ok(t) => ok(rr::receipt_tokens(&hub.hub, &t.iso()), 200),
            Err(f) => fail(f),
        },
        Route::Mint => ok(rr::mint_receipt_token(&hub.hub, body), 201),
        Route::Revoke(id) => ok(rr::revoke_receipt_token(&hub.hub, id), 200),
        Route::Detail(id) => detail(hub, id).map_or_else(|o| o, |v| Out::json(200, &v)),
        Route::Photo(id) => match rr::receipt_photo(&hub.hub, id, &query_obj(query), &hub.cfg.data_dir) {
            Ok(p) => match std::fs::read(&p) {
                Ok(b) => Out::new(200, b, "image/jpeg").with("content-disposition", "inline".into()),
                Err(_) => Out::crash("FileNotFoundError"),
            },
            Err(e) => rfail(e),
        },
        Route::Delete(id) => {
            let was_live = is_live(hub, id).unwrap_or(false);
            match rr::delete_receipt(&hub.hub, id, &hub.cfg.data_dir) {
                Ok(paths) => {
                    if was_live {
                        hub.bump();
                    }
                    let removed = paths.iter().filter(|p| p.is_file() && std::fs::remove_file(p).is_ok()).count();
                    Out::json(200, &rr::delete_result(id, removed))
                }
                Err(e) => rfail(e),
            }
        }
        Route::NotFound => Out::error(404, "not found"),
    }
}
