use serde_json::Value;

use crate::grammar::{load_pack, load_table, pack_flags};
use crate::parse::Ordered;

fn by_value(mut v: Vec<String>) -> Vec<String> {
    v.sort_by(|a, b| {
        a.parse::<f64>()
            .unwrap()
            .total_cmp(&b.parse::<f64>().unwrap())
    });
    v
}

fn push_new(v: &mut Vec<String>, x: &str) {
    if !v.iter().any(|y| y == x) {
        v.push(x.to_string());
    }
}

pub fn table_rates(pack_name: &str, ident: &Ordered<String>) -> Option<(Vec<String>, String)> {
    let pack = load_pack(pack_name);
    let spec = pack.get("tax_rate");
    let tables = spec.and_then(|s| s.get("tables"));
    let state = ident
        .get("state")
        .filter(|s| !s.is_empty())
        .cloned()
        .or_else(|| {
            spec.and_then(|s| s.get("home_state"))
                .and_then(Value::as_str)
                .map(String::from)
        })?;
    let table = tables.and_then(|t| t.get(&state)).and_then(Value::as_str)?;
    let t = load_table(table);
    let zip = ident.get("zip").cloned().unwrap_or_default();
    let counties: Vec<String> = t["zip_counties"]
        .get(&zip)
        .and_then(Value::as_array)
        .map(|a| a.iter().map(|c| c.as_str().unwrap().to_string()).collect())
        .unwrap_or_default();
    let rates_of = |c: &str| {
        t["county_rates"][c]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r.as_str().unwrap().to_string())
            .collect::<Vec<_>>()
    };
    let mut rates = vec![];
    if !counties.is_empty() {
        for c in &counties {
            for r in rates_of(c) {
                push_new(&mut rates, &r);
            }
        }
        return Some((
            by_value(rates),
            format!("table:{state}:{}", counties.join("+")),
        ));
    }
    for (c, _) in t["county_rates"].as_object().unwrap() {
        for r in rates_of(c) {
            push_new(&mut rates, &r);
        }
    }
    Some((by_value(rates), format!("table:{state}:any county")))
}

pub fn memory_rates(memory: Option<&Value>, store_key: &str) -> Vec<String> {
    match memory.and_then(|m| m.get(store_key)) {
        Some(Value::Object(o)) => by_value(o.keys().cloned().collect()),
        _ => vec![],
    }
}

pub fn taxable_letters(pack_name: &str) -> Vec<String> {
    pack_flags(load_pack(pack_name), "taxable")
}
