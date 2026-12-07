use serde_json::{Map, Value, json};

use crate::parse::{Item, Ordered, Reading, Tax};

pub fn item(it: &Item) -> Value {
    json!({
        "desc": it.desc, "raw": it.raw, "upc": it.upc, "upc_alt": it.upc_alt, "code": it.code, "price": it.price,
        "flag": it.flag, "fs": it.fs, "disc": it.disc,
        "weight": it.weight.as_ref().map(|(w, u)| json!([w.to_str(), u])),
        "qty": it.qty.as_ref().map(|(q, u)| json!([q, u])),
        "upc_votes": it.upc_votes, "flag_votes": it.flag_votes, "flag_seen": it.flag_seen,
    })
}

pub fn tax(t: &Tax) -> Value {
    json!([t.0, t.1, t.2])
}

pub fn ordered<V: serde::Serialize>(o: &Ordered<V>) -> Value {
    Value::Object(
        o.0.iter()
            .map(|(k, v)| (k.clone(), json!(v)))
            .collect::<Map<_, _>>(),
    )
}

pub fn reading(r: &Reading) -> Value {
    json!({
        "engine": r.engine, "template": r.template,
        "items": r.items.iter().map(item).collect::<Vec<_>>(),
        "subtotal": r.subtotal,
        "taxes": Value::Object(r.taxes.iter().map(|(n, t)| (n.to_string(), tax(t))).collect()),
        "total": r.total,
        "tenders": r.tenders.iter().map(|(k, v)| json!([k, v])).collect::<Vec<_>>(),
        "change": r.change, "cash_back": r.cash_back, "sold": r.sold,
        "ident": ordered(&r.ident), "lines": r.lines, "grammar": r.grammar, "rdisc": r.rdisc,
        "notes_cents": r.notes_cents, "summary": ordered(&r.summary), "types": r.types, "pack_version": r.pack_version,
    })
}

pub fn solved(r: &crate::solve::Solved) -> Value {
    json!({
        "status": r.status, "template": r.template, "reason": r.reason,
        "items": r.items.iter().map(item).collect::<Vec<_>>(),
        "subtotal": r.subtotal, "taxes": r.taxes.iter().map(tax).collect::<Vec<_>>(), "total": r.total,
        "tenders": r.tenders.iter().map(|(k, v)| json!([k, v])).collect::<Vec<_>>(),
        "cash_back": r.cash_back, "change": r.change, "sold": r.sold, "learned": r.learned,
        "taxed_flags": Value::Object(r.taxed_flags.iter().map(|(k, v)| (k.clone(), json!(v))).collect()),
        "tax_exact": r.tax_exact, "solutions": r.solutions, "ident": ordered(&r.ident), "upc_unread": r.upc_unread,
        "rdisc": r.rdisc, "grammar": r.grammar, "rate_source": r.rate_source, "line_types": r.line_types,
        "pack_version": r.pack_version, "engines": r.engines, "readings": r.readings,
    })
}

pub fn shots(v: &Value) -> Vec<crate::decode::Shot> {
    v.as_array()
        .unwrap()
        .iter()
        .map(|s| {
            s.as_object()
                .unwrap()
                .iter()
                .map(|(e, l)| {
                    (
                        e.clone(),
                        l.as_array()
                            .unwrap()
                            .iter()
                            .map(|x| x.as_str().unwrap().to_string())
                            .collect(),
                    )
                })
                .collect()
        })
        .collect()
}
