use crate::db::{self, loads, Row};
use crate::engine::{account_names, fmt, is_spend};
use crate::py::{truthy, Get};
use crate::py::fstr;
use crate::tax::Taxonomy;
use crate::{Ctx, Fail, Res, View};
use serde_json::{json, Map, Value};
use std::collections::HashMap;

const STATUSES: &[&str] = &["decoded", "linked", "pending_hint", "asked", "unmatched"];
const ITEM_SCOPES: &[&str] = &["this", "store", "everywhere"];

fn arr<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.at(k).as_array().map(Vec::as_slice).unwrap_or(&[])
}

fn plural(n: i64) -> &'static str {
    if n != 1 { "s" } else { "" }
}

fn loaded_get(raw: &Value, key: &str) -> Result<Value, Fail> {
    match loads(raw.as_str()) {
        Some(Value::Object(o)) => Ok(o.get(key).cloned().unwrap_or(Value::Null)),
        Some(v) if truthy(&v) => Err(Fail::Crash("AttributeError")),
        _ => Ok(Value::Null),
    }
}

fn resolve(tax: &Taxonomy, node: &str, role: &str) -> Option<String> {
    if tax.has(node) {
        return Some(tax.normalise(Some(node)));
    }
    tax.buckets().into_iter().find(|b| tax.role(b) == role)
}

fn store_label(store: &Value) -> String {
    let s = store.as_str().unwrap_or("");
    if s.is_empty() || s == "generic" {
        return "the store".into();
    }
    s.split(crate::unicode::is_space)
        .filter(|w| !w.is_empty())
        .map(|w| {
            let mut c = w.chars();
            let first = c.next().map(|f| f.to_uppercase().collect::<String>()).unwrap_or_default();
            first + &c.as_str().to_lowercase()
        })
        .collect::<Vec<_>>()
        .join(" ")
}

fn int0(v: &Value) -> i64 {
    match v {
        Value::String(s) if !s.is_empty() => crate::unicode::int(s).unwrap_or(0),
        other => crate::py::int(other),
    }
}

fn line_total(it: &Row) -> i64 {
    int0(it.at("line_cents")) - int0(it.at("discount_cents")) + int0(it.at("tax_cents"))
}

fn date10(v: &Value) -> Value {
    let s: String = v.as_str().unwrap_or("").chars().take(10).collect();
    if s.is_empty() { Value::Null } else { Value::from(s) }
}

type Similar<'a> = HashMap<&'a str, Vec<(&'a str, &'a Value, &'a Value)>>;

fn similar_names(txns: &[Value]) -> Similar<'_> {
    let mut out: Similar = HashMap::new();
    for t in txns {
        if !t.is("confirmed") || !is_spend(t) || t.is("split_of") {
            continue;
        }
        let key = t.s("merchant_key");
        let first = key.split(' ').next().unwrap_or("");
        if crate::py::len(first) >= 4 {
            let e = out.entry(first).or_default();
            match e.iter_mut().find(|(k, _, _)| *k == key) {
                Some(x) => *x = (key, t.at("category"), t.at("merchant")),
                None => e.push((key, t.at("category"), t.at("merchant"))),
            }
        }
    }
    out
}

fn like<'a>(similar: &Similar<'a>, key: &str) -> Option<(&'a Value, &'a Value)> {
    let first = key.split(' ').next().unwrap_or("");
    let others: Vec<&(&str, &Value, &Value)> = similar.get(first)?.iter().filter(|(k, _, _)| *k != key).collect();
    if others.is_empty() {
        return None;
    }
    let mut counts: Vec<(&Value, Vec<&Value>)> = Vec::new();
    for (_, cat, name) in others {
        match counts.iter_mut().find(|(c, _)| *c == *cat) {
            Some((_, l)) => l.push(name),
            None => counts.push((cat, vec![name])),
        }
    }
    let best = counts.iter().fold(&counts[0], |b, c| if c.1.len() > b.1.len() { c } else { b });
    Some((best.0, best.1[0]))
}

fn receipt_checks(ctx: &Ctx, tax: &Taxonomy) -> Result<Vec<Value>, Fail> {
    let q = vec!["?"; STATUSES.len()].join(",");
    let its = db::rows(
        ctx.hub,
        &format!("SELECT i.* FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id WHERE r.status IN ({q}) \
                  AND i.confidence='unconfirmed' ORDER BY i.receipt_id, i.line"),
        rusqlite::params_from_iter(STATUSES.iter()),
    )?;
    let mut by_rid: Vec<(Value, Vec<Row>)> = Vec::new();
    for it in its {
        let rid = it.at("receipt_id").clone();
        match by_rid.iter_mut().find(|(r, _)| *r == rid) {
            Some((_, l)) => l.push(it),
            None => by_rid.push((rid, vec![it])),
        }
    }
    if by_rid.is_empty() {
        return Ok(vec![]);
    }
    let ids: Vec<rusqlite::types::Value> = by_rid.iter().map(|(r, _)| sql_value(r)).collect();
    let heads_rows = db::rows(
        ctx.hub,
        &format!("SELECT id, store, purchased_at, total_cents FROM receipts WHERE id IN ({})", vec!["?"; ids.len()].join(",")),
        rusqlite::params_from_iter(ids.iter()),
    )?;
    let heads: Vec<(Value, Row)> = heads_rows.into_iter().map(|r| (r.at("id").clone(), r)).collect();
    let food = resolve(tax, "groceries", "essential");
    let nonfood = resolve(tax, "household", "essential");
    let mut out = Vec::new();
    for (rid, its) in &by_rid {
        let r = &heads.iter().rev().find(|(k, _)| k == rid).ok_or(Fail::Crash("KeyError"))?.1;
        let store = store_label(r.at("store"));
        let rid_s = fstr(rid);
        let mut lines = Vec::new();
        for it in its {
            let cat = it.at("category").as_str().filter(|c| tax.has(c));
            let mut opts: Vec<Value> = Vec::new();
            if let Some(c) = cat {
                opts.push(json!({"action": "category", "category": c, "label": format!("Yes, {}", tax.label(c))}));
            }
            for alt in [&food, &nonfood].into_iter().flatten() {
                if Some(alt.as_str()) != cat && tax.active(alt) {
                    opts.push(json!({"action": "category", "category": alt, "label": tax.label(alt)}));
                }
            }
            let basis = match it.at("cat_source").as_str() {
                Some("flag") => Value::from("how this store's tax letter reads"),
                Some("store_default") => Value::from(format!("what {store} is filed under")),
                _ => Value::Null,
            };
            let desc = if it.is("description") { it.at("description") } else { it.at("raw_text") };
            let guess = match cat {
                Some(c) => json!({"action": "category", "category": c, "label": tax.label(c), "confidence": null,
                                  "source": it.at("cat_source"), "basis": basis}),
                None => Value::Null,
            };
            opts.truncate(3);
            lines.push(json!({"id": format!("{rid_s}:{}", fstr(it.at("line"))), "line": it.at("line"), "description": desc,
                "cents": line_total(it), "category": cat, "path": cat.map(|c| tax.path(c)), "cat_source": it.at("cat_source"),
                "confidence": "unconfirmed", "guess": guess, "options": opts, "scopes": ITEM_SCOPES}));
        }
        let cents: i64 = lines.iter().map(|x| x.i("cents")).sum();
        let top = lines.iter().fold(&lines[0], |b, x| if x.i("cents") > b.i("cents") { x } else { b });
        let n = lines.len() as i64;
        out.push(json!({"kind": "receipt", "key": format!("receipt:{rid_s}"), "receipt_id": rid, "merchant": store,
            "date": date10(r.at("purchased_at")), "cents": cents, "count": n, "total_cents": r.at("total_cents"),
            "category": top.at("category"), "path": top.at("path"),
            "impact_cents": cents, "impact_basis": format!("{n} unconfirmed line{} on this receipt, tax included", plural(n)),
            "guess": top.at("guess"), "options": top.at("options"), "lines": lines,
            "question": format!("{n} line{} on your {store} receipt {} a category", plural(n), if n != 1 { "need" } else { "needs" })}));
    }
    Ok(out)
}

fn sql_value(v: &Value) -> rusqlite::types::Value {
    match v {
        Value::Number(n) => match n.as_i64() {
            Some(i) => rusqlite::types::Value::Integer(i),
            None => rusqlite::types::Value::Real(n.as_f64().unwrap_or(0.0)),
        },
        Value::String(s) => rusqlite::types::Value::Text(s.clone()),
        _ => rusqlite::types::Value::Null,
    }
}

fn match_checks(ctx: &Ctx, v: &View) -> Result<Vec<Value>, Fail> {
    let d = &v.d;
    let names = account_names(arr(d, "accounts"));
    let mut view: HashMap<&str, &Value> = HashMap::new();
    for t in arr(d, "txns") {
        let k = if t.is("split_of") { t.s("split_of") } else { t.s("transaction_id") };
        view.entry(k).or_insert(t);
    }
    let bank = d.at("bank_amounts");
    let mut out = Vec::new();
    for r in db::rows(ctx.hub, "SELECT id, store, purchased_at, total_cents, checks FROM receipts WHERE status='asked' AND duplicate_of IS NULL ORDER BY id", [])? {
        let m = loaded_get(r.at("checks"), "match")?;
        if !m.is_object() {
            continue;
        }
        let rid = r.at("id").clone();
        let rid_s = fstr(&rid);
        let store = store_label(r.at("store"));
        let total = if r.is("total_cents") { r.at("total_cents").clone() } else { Value::from(0) };
        let mut cands: Vec<Value> = Vec::new();
        for ln in db::rows(ctx.hub, "SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='asked' ORDER BY transaction_id", [sql_value(&rid)])? {
            let tid = ln.s("transaction_id");
            if let Some(t) = view.get(tid) {
                let acct = match names.get(t.s("account_id")) {
                    Some(n) if truthy(n) => fstr(n),
                    _ => "account".into(),
                };
                let label = format!("{} · {} · {acct}{}", fstr(t.at("merchant")), fstr(t.at("date")), if t.is("pending") { " · pending" } else { "" });
                cands.push(json!({"action": "link", "id": format!("{rid_s}:{tid}"), "transaction_id": ln.at("transaction_id"),
                    "label": label, "merchant": t.at("merchant"), "date": t.at("date"),
                    "amount_cents": bank.get(tid).unwrap_or(t.at("amount_cents")), "pending": t.is("pending")}));
            }
        }
        let with_label = |c: &Value, l: String| -> Value {
            let mut o: Map<String, Value> = c.as_object().cloned().unwrap_or_default();
            o.insert("label".into(), Value::from(l));
            Value::Object(o)
        };
        let reason = m.at("reason");
        let (question, options) = match reason.as_str() {
            Some(rs @ ("user_split" | "user_category")) if !cands.is_empty() => {
                let c = &cands[0];
                let what = if rs == "user_split" { "split" } else { "category" };
                (format!("You {} this {store} charge yourself. Use the receipt's {what} instead?", if what == "split" { "split" } else { "filed" }),
                 vec![with_label(c, format!("Use the receipt's {what}")), json!({"action": "keep_mine", "id": c.at("id"), "label": format!("Keep my {what}")})])
            }
            Some("amount") if !cands.is_empty() => (
                format!("The {store} charge you picked posted at a different amount than the receipt. Not this charge, or keep waiting for the bank to correct it?"),
                vec![json!({"action": "none", "id": rid_s, "label": "Not this charge"}), json!({"action": "later", "label": "Keep waiting"})],
            ),
            Some("lines") if !cands.is_empty() => (
                format!("Your {store} receipt has a return or coupon that leaves a category below zero. Match it to this charge and net it into the biggest category?"),
                vec![with_label(&cands[0], "Yes, match it".into()), json!({"action": "none", "id": rid_s, "label": "Not this charge"})],
            ),
            _ => {
                let q = if cands.is_empty() {
                    format!("Your {store} charge left the bank's list; no posted charge matches it yet")
                } else {
                    format!("Which charge is your {store} receipt?")
                };
                let mut o = cands.clone();
                o.push(json!({"action": "none", "id": rid_s, "label": if cands.is_empty() { "Stop looking" } else { "None of these" }}));
                (q, o)
            }
        };
        out.push(json!({"kind": "match", "key": format!("match:{rid_s}"), "receipt_id": rid, "merchant": store,
            "date": date10(r.at("purchased_at")), "cents": total, "total_cents": total, "count": cands.len(), "category": null,
            "path": null, "reason": reason, "pending_snapshot": m.is("pending"), "impact_cents": total,
            "impact_basis": "the receipt's total", "guess": null, "options": options, "candidates": cands, "question": question}));
    }
    Ok(out)
}

fn progress(ctx: &Ctx, items: &[Value]) -> Res {
    let (mut done_n, mut done_c) = (0i64, 0i64);
    for r in db::rows(ctx.hub, "SELECT payload FROM feedback WHERE check_key IS NOT NULL AND undone_at IS NULL", [])? {
        done_n += 1;
        done_c += int0(&loaded_get(r.at("payload"), "check_impact_cents")?);
    }
    let total = done_c + items.iter().map(|i| i.i("impact_cents")).sum::<i64>();
    let pct = if total != 0 {
        crate::py::round_half_even((100 * done_c) as f64 / total as f64)
    } else if items.is_empty() {
        100
    } else {
        0
    };
    Ok(json!({"done_count": done_n, "done_cents": done_c, "total_cents": total, "open_count": items.len(), "pct": pct,
              "basis": "money covered by your answers so far, out of that plus what is still open"}))
}

pub fn checks_value(ctx: &Ctx, v: &View) -> Res {
    let (d, tax) = (&v.d, &v.tax);
    let marks: HashMap<String, Value> = db::rows(ctx.hub, "SELECT * FROM check_marks", [])?
        .into_iter()
        .map(|r| (fstr(r.at("key")), r.at("action").clone()))
        .collect();
    let cards = v.memo("checks.merchants", || {
    let txns = arr(d, "txns");
    let mut items: Vec<Value> = Vec::new();
    struct M<'a> {
        t: &'a Value,
        count: i64,
        cents: i64,
        abs: i64,
        plaid: String,
    }
    let mut order: Vec<&str> = Vec::new();
    let mut by_key: HashMap<&str, M> = HashMap::new();
    for t in txns {
        if t.is("confirmed") || !is_spend(t) {
            continue;
        }
        let k = t.s("merchant_key");
        let m = by_key.entry(k).or_insert_with(|| {
            order.push(k);
            M { t, count: 0, cents: 0, abs: 0,
                plaid: tax.normalise(Some(&tax.leaf_for_plaid(t.at("category_primary").as_str(), t.at("category_detailed").as_str()))) }
        });
        let a = t.i("amount_cents");
        m.count += 1;
        m.cents -= a;
        m.abs += a.abs();
    }
    let similar = similar_names(txns);
    let merchants = d.at("merchants");
    for key in order {
        let m = &by_key[key];
        let meta = merchants.get(key).filter(|x| truthy(x));
        let mget = |f: &str| meta.map_or(Value::Null, |x| x.at(f).clone());
        let source = m.t.at("category_source");
        if source.as_str() == Some("plaid") && m.cents < 2000 && m.count < 3 {
            continue;
        }
        let model = source.as_str() == Some("model");
        let cat = m.t.s("category");
        let guess = json!({"action": "confirm", "category": m.t.at("category"), "label": tax.label(cat), "path": tax.path(cat),
            "confidence": if model { mget("confidence") } else { Value::Null }, "source": if model { Value::from("model") } else { source.clone() }});
        let unsorted = cat == "other";
        let mut options = vec![if unsorted {
            json!({"action": "category", "category": null, "label": "Choose a category"})
        } else {
            json!({"action": "confirm", "category": m.t.at("category"), "label": format!("Yes, {}", tax.label(cat))})
        }];
        if m.plaid != cat {
            options.push(json!({"action": "category", "category": m.plaid, "label": tax.label(&m.plaid), "basis": "the bank's category"}));
        }
        if let Some((lc, ln)) = like(&similar, key) {
            let lcs = lc.as_str().unwrap_or("");
            if !options.iter().any(|o| o.at("category") == lc) && tax.active(lcs) {
                options.push(json!({"action": "category", "category": lc, "label": format!("{} (like {})", tax.label(lcs), fstr(ln)),
                    "basis": "what a merchant with a similar name is filed under"}));
            }
        }
        options.truncate(3);
        let merchant = m.t.at("merchant");
        let question = if truthy(&mget("what")) && !unsorted {
            format!("Is {} {}?", fstr(merchant), tax.label(cat))
        } else {
            format!("What is {}?", fstr(merchant))
        };
        items.push(json!({"kind": "merchant", "key": format!("merchant:{key}"), "merchant_key": key, "merchant": merchant,
            "count": m.count, "cents": m.cents, "category": m.t.at("category"), "path": tax.path(cat), "confidence": mget("confidence"),
            "what": mget("what"), "reason": mget("reason"), "source": source,
            "impact_cents": m.abs, "impact_basis": format!("{} unconfirmed charge{}, all time", m.count, plural(m.count)),
            "guess": guess, "options": options, "question": question}));
    }
    Ok::<_, Fail>(Value::Array(items))
    })?;
    let mut items: Vec<Value> =
        cards.as_array().into_iter().flatten().filter(|c| !marks.contains_key(c.s("key"))).cloned().collect();
    let bills = d.at("bills");
    for s in arr(bills, "unlisted_series") {
        let sk = fstr(s.at("series_key"));
        if marks.contains_key(&format!("series:{sk}")) || matches!(s.at("status").as_str(), Some("keep" | "cancelled" | "notbill")) {
            continue;
        }
        let sub = s.s("kind") == "subscription";
        let (typ, occ) = (s.i("typical_cents"), s.i("occurrences"));
        items.push(json!({"kind": "series", "key": format!("series:{sk}"), "series_key": s.at("series_key"), "merchant_key": s.at("merchant_key"),
            "merchant": s.at("merchant"), "cents": s.at("typical_cents"), "cadence": s.at("cadence"), "due_day": s.at("due_day"),
            "count": s.at("occurrences"), "category": s.at("category"), "path": tax.path(s.s("category")),
            "impact_cents": typ * occ, "impact_basis": format!("typical charge × {occ} charges seen"),
            "guess": {"action": if sub { "subscription" } else { "bill" }, "category": s.at("category"),
                      "label": if sub { "A subscription" } else { "A bill to track" }, "confidence": null, "source": "detected"},
            "options": [{"action": "bill", "label": "Track as a bill"}, {"action": "subscription", "label": "A subscription"},
                        {"action": "not_bill", "label": "Not a bill"}],
            "question": format!("{} repeats {} ({}). Is it a bill you want tracked?", fstr(s.at("merchant")), fstr(s.at("cadence")), fmt(typ))}));
    }
    for b in arr(bills, "unmatched_bills") {
        let id = fstr(b.at("id"));
        if marks.contains_key(&format!("bill:{id}")) || b.is("paid_from") {
            continue;
        }
        let label = fstr(b.at("label"));
        let q = if b.is("stale") {
            format!("{label} has not posted since {}. Paid from a card or somewhere else now, or did it stop?", fstr(b.at("last_seen")))
        } else {
            format!("{label} is on your list but not in the bank data. Paid from a card or elsewhere?")
        };
        let note = b.s("note").to_lowercase();
        let hint = if note.contains("card") {
            Some(("card", "Paid from a card"))
        } else if note.contains("elsewhere") || note.contains("cash") {
            Some(("elsewhere", "Paid elsewhere"))
        } else {
            None
        };
        let amt = if b.is("amount_cents") { b.i("amount_cents") } else { 0 };
        items.push(json!({"kind": "bill", "key": format!("bill:{id}"), "bill_id": b.at("id"), "merchant": b.at("label"), "cents": amt,
            "due_day": b.at("due_day"), "impact_cents": amt * 12, "impact_basis": "yearly: the amount on your list × 12",
            "guess": hint.map(|(a, l)| json!({"action": a, "label": l, "category": null, "confidence": null, "source": "your note"})),
            "options": [{"action": "card", "label": "Paid from a card"}, {"action": "elsewhere", "label": "Paid elsewhere"},
                        {"action": "remove", "label": "Remove from my list"}],
            "stale": b.is("stale"), "last_seen": b.at("last_seen"), "question": q}));
    }
    if ctx.cfg.receipts {
        let later = |c: &Value| marks.get(c.s("key")).and_then(Value::as_str) != Some("later");
        items.extend(receipt_checks(ctx, tax)?.into_iter().filter(|c| later(c)));
        items.extend(match_checks(ctx, v)?.into_iter().filter(|c| later(c)));
    }
    items.extend(arr(d, "statement_items").iter().cloned());
    items.sort_by(|a, b| imp(b).partial_cmp(&imp(a)).unwrap_or(std::cmp::Ordering::Equal));
    let prog = progress(ctx, &items)?;
    Ok(json!({"items": items, "count": items.len(), "progress": prog}))
}

fn imp(v: &Value) -> f64 {
    v.at("impact_cents").as_f64().unwrap_or(0.0)
}

pub fn checks(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    checks_value(ctx, &v)
}
