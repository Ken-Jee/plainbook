use std::collections::HashMap;

use money_core::Cents;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

use crate::parse::upc_ok;
use crate::pyv::{Fail, Obj, R, cents, head, i, rows, s};
use crate::solve::{Solved, learn_flags};

pub type Lines = HashMap<(Option<Cents>, Option<Cents>), usize>;

pub fn identity_key(
    store: Option<&str>,
    store_number: Option<&str>,
    txn: Option<&str>,
    purchased_at: Option<&str>,
    total: Option<Cents>,
    item_count: Option<i64>,
) -> (Option<String>, Option<&'static str>) {
    let (Some(store), Some(pa), Some(total)) = (
        store.filter(|x| !x.is_empty()),
        purchased_at.filter(|x| !x.is_empty()),
        total,
    ) else {
        return (None, None);
    };
    let minute = head(pa, 16);
    let total = total.0;
    let number = store_number.unwrap_or("");
    if let Some(txn) = txn.filter(|x| !x.is_empty()) {
        return (
            Some(format!("{store}|{number}|txn:{txn}|{minute}|{total}")),
            Some("txn"),
        );
    }
    match item_count.filter(|n| *n != 0) {
        Some(n) => (
            Some(format!("{store}|{number}|{minute}|{total}|n{n}")),
            Some("fallback"),
        ),
        None => (None, None),
    }
}

pub fn txn_alias(store: &str, store_number: Option<&str>, txn: &str) -> String {
    format!("txn:{store}:{}:{txn}", store_number.unwrap_or(""))
}

pub fn lines_of(conn: &Connection, rid: i64) -> R<Lines> {
    let mut out = Lines::new();
    for r in rows(
        conn,
        "SELECT line_cents, discount_cents FROM receipt_items WHERE receipt_id=?",
        [rid],
    )? {
        *out.entry((cents(&r, "line_cents"), cents(&r, "discount_cents")))
            .or_insert(0) += 1;
    }
    Ok(out)
}

fn root(conn: &Connection, n: i64) -> R<i64> {
    let row = rows(
        conn,
        "SELECT status, duplicate_of FROM receipts WHERE id=?",
        [n],
    )?
    .pop();
    Ok(match row {
        Some(r)
            if s(&r, "status") == Some("duplicate")
                && i(&r, "duplicate_of").is_some_and(|d| d != 0) =>
        {
            i(&r, "duplicate_of").unwrap_or(n)
        }
        _ => n,
    })
}

#[allow(clippy::too_many_arguments)]
pub fn find_duplicate(
    conn: &Connection,
    rid: i64,
    key: &str,
    kind: &str,
    alias: Option<&str>,
    store: &str,
    txn: Option<&str>,
    purchased_at: &str,
    total: Cents,
    lines: &Lines,
) -> R<(Option<&'static str>, Option<i64>)> {
    let ids = |rs: Vec<Obj>, k: &str| rs.iter().filter_map(|r| i(r, k)).collect::<Vec<i64>>();
    let mut hits = ids(
        rows(
            conn,
            "SELECT id FROM receipts WHERE identity_key=? AND id != ? AND status NOT IN (?,?) ORDER BY id",
            params![key, rid, "deleted", "duplicate"],
        )?,
        "id",
    );
    if let Some(alias) = alias.filter(|a| !a.is_empty()) {
        hits.extend(ids(
            rows(
                conn,
                "SELECT a.receipt_id FROM receipt_aliases a JOIN receipts r ON r.id=a.receipt_id \
                 WHERE a.alias=? AND a.receipt_id != ? AND r.status NOT IN (?,?)",
                params![alias, rid, "deleted", "duplicate"],
            )?,
            "receipt_id",
        ));
    }
    hits.sort();
    hits.dedup();
    if let Some(&first) = hits.first() {
        if kind == "txn" {
            return Ok((Some("duplicate"), Some(root(conn, first)?)));
        }
        let mut same = vec![];
        for h in &hits {
            if &lines_of(conn, *h)? == lines {
                same.push(*h);
            }
        }
        return Ok(if !same.is_empty() && same.len() == hits.len() {
            (Some("duplicate"), Some(root(conn, same[0])?))
        } else {
            (Some("asked"), Some(root(conn, first)?))
        });
    }
    let near = rows(
        conn,
        "SELECT id FROM receipts WHERE id != ? AND store=? AND identity_key IS NOT NULL \
         AND ((substr(purchased_at,1,10)=? AND total_cents=?) OR (? IS NOT NULL AND txn_number=?)) \
         AND status NOT IN (?,?) ORDER BY id LIMIT 1",
        params![
            rid,
            store,
            head(purchased_at, 10),
            total.0,
            txn,
            txn,
            "deleted",
            "duplicate"
        ],
    )?
    .pop();
    match near.and_then(|n| i(&n, "id")) {
        Some(n) => Ok((Some("asked"), Some(root(conn, n)?))),
        None => Ok((None, None)),
    }
}

pub fn checks(res: &Solved) -> R<Value> {
    let walmart = res.template == "walmart";
    if res.proven() {
        return Ok(
            json!({"items_subtotal": true, "subtotal_tax_total": true, "tax_rates": true,
            "items_sold": res.sold.map(|_| true), "tenders": true, "upc": walmart.then_some(res.upc_unread == 0)}),
        );
    }
    let items: Vec<_> = res
        .items
        .iter()
        .filter(|it| it.price.is_some())
        .cloned()
        .collect();
    let net: Cents = items
        .iter()
        .map(|it| it.price.unwrap_or(Cents::ZERO) - it.disc)
        .sum();
    let items_subtotal = match res.subtotal {
        Some(sub) if !items.is_empty() => net == sub,
        _ => false,
    };
    let subtotal_tax_total = match (res.subtotal, res.total) {
        (Some(sub), Some(total)) if !res.taxes.is_empty() => {
            let mut t = sub;
            for (_, amount, _) in &res.taxes {
                t += amount.ok_or(Fail::Py("TypeError"))?;
            }
            t == total
        }
        _ => false,
    };
    let tax_rates = !items.is_empty()
        && !res.taxes.is_empty()
        && learn_flags(&items, &res.taxes)
            .iter()
            .all(|f| !f.is_empty());
    let tenders = !res.tenders.is_empty()
        && res.total.is_some_and(|total| {
            res.tenders.iter().map(|(_, v)| *v).sum::<Cents>()
                == total + res.cash_back.unwrap_or(Cents::ZERO) + res.change.unwrap_or(Cents::ZERO)
        });
    let upc = if walmart {
        let mut all = true;
        for it in &res.items {
            if !upc_ok(it.upc.as_deref())? {
                all = false;
                break;
            }
        }
        Some(all)
    } else {
        None
    };
    Ok(
        json!({"items_subtotal": items_subtotal, "subtotal_tax_total": subtotal_tax_total, "tax_rates": tax_rates,
        "items_sold": res.sold.map(|n| n == res.items.len() as i64), "tenders": tenders, "upc": upc}),
    )
}

pub fn remember(
    memory: &Obj,
    store_key: &str,
    taxes: &[crate::parse::Tax],
    rate_source: Option<&str>,
) -> R<Obj> {
    if rate_source.is_some_and(|r| !r.is_empty()) {
        return Ok(memory.clone());
    }
    let mut mine = match memory.get(store_key) {
        Some(Value::Object(m)) => m.clone(),
        _ => Obj::new(),
    };
    for (rate, _, _) in taxes {
        if let Some(rate) = rate {
            let n = match mine.get(rate) {
                None | Some(Value::Null) => 0,
                Some(Value::Number(n)) => n
                    .as_i64()
                    .or_else(|| n.as_f64().map(|f| f.trunc() as i64))
                    .unwrap_or(0),
                Some(Value::Bool(b)) => *b as i64,
                Some(Value::String(x)) => {
                    crate::pyv::int_str(x).ok_or(Fail::Py("ValueError"))? as i64
                }
                Some(_) => return Err(Fail::Py("TypeError")),
            };
            mine.insert(rate.clone(), json!(n + 1));
        }
    }
    let mut memory = memory.clone();
    if !mine.is_empty() {
        memory.insert(store_key.into(), Value::Object(mine));
    }
    Ok(memory)
}
