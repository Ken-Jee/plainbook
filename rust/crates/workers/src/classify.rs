use crate::PyErr;
use rebuild::taxonomy::Taxonomy;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::HashMap;
use views::py::Get;
const CONFIDENCE_BAR: f64 = 0.8;
type R<T> = Result<T, PyErr>;

pub struct Cluster {
    pub key: String,
    pub merchant_key: String,
    pub inflow: bool,
    pub total_cents: i64,

}

fn head(s: &str, n: usize) -> String {
    rebuild::py::head(s, n).to_string()
}

pub fn profile(txns: &[Value]) -> Vec<Cluster> {
    let mut groups: indexmap::IndexMap<(String, bool), Vec<&Value>> = indexmap::IndexMap::new();
    for t in txns {
        groups
            .entry((t.s("merchant_key").to_string(), t.i("amount_cents") > 0))
            .or_default()
            .push(t);
    }
    let mut out: Vec<Cluster> = groups
        .iter()
        .map(|((key, inflow), items)| {
            let amts: Vec<i64> = items.iter().map(|t| t.i("amount_cents").abs()).collect();
            let both = groups.contains_key(&(key.clone(), !inflow));
            Cluster {
                key: if both && *inflow {
                    format!("{key}|in")
                } else {
                    key.clone()
                },
                merchant_key: key.clone(),
                inflow: *inflow,
                total_cents: amts.iter().sum(),

            }
        })
        .collect();
    out.sort_by_key(|r| -r.total_cents);
    out
}

fn pyfloat(v: &Value) -> Result<f64, PyErr> {
    match v {
        Value::Null => Ok(0.0),
        Value::Bool(b) => Ok(*b as i64 as f64),
        Value::Number(n) => Ok(n.as_f64().unwrap_or(0.0)),
        Value::String(s) if s.is_empty() => Ok(0.0),
        Value::String(s) => s.trim().parse::<f64>().map_err(|_| {
            PyErr(
                "ValueError",
                format!("could not convert string to float: '{s}'"),
            )
        }),
        _ => Err(PyErr(
            "TypeError",
            "float() argument must be a string or a real number".into(),
        )),
    }
}

pub fn load_taxonomy(conn: &Connection) -> R<Taxonomy> {
    Ok(Taxonomy::new(taxonomy_rows(conn)?))
}

pub fn taxonomy_rows(conn: &Connection) -> R<Vec<Value>> {
    if conn
        .query_row("SELECT 1 FROM taxonomy LIMIT 1", [], |_| Ok(()))
        .optional()?
        .is_none()
    {
        hub_store::hubdb::seed_taxonomy(conn)?;
    }
    rebuild::store::rows(conn, "SELECT * FROM taxonomy ORDER BY sort, label", [])
        .map_err(|e| PyErr("OperationalError", e.to_string()))
}

fn apply_classification(
    conn: &Connection,
    items: &[Value],
    tax: &Taxonomy,
    keys: &HashMap<&str, &Cluster>,
) -> R<[i64; 3]> {
    let stamp = crate::app::now();
    let (mut applied, mut unconfirmed, mut skipped) = (0, 0, 0);
    for it in items {
        let key = it.at("key").as_str().filter(|k| keys.contains_key(k));
        let cat = it.at("category").as_str().filter(|c| tax.contains(c));
        let (Some(key), Some(cat)) = (key, cat) else {
            skipped += 1;
            continue;
        };
        if tax.nodes[cat]
            .get("archived")
            .is_some_and(views::py::truthy)
        {
            skipped += 1;
            continue;
        }
        let conf = pyfloat(it.at("confidence")).unwrap_or(0.0);
        let conf = if conf.is_nan() {
            0.0
        } else {
            conf.clamp(0.0, 1.0)
        };
        let existing: Option<(Option<String>, Option<String>, Option<String>)> = conn
            .query_row(
                "SELECT label, source, category FROM merchants WHERE merchant_key=?",
                [key],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((_, source, category)) = &existing
            && source.as_deref() != Some("model")
            && category.as_deref().is_some_and(|c| !c.is_empty())
        {
            skipped += 1;
            continue;
        }
        let kind = it.at("kind").as_str().filter(|k| !k.is_empty());
        conn.execute(
            "INSERT INTO merchants(merchant_key, label, category, updated_at, confidence, source, what, reason, confirmed, kind) \
             VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(merchant_key) DO UPDATE SET category=excluded.category, confidence=excluded.confidence, \
             source=excluded.source, what=excluded.what, reason=excluded.reason, kind=excluded.kind, updated_at=excluded.updated_at",
            params![key, existing.and_then(|e| e.0), cat, stamp, conf, "model", head(it.s("what"), 80), head(it.s("reason"), 160), 0, kind],
        )?;
        applied += 1;
        if conf < CONFIDENCE_BAR {
            unconfirmed += 1;
        }
    }
    Ok([applied, unconfirmed, skipped])
}

pub fn seed_fixture(conn: &Connection, txns: &[Value], calls: &Value) -> R<()> {
    let tax = load_taxonomy(conn)?;
    let clusters = profile(txns);
    let by_key = clusters.iter().map(|c| (c.key.as_str(), c)).collect();
    let items=clusters.iter().map(|c|{
        let key=c.key.strip_suffix("|in").unwrap_or(&c.key);
        let fallback=json!(["other",0.3,"unknown merchant","spend"]);
        let row=calls.get(key).unwrap_or(&fallback);
        json!({"key":c.key,"category":row[0],"confidence":row[1],"what":row[2],"reason":"fixture","kind":row[3]})
    }).collect::<Vec<_>>();
    apply_classification(conn, &items, &tax, &by_key)?;
    Ok(())
}
