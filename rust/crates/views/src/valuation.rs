use crate::{db::rows, py::Get, Ctx, Res};
use serde_json::{json, Value};

pub fn current(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let accounts: Vec<Value> = v.d.at("accounts").as_array().into_iter().flatten().map(|a| {
        let mut a = a.clone();
        a["valuation_bucket"] = json!(match a.s("type") {
            "depository" | "investment" => "asset",
            "credit" | "loan" => "liability",
            _ => "unclassified",
        });
        a["counted"] = json!(a.s("valuation_bucket") != "unclassified" && a.at("current_cents").as_i64().is_some());
        a
    }).collect();
    let debts = crate::status::debts_value(ctx)?;
    let assets = rows(ctx.hub, "SELECT * FROM assets ORDER BY id", [])?;
    let total = totals(&accounts, &debts, &assets);
    let debt_rows: Vec<Value> = debts.at("rows").as_array().into_iter().flatten().map(|d| {
        let mut d = d.clone();
        let linked = accounts.iter().find(|a| a.is("counted") && matches!(a.s("type"), "credit" | "loan") && a.s("account_id") == d.s("linked_account_id"));
        d["counted"] = json!(linked.is_none());
        d["source"] = json!(if linked.is_some() { "linked_account" } else { "manual_valuation" });
        d["linked_account_name"] = linked.map(|a| a.at("name").clone()).unwrap_or(Value::Null);
        d["counted_cents"] = json!(linked.map(|a| a.i("current_cents")).unwrap_or(d.i("balance_cents")));
        d
    }).collect();
    Ok(json!({"net_worth":total,"assets":assets,"debts":debt_rows,"accounts":accounts,
        "manual_history":rows(ctx.hub,"SELECT * FROM manual_valuations ORDER BY date DESC,kind,item_id",[])?}))
}

pub fn totals(accounts: &[Value], debts: &Value, assets: &[serde_json::Map<String, Value>]) -> Value {
    let mut total = crate::home::net_worth(accounts, debts);
    let manual: i64 = assets.iter().map(|a| a.i("balance_cents")).sum();
    total["manual_assets_cents"] = json!(manual);
    total["assets_cents"] = json!(total.i("assets_cents") + manual);
    total["total_cents"] = json!(total.i("total_cents") + manual);
    total["basis"] = json!("Classified linked balances plus latest dated manual values; linked debts counted once. Unclassified accounts are not counted; their balance sign does not establish asset or debt type.");
    total["provenance"] = json!("linked_balances_and_manual_valuations");
    total
}

pub fn snapshots(ctx: &Ctx) -> Res {
    let data = rows(ctx.hub, "SELECT * FROM valuation_snapshots ORDER BY id", [])?;
    Ok(Value::Array(data.into_iter().map(|mut s| {
        let valuation = serde_json::from_str(s.s("valuation")).unwrap_or(Value::Null);
        s.insert("valuation".into(), valuation);
        s.insert("provenance".into(), json!("saved_valuation"));
        Value::Object(s)
    }).collect()))
}
