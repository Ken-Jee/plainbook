use crate::{http::{Out, Req}, hub::{Hub, today}};
use axum::http::Method;
use platform::{agents, query::Query};
use serde_json::{Value, json};
use views::py::Get;

fn label(value: &Value) -> Value {
    value.as_str().map(|text| json!(text.chars().take(120).collect::<String>())).unwrap_or(Value::Null)
}

pub fn snapshot(hub: &mut Hub, request: &Req, grant: &Value) -> Out {
    if request.method != Method::GET {
        return Out::error(405, "method not allowed");
    }
    if !request.query.is_empty() {
        return Out::error(400, "widget snapshot takes no arguments");
    }
    let scopes = match agents::scopes(grant.at("scopes")) {
        Ok(scopes) if scopes.len() == 1 && scopes[0].data_type == "widgets" && scopes[0].mode == "read" => scopes,
        _ => return Out::error(403, "a dedicated read-only widget grant is required"),
    };
    let scope = &scopes[0];
    let day = match today() {
        Ok(day) => day,
        Err(_) => return Out::crash("ValueError"),
    };
    if hub.refresh().is_err() {
        return Out::crash("OperationalError");
    }
    let translated = json!(["balances", "transactions"].map(|kind| {
        let mut s = serde_json::to_value(scope).expect("scope serializes");
        s["data_type"] = json!(kind);
        s
    }));
    let query = match Query::new(&hub.hub, &hub.money.conn, &translated, day) {
        Ok(query) => query.of_app(&*hub),
        Err(e) => return Out::error(e.status, &e.message),
    };
    let transactions = match query.transactions(&json!({"limit":6})) {
        Ok(value) => value,
        Err(e) => return Out::error(e.status, &e.message),
    };
    let mut recent = Vec::new();
    for row in transactions.at("items").as_array().into_iter().flatten() {
        recent.push(json!({"id":row.at("id"),"date":row.at("date"),"amount_cents":row.at("amount_cents"),
            "currency":row.at("currency"),"label":label(row.at("untrusted").at("merchant")),"pending":row.at("pending")}));
    }
    let unrestricted = scope.accounts.is_empty() && scope.date_from.is_none() && scope.date_to.is_none()
        && scope.redaction == "full";
    let mut upcoming = json!({"status":"unavailable","reason":"requires_full_household_scope","items":[],"total":null,"truncated":false});
    let mut safe = json!({"status":"unavailable","reason":"requires_full_household_scope","amount_cents":null,"currency":null,"until":null});
    if unrestricted {
        let data = match hub.data() {
            Ok(data) => data,
            Err(_) => return Out::crash("OperationalError"),
        };
        let accounts = data.d.at("accounts").as_array().map(Vec::as_slice).unwrap_or(&[]);
        // An upload without a balance has no balance currency. The exclusion
        // flag checks actual balance and transaction rows, including missing codes.
        if accounts.is_empty() || accounts.iter().any(|row| row.at("currency_excluded") == true) {
            upcoming = json!({"status":"unavailable","reason":"unsupported_household_currency","items":[],"total":null,"truncated":false});
            safe = json!({"status":"unavailable","reason":"unsupported_household_currency","amount_cents":null,"currency":null,"until":null});
        } else {
        let mut rows = Vec::new();
        let active: Vec<&Value> = data.d.at("pay").at("active").as_array().into_iter().flatten().map(|p| p.at("key")).collect();
        for row in data.d.at("projection").at("occurrences").as_array().into_iter().flatten() {
            // A late bill still takes money; pay you switched off never comes.
            if row.s("date") < day.iso().as_str() && row.at("late") != true { continue; }
            if row.s("kind") == "pay" && !active.contains(&row.at("key")) { continue; }
            rows.push(json!({"id":platform::hash(format!("{}:{}",row.s("key"),row.s("orig_date"))),"date":row.at("date"),"kind":row.at("kind"),
                "amount_cents":row.at("amount_cents"),"currency":"USD","label":label(row.at("label"))}));
        }
        rows.sort_by(|a,b| a.s("date").cmp(b.s("date")));
        let total = rows.len();
        rows.truncate(6);
        upcoming = json!({"status":"available","reason":null,"items":rows,"total":total,"truncated":total>6});
        let source = data.d.at("safe");
        let complete = source.at("complete").as_bool() == Some(true);
        safe = json!({"status":if complete {"available"} else {"unavailable"},
            "reason":if complete {Value::Null} else {json!("incomplete_source_data")},
            "amount_cents":if complete {source.at("safe_cents").clone()} else {Value::Null},
            "currency":"USD","until":source.at("until")});
        }
    }
    let mut visible_scope = serde_json::to_value(scope).expect("scope serializes");
    if scope.redaction == "masked" {
        visible_scope["accounts"] = json!(scope.accounts.iter().map(|account| query.masked_id(account)).collect::<Vec<_>>());
    }
    let mut payload = json!({"version":1,"as_of":day.iso(),"scope":[visible_scope],
        "recent":{"items":recent,"total":transactions.at("total"),"truncated":transactions.at("truncated")},
        "upcoming":upcoming,"safe_to_spend":safe});
    payload["revision"] = json!(platform::hash(agents::canonical(&payload)));
    payload["calculated_at"] = json!(platform::now());
    let actor = match hub.identity.ready(&hub.hub) {
        Ok(actor) => actor,
        Err(_) => return Out::error(401, "sign in"),
    };
    if agents::record_actor(&hub.hub, Some(grant.i("id")), "widget_snapshot", "widgets", "read", true,
        recent.len() as i64, None, Some((&actor.actor_id, &actor.household_id))).is_err() {
        return Out::crash("OperationalError");
    }
    Out::json(200, &payload)
}
