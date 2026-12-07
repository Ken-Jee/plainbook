use super::{Error, Result};
use money_core::Day;
use regex::Regex;
use serde_json::{Map, Value, json};
use std::{collections::BTreeSet, sync::LazyLock};
use views::py::Get;
static ID: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A[a-z0-9-]{1,40}\z").unwrap());
static CONTROL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{Cc}\p{Cf}]").unwrap());
static OTHER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\p{C}").unwrap());
const SOURCES: &[&str] = &[
    "transactions",
    "balances",
    "bills",
    "subscriptions",
    "spending",
];
const GROUPS: &[&str] = &["day", "week", "month", "category"];
pub fn object<'a>(value: &'a Value, keys: &[&str], where_: &str) -> Result<&'a Map<String, Value>> {
    let out = value
        .as_object()
        .ok_or_else(|| Error::from(format!("{where_} must be a JSON object")))?;
    if let Some(k) = out.keys().filter(|k| !keys.contains(&k.as_str())).min() {
        return Err(format!(
            "{where_} has unknown key {}",
            k.chars().take(40).collect::<String>()
        )
        .into());
    }
    Ok(out)
}
pub fn id(value: &Value) -> Result<String> {
    value
        .as_str()
        .filter(|s| ID.is_match(s))
        .map(str::to_string)
        .ok_or_else(|| "a view id must match ^[a-z0-9-]{1,40}$".into())
}
fn plain(value: &str, where_: &str, multiline: bool) -> Result<()> {
    if value
        .chars()
        .any(|c| !(multiline && c == '\n') && CONTROL.is_match(&c.to_string()))
    {
        return Err(format!("{where_} must be plain text").into());
    }
    if !value
        .chars()
        .any(|c| !c.is_whitespace() && !OTHER.is_match(&c.to_string()))
    {
        return Err(format!("{where_} must not be empty").into());
    }
    Ok(())
}
pub fn title(value: &Value, where_: &str, max: usize) -> Result<String> {
    let s = value
        .as_str()
        .ok_or_else(|| Error::from(format!("{where_} must be text")))?;
    if s.chars().count() > max {
        return Err(format!("{where_} is longer than {max} characters").into());
    }
    plain(s, where_, false)?;
    let lower = s.to_lowercase();
    if ["<", "javascript:", "http"]
        .iter()
        .any(|x| lower.contains(x))
    {
        return Err(format!("{where_} must be plain text, not markup or a link").into());
    }
    Ok(s.into())
}
fn text(value: &Value, where_: &str, max: usize) -> Result<String> {
    let s = value
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| Error::from(format!("{where_} must be text")))?;
    if s.chars().count() > max {
        return Err(format!("{where_} is longer than {max} characters").into());
    }
    Ok(s.into())
}
fn day(value: &Value, where_: &str) -> Result<String> {
    let s = value
        .as_str()
        .filter(|s| {
            s.len() == 10
                && s.as_bytes()[4] == b'-'
                && s.as_bytes()[7] == b'-'
                && s.bytes()
                    .enumerate()
                    .all(|(i, b)| i == 4 || i == 7 || b.is_ascii_digit())
                && Day::parse_iso(s).is_ok()
        })
        .ok_or_else(|| Error::from(format!("{where_} must be YYYY-MM-DD")))?;
    Ok(s.into())
}
pub fn period(filter: &Value) -> Result<Option<String>> {
    let (start, end) = (filter.at("from").as_str(), filter.at("to").as_str());
    let (Some(start), Some(end)) = (start, end) else {
        if start.is_some() || end.is_some() {
            return Err("spending cards take both from and to, or neither".into());
        }
        return Ok(None);
    };
    let first = Day::parse_iso(start).map_err(|_| Error::from("filter.from must be YYYY-MM-DD"))?;
    let last = Day::parse_iso(end).map_err(|_| Error::from("filter.to must be YYYY-MM-DD"))?;
    let end_month = (28..=31)
        .rev()
        .find_map(|day| first.with_day(day).ok())
        .expect("calendar month");
    if first.ymd().2 != 1 || last != end_month {
        return Err("spending cards cover one whole calendar month".into());
    }
    Ok(Some(first.month()))
}
pub fn query(value: &Value) -> Result<Value> {
    object(
        value,
        &["source", "filter", "group", "metric", "limit"],
        "query",
    )?;
    let source = value.s("source");
    if !SOURCES.contains(&source) {
        return Err(format!("source must be one of {}", SOURCES.join(", ")).into());
    }
    let empty = json!({});
    let filter = value
        .get("filter")
        .filter(|v| !v.is_null())
        .unwrap_or(&empty);
    object(filter, &["account", "category", "from", "to"], "filter")?;
    let mut filt = Map::new();
    for (key, limit) in [("account", 120), ("category", 80)] {
        if let Some(v) = filter.get(key) {
            filt.insert(key.into(), json!(text(v, &format!("filter.{key}"), limit)?));
        }
    }
    for key in ["from", "to"] {
        if let Some(v) = filter.get(key) {
            filt.insert(key.into(), json!(day(v, &format!("filter.{key}"))?));
        }
    }
    if filt
        .get("from")
        .zip(filt.get("to"))
        .is_some_and(|(a, b)| a.as_str() > b.as_str())
    {
        return Err("filter.from is after filter.to".into());
    }
    let mut out = json!({"source":source});
    if !filt.is_empty() {
        out["filter"] = Value::Object(filt);
    }
    if let Some(group) = value.get("group").filter(|v| !v.is_null()) {
        if !group.as_str().is_some_and(|s| GROUPS.contains(&s)) {
            return Err(format!("group must be one of {}", GROUPS.join(", ")).into());
        }
        out["group"] = group.clone();
    }
    let metric = value
        .get("metric")
        .filter(|v| !v.is_null())
        .unwrap_or(&Value::Null);
    let metric = if metric.is_null() {
        "sum"
    } else {
        metric.as_str().unwrap_or("")
    };
    if !["sum", "count"].contains(&metric) {
        return Err("metric must be one of sum, count".into());
    }
    out["metric"] = json!(metric);
    if let Some(limit) = value.get("limit").filter(|v| !v.is_null()) {
        if !limit.as_i64().is_some_and(|v| (1..=500).contains(&v)) {
            return Err("limit must be a whole number from 1 to 500".into());
        }
        out["limit"] = limit.clone();
    }
    if ["bills", "subscriptions", "spending"].contains(&source)
        && out.at("filter").get("account").is_some()
    {
        return Err(format!("{source} cards are not tied to an account").into());
    }
    if source == "balances" {
        if out
            .at("filter")
            .as_object()
            .is_some_and(|o| o.keys().any(|k| k != "account"))
        {
            return Err("balances cards take an account filter only".into());
        }
        if out.get("group").is_some() {
            return Err("balances cards do not group".into());
        }
    }
    if source == "spending" {
        if out.get("group").is_some() && out.s("group") != "category" {
            return Err("spending cards group by category".into());
        }
        if out.s("group") == "category" && metric == "count" {
            return Err("spending cards group by amount, not by count".into());
        }
        period(out.at("filter"))?;
    }
    Ok(out)
}
pub fn layout(value: &Value) -> Result<Value> {
    object(value, &["version", "pages"], "layout")?;
    if value.get("version").is_none() || value.get("pages").is_none() {
        return Err("a layout needs version and pages".into());
    }
    if value.at("version").as_i64() != Some(1) {
        return Err("version must be 1".into());
    }
    let pages = value.at("pages").as_array().ok_or("pages must be a list")?;
    if pages.is_empty() {
        return Err("a layout needs at least one page".into());
    }
    if pages.len() > 10 {
        return Err("a layout holds at most 10 pages".into());
    }
    let mut out = vec![];
    let mut seen = BTreeSet::new();
    for page in pages {
        object(page, &["id", "title", "cards"], "page")?;
        for key in ["id", "title", "cards"] {
            if page.get(key).is_none() {
                return Err(format!("page is missing {key}").into());
            }
        }
        let ident = id(page.at("id"))?;
        if !seen.insert(ident.clone()) {
            return Err(format!("duplicate page id {ident}").into());
        }
        let name = title(page.at("title"), "page title", 80)?;
        let cards = page.at("cards").as_array().ok_or("cards must be a list")?;
        if cards.len() > 30 {
            return Err("a page holds at most 30 cards".into());
        }
        let mut clean = vec![];
        let mut card_ids = BTreeSet::new();
        for card in cards {
            object(card, &["id", "title", "widget", "query", "options"], "card")?;
            for key in ["id", "title", "widget"] {
                if card.get(key).is_none() {
                    return Err(format!("card is missing {key}").into());
                }
            }
            let cid = id(card.at("id"))?;
            if !card_ids.insert(cid.clone()) {
                return Err(format!("duplicate card id {cid}").into());
            }
            let ctitle = title(card.at("title"), "card title", 80)?;
            let widget = card.s("widget");
            if !["stat", "list", "bar", "line", "calendar", "table", "note"].contains(&widget) {
                return Err(
                    "widget must be one of stat, list, bar, line, calendar, table, note".into(),
                );
            }
            let empty = json!({});
            let options = card
                .get("options")
                .filter(|v| !v.is_null())
                .unwrap_or(&empty);
            let options = options
                .as_object()
                .ok_or("card options must be a JSON object")?;
            if widget == "note" {
                if card.get("query").is_some() {
                    return Err("note cards take options.text, not a query".into());
                }
                object(&Value::Object(options.clone()), &["text"], "note options")?;
                let text = options
                    .get("text")
                    .ok_or("note cards need options.text")?
                    .as_str()
                    .ok_or("note text must be text")?;
                if text.chars().count() > 2000 {
                    return Err("note text is longer than 2000 characters".into());
                }
                plain(text, "note text", true)?;
                let lower = text.to_lowercase();
                if ["<", "javascript:", "http"]
                    .iter()
                    .any(|x| lower.contains(x))
                {
                    return Err("note text must be plain text, not markup or a link".into());
                }
                clean
                    .push(json!({"id":cid,"title":ctitle,"widget":widget,"options":{"text":text}}));
            } else {
                if !options.is_empty() {
                    return Err("only note cards take options".into());
                }
                let q = query(card.get("query").ok_or("a data card needs a query")?)?;
                clean.push(json!({"id":cid,"title":ctitle,"widget":widget,"query":q}));
            }
        }
        out.push(json!({"id":ident,"title":name,"cards":clean}));
    }
    Ok(json!({"version":1,"pages":out}))
}
