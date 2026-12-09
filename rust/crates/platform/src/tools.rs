use crate::{
    agents,
    query::{Error, Query},
};
use serde_json::{Value, json};
use std::sync::LazyLock;
use views::py::Get;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Operation {
    ListAccounts,
    GetBalances,
    SearchTransactions,
    ListBills,
    ListSubscriptions,
    SpendingSummary,
    SafeToSpend,
    PaycheckPlan,
    CategorizeTransaction,
    AddNote,
    AddRule,
    GetView,
    SetView,
    RenderViewData,
}

pub fn operation(tool: &Value) -> Option<Operation> {
    let (operation, kind, mode) = match tool.s("name") {
        "list_accounts" => (Operation::ListAccounts, "accounts", "read"),
        "get_balances" => (Operation::GetBalances, "balances", "read"),
        "search_transactions" => (Operation::SearchTransactions, "transactions", "read"),
        "list_bills" => (Operation::ListBills, "bills", "read"),
        "list_subscriptions" => (Operation::ListSubscriptions, "bills", "read"),
        "spending_summary" => (Operation::SpendingSummary, "transactions", "read"),
        "safe_to_spend" => (Operation::SafeToSpend, "bills", "read"),
        "paycheck_plan" => (Operation::PaycheckPlan, "bills", "read"),
        "categorize_transaction" => (Operation::CategorizeTransaction, "transactions", "write"),
        "add_note" => (Operation::AddNote, "transactions", "write"),
        "add_rule" => (Operation::AddRule, "transactions", "write"),
        "get_view" => (Operation::GetView, "views", "read"),
        "set_view" => (Operation::SetView, "views", "write"),
        "render_view_data" => (Operation::RenderViewData, "views", "read"),
        _ => return None,
    };
    (tool.s("data_type") == kind && tool.s("mode") == mode).then_some(operation)
}

pub static TOOLS: LazyLock<Vec<Value>> =
    LazyLock::new(|| serde_json::from_str(include_str!("tools.json")).expect("tool registry"));
pub fn get(name: &str) -> Option<&'static Value> {
    TOOLS.iter().find(|t| t.s("name") == name)
}
pub fn allowed(grant: &Value, tool: &Value) -> bool {
    operation(tool).is_some()
        && !tool.at("stub").as_bool().unwrap_or(false)
        && agents::scopes(grant).is_ok_and(|scopes| {
            let has = |kind: &str, mode: &str| scopes.iter().any(|s| s.data_type == kind && s.mode == mode);
            // `also`: more data types the grant must read too (safe to spend needs balances besides bills).
            has(tool.s("data_type"), tool.s("mode"))
                && tool.at("also").as_array().into_iter().flatten().all(|k| has(k.as_str().unwrap_or(""), "read"))
        })
}
pub fn listed(grant: &Value) -> Vec<Value> {
    TOOLS
        .iter()
        .filter(|t| allowed(grant, t))
        .map(|t| {
            let mut t = t.as_object().unwrap().clone();
            t.remove("stub");
            t.remove("also");
            Value::Object(t)
        })
        .collect()
}
pub fn validate(tool: &Value, args: &Value) -> Result<(), Error> {
    let args = args.as_object().ok_or("the body must be a JSON object")?;
    let schema = tool.at("input_schema");
    let props = schema
        .at("properties")
        .as_object()
        .expect("schema properties");
    if let Some(key) = args.keys().filter(|k| !props.contains_key(*k)).min() {
        return Err(format!("unknown field {}", key.chars().take(40).collect::<String>()).into());
    }
    for key in schema
        .at("required")
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
    {
        if args.get(key).is_none_or(Value::is_null) {
            return Err(format!("{key} is required").into());
        }
    }
    for (key, value) in args.iter().filter(|(_, v)| !v.is_null()) {
        let prop = &props[key];
        let error = if let Some(options) = prop.at("enum").as_array() {
            if options.contains(value) {
                None
            } else {
                Some(format!(
                    "must be one of {}",
                    options
                        .iter()
                        .filter_map(Value::as_str)
                        .collect::<Vec<_>>()
                        .join(", ")
                ))
            }
        } else {
            match prop.s("type") {
                "string" => {
                    if let Some(s) = value.as_str() {
                        if s.chars().count() < prop.at("minLength").as_u64().unwrap_or(0) as usize {
                            Some("is too short".into())
                        } else if s.chars().count()
                            > prop.at("maxLength").as_u64().unwrap_or(u64::MAX) as usize
                        {
                            Some("is too long".into())
                        } else if prop.at("pattern").as_str().is_some_and(|p| {
                            !regex::Regex::new(&format!("\\A(?:{p})\\z"))
                                .expect("schema regex")
                                .is_match(s)
                        }) {
                            Some("has the wrong shape".into())
                        } else {
                            None
                        }
                    } else {
                        Some("must be a string".into())
                    }
                }
                "integer" => {
                    if let Some(n) = value.as_i64() {
                        if prop.at("minimum").as_i64().is_some_and(|v| n < v) {
                            Some("is too small".into())
                        } else if prop.at("maximum").as_i64().is_some_and(|v| n > v) {
                            Some("is too large".into())
                        } else {
                            None
                        }
                    } else {
                        Some("must be a whole number".into())
                    }
                }
                "boolean" if !value.is_boolean() => Some("must be true or false".into()),
                _ => None,
            }
        };
        if let Some(error) = error {
            return Err(format!("{key} {error}").into());
        }
    }
    Ok(())
}
pub fn read(query: &Query<'_>, name: &str, args: &Value) -> Result<Value, Error> {
    match name {
        "list_accounts" => query.accounts("accounts", None),
        "get_balances" => query.accounts("balances", args.at("account").as_str()),
        "search_transactions" => query.transactions(args),
        "list_bills" => query.bills(),
        "list_subscriptions" => query.subscriptions(),
        "spending_summary" => query.spending(args.at("period").as_str()),
        _ => Err(Error {
            status: 500,
            message: "the tool failed".into(),
        }),
    }
}
pub fn rows(result: &Value) -> i64 {
    if let Some(n) = result.at("applied").at("transactions").as_i64() {
        return n.max(0);
    }
    for key in ["count", "total", "transaction_count"] {
        if let Some(n) = result.at(key).as_i64() {
            return n.max(0);
        }
    }
    0
}
pub fn unknown(name: &str) -> String {
    format!("(unknown) {}", &crate::hash(name)[..12])
}
pub fn openapi() -> Value {
    serde_json::from_str(include_str!("openapi.json")).expect("OpenAPI registry")
}
pub fn mcp_list(grant: &Value) -> Value {
    json!(listed(grant).iter().map(|t| json!({"name":t.at("name"),"description":t.at("output"),"inputSchema":t.at("input_schema")})).collect::<Vec<_>>())
}
