pub mod schema;
pub mod store;
use crate::{
    agents,
    query::{Error, Query},
};
use money_core::{Cents, Day};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use views::py::Get;
pub type Result<T> = std::result::Result<T, Error>;
fn output(spec: &Value, rows: Value, value: i64, count: i64, groups: Value, cut: bool) -> Value {
    let mut out = json!({"source":spec.at("source"),"metric":spec.at("metric"),"rows":rows,"value":value,"count":count,"groups":groups,"truncated":cut});
    if let Some(g) = spec.get("group") {
        out["group"] = g.clone();
    }
    out
}
fn sum(rows: &[Value], field: &str) -> Result<i64> {
    Ok(rows
        .iter()
        .try_fold(Cents::ZERO, |n, r| n.checked_add(Cents(r.i(field))))?
        .0)
}
fn groups(rows: &[Value], group: &str, counted: bool, amount: &str, date: &str) -> Result<Value> {
    let mut groups = BTreeMap::<String, (Cents, i64)>::new();
    for row in rows {
        let key = if group == "category" {
            row.at("category")
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("uncategorized")
                .to_string()
        } else {
            let Some(day) = row
                .at(date)
                .as_str()
                .and_then(|s| s.get(..10))
                .and_then(|s| Day::parse_iso(s).ok())
            else {
                continue;
            };
            match group {
                "day" => day.iso(),
                "week" => day
                    .add_days(-(day.weekday() as i64))
                    .map_err(|_| Error::from("bad date"))?
                    .iso(),
                _ => day.month(),
            }
        };
        let entry = groups.entry(key).or_insert((Cents::ZERO, 0));
        entry.0 = entry
            .0
            .checked_add(Cents(if counted { 1 } else { row.i(amount) }))?;
        entry.1 += 1;
    }
    Ok(json!(
        groups
            .into_iter()
            .map(|(key, (value, count))| json!({"key":key,"value":value.0,"count":count}))
            .collect::<Vec<_>>()
    ))
}
fn category(row: &Value, wanted: Option<&str>) -> bool {
    wanted.is_none_or(|s| row.s("category") == s || row.s("category_path") == s)
}
pub fn run(q: &Query<'_>, spec: &Value) -> Result<Value> {
    let spec = schema::query(spec)?;
    let filt = spec.at("filter");
    let counted = spec.s("metric") == "count";
    let limit = spec.at("limit").as_u64().unwrap_or(100) as usize;
    match spec.s("source") {
        "transactions" => {
            let mut args = if filt.is_object() {
                filt.clone()
            } else {
                json!({})
            };
            args["limit"] = json!(limit);
            let found = q.card_transactions(&args)?;
            args["metric"] = spec.at("metric").clone();
            if let Some(group) = spec.get("group") {
                args["group"] = group.clone();
            }
            let summary = q.transaction_summary(&args)?;
            Ok(output(
                &spec,
                found.at("items").clone(),
                summary.i("value"),
                summary.i("count"),
                summary.at("groups").clone(),
                found.at("truncated").as_bool().unwrap_or(false),
            ))
        }
        "balances" => {
            let found = q.accounts("balances", filt.at("account").as_str())?;
            let mut result = output(
                &spec,
                found.at("balances").clone(),
                if counted {
                    found.i("count")
                } else {
                    found.i("net_worth_cents")
                },
                found.i("count"),
                json!([]),
                false,
            );
            result["net_worth"] = found.at("net_worth").clone();
            Ok(result)
        }
        "bills" | "subscriptions" => {
            let bill = spec.s("source") == "bills";
            let found = if bill { q.bills()? } else { q.subscriptions()? };
            let (key, amount, date) = if bill {
                ("bills", "amount_cents", "next_date")
            } else {
                ("subscriptions", "yearly_cents", "next_expected")
            };
            let mut rows = found.at(key).as_array().cloned().unwrap_or_default();
            rows.retain(|r| {
                category(r, filt.at("category").as_str()) && {
                    let stamp = r.at(date).as_str().and_then(|s| s.get(..10));
                    let low = filt.at("from").as_str();
                    let high = filt.at("to").as_str();
                    stamp.map_or(low.is_none() && high.is_none(), |d| {
                        low.is_none_or(|v| d >= v) && high.is_none_or(|v| d <= v)
                    })
                }
            });
            let cut = rows.len() > limit;
            rows.truncate(limit);
            let groups = if let Some(group) = spec.at("group").as_str() {
                groups(&rows, group, counted, amount, date)?
            } else {
                json!([])
            };
            let value = if counted {
                rows.len() as i64
            } else {
                sum(&rows, amount)?
            };
            Ok(output(
                &spec,
                json!(rows),
                value,
                rows.len() as i64,
                groups,
                cut,
            ))
        }
        _ => {
            let period = schema::period(filt)?;
            let found = q.spending_with_counts(period.as_deref(), counted)?;
            let mut rows = found
                .at("by_category")
                .as_array()
                .cloned()
                .unwrap_or_default();
            rows.retain(|r| category(r, filt.at("category").as_str()));
            // The summary names top-level groups only, so a subcategory is added up from its own transactions.
            let part = filt.at("category").as_str().filter(|c| q.tax.depth(c) > 0 && rebuild::taxonomy::OUTFLOW_ROLES.contains(&q.tax.role(c)));
            if let Some(c) = part {
                let own = q.transaction_summary(&json!({"category":c,"from":found.at("from"),"to":found.at("to")}))?;
                if own.i("count") > 0 {
                    rows.push(json!({"category":c,"path":q.tax.path(c),"label":q.tax.label(c),"amount_cents":-own.i("value"),"transaction_count":own.i("count")}));
                }
            }
            let groups = if spec.s("group") == "category" {
                json!(rows.iter().map(|r|json!({"key":r.at("category"),"value":r.at("amount_cents"),"count":1})).collect::<Vec<_>>())
            } else {
                json!([])
            };
            let count = if filt.get("category").is_some() {
                if counted {
                    rows.iter().map(|r| r.i("transaction_count")).sum()
                } else {
                    rows.len() as i64
                }
            } else {
                found.i("transaction_count")
            };
            let value = if counted {
                count
            } else if filt.get("category").is_some() {
                sum(&rows, "amount_cents")?
            } else {
                found.i("total_cents")
            };
            for row in &mut rows {
                row.as_object_mut().unwrap().remove("transaction_count");
            }
            Ok(output(&spec, json!(rows), value, count, groups, false))
        }
    }
}
pub fn render(q: &Query<'_>, layout: &Value, token: Option<i64>) -> Value {
    let mut pages = vec![];
    for page in layout.at("pages").as_array().into_iter().flatten() {
        let mut cards = vec![];
        for card in page.at("cards").as_array().into_iter().flatten() {
            let data = if card.s("widget") == "note" {
                json!({"text":card.at("options").at("text")})
            } else {
                match run(q, card.at("query")) {
                    Ok(data) => data,
                    Err(_) => {
                        if let Some(token) = token {
                            let _ = agents::record(
                                q.hub,
                                Some(token),
                                "render_view_data",
                                "views",
                                "read",
                                false,
                                0,
                                None,
                            );
                        }
                        json!({"error":"this card could not be rendered"})
                    }
                }
            };
            cards.push(json!({"id":card.at("id"),"title":card.at("title"),"widget":card.at("widget"),"data":data}));
        }
        pages.push(json!({"id":page.at("id"),"title":page.at("title"),"cards":cards}));
    }
    json!({"version":layout.at("version").as_i64().unwrap_or(1),"pages":pages})
}
pub fn mask_layout(q: &Query<'_>, layout: &mut Value) {
    for page in layout["pages"].as_array_mut().into_iter().flatten() {
        for card in page["cards"].as_array_mut().into_iter().flatten() {
            let kind = if card.at("query").s("source") == "balances" {
                "balances"
            } else {
                "transactions"
            };
            let Some(account) = card
                .at("query")
                .at("filter")
                .at("account")
                .as_str()
                .map(str::to_string)
            else {
                continue;
            };
            if !q.grant.iter().any(|s| {
                s.data_type == kind
                    && s.mode == "read"
                    && s.redaction == "full"
                    && (s.accounts.is_empty() || s.accounts.contains(&account))
            }) {
                card["query"]["filter"]["account"] = json!(q.masked_id(&account));
            }
        }
    }
}
