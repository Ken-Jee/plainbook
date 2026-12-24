use crate::engine::{self, account_names, is_spend, role_of, txn_view};
use crate::pages::{arr, median_int};
use crate::py::fstr;
use crate::py::{truthy, Get};
use crate::tax::Taxonomy;
use crate::{err, month_arg, unicode, Ctx, Fail, Res, View, Q};
use indexmap::IndexMap;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

pub const VIEWER: i64 = 1;

pub(crate) type Nodes = HashMap<String, HashSet<String>>;

pub(crate) fn as_of_data(v: &View) -> Value {
    let s = &v.d["sync"];
    if truthy(s.at("last_ok_at")) { s.at("last_ok_at").clone() } else { s.at("last_sync_at").clone() }
}

pub(crate) fn whole_cents(t: &Value) -> i64 {
    match t.get("split_total_cents") {
        Some(x) => crate::py::int(x),
        None => t.i("amount_cents"),
    }
}

pub(crate) fn in_band(t: &Value, typ: Option<i64>) -> bool {
    match typ {
        None => true,
        Some(typ) => ((whole_cents(t).abs() - typ).abs() as f64) <= 0.12 * typ as f64 + 100.0,
    }
}

pub fn resolve_category(tax: &Taxonomy, r: &str) -> Option<String> {
    let mut seen = HashSet::new();
    let mut cur = Some(r.to_string());
    while let Some(c) = cur {
        let n = tax.nodes.get(&c)?;
        if !seen.insert(c.clone()) {
            return None;
        }
        if !n.archived {
            return Some(c);
        }
        cur = n.merged_into.clone();
    }
    None
}

fn series_spec(key: &str, series: Option<&Value>) -> (String, bool, Option<i64>) {
    let (mk, rest) = match key.rfind('|') { Some(i) => (&key[..i], &key[i + 1..]), None => ("", key) };
    let (direction, band) = match rest.find('@') { Some(i) => (&rest[..i], &rest[i + 1..]), None => (rest, "") };
    let mut typ = None;
    if !band.is_empty() {
        typ = match series {
            Some(s) if truthy(s) && s.is("band") => Some(s.i("typical_cents")),
            _ if band.chars().all(|c| unicode::digit(c).is_some()) => unicode::int(band).map(|b| b * 100),
            _ => None,
        };
    }
    (mk.to_string(), direction == "in", typ)
}

fn rule_matches(r: &Value, t: &Value) -> bool {
    let pat = r.text("pattern").to_lowercase();
    if pat.is_empty() {
        return false;
    }
    let field = if r.is("field") { r.s("field") } else { "any" };
    let target = if field == "any" {
        format!("{} {}", crate::pages::or_text(t, "name"), crate::pages::or_text(t, "merchant_name"))
    } else {
        crate::pages::or_text(t, if field == "name" { "name" } else { "merchant_name" })
    };
    target.to_lowercase().contains(&pat)
}

fn series_for(m: &Value, ctx: &Value) -> Option<String> {
    if m.s("kind") == "series" {
        return Some(fstr(m.at("ref")));
    }
    ctx["bills"].get(fstr(m.at("ref"))).and_then(|x| x.as_str()).filter(|s| !s.is_empty()).map(str::to_string)
}

pub(crate) fn member_matches(m: &Value, t: &Value, tax: &Taxonomy, ctx: &Value, nodes: &mut Nodes) -> bool {
    let r = fstr(m.at("ref"));
    match m.s("kind") {
        "category" => {
            let set = nodes.entry(r.clone()).or_insert_with(|| {
                resolve_category(tax, &r).map(|n| tax.descendants(&n).into_iter().collect()).unwrap_or_default()
            });
            set.contains(t.s("category"))
        }
        "merchant" => t.s("merchant_key") == r,
        "series" | "bill" => {
            let Some(key) = series_for(m, ctx) else { return false };
            let (mk, inflow, typ) = series_spec(&key, ctx["series"].get(&key));
            t.s("merchant_key") == mk && (whole_cents(t) > 0) == inflow && in_band(t, typ)
        }
        "rule" => ctx["rules"].get(&r).is_some_and(|x| truthy(x) && rule_matches(x, t)),
        "txn" => t.s("transaction_id") == r || crate::py::or(t.at("split_of"), t.at("transaction_id")).as_str() == Some(r.as_str()),
        _ => false,
    }
}

fn visible(f: &Value, viewer: i64) -> bool {
    f.at("owner_id").as_i64() == Some(viewer) || f.at("visibility").as_str() == Some("household")
}

pub(crate) fn visible_folders(v: &View, viewer: i64, archived: bool) -> Vec<&Value> {
    arr(&v.d["folders"]["folders"]).iter().filter(|f| visible(f, viewer) && (archived || !f.is("archived_at"))).collect()
}

pub(crate) fn folder_by_slug<'a>(v: &'a View, slug: &str, viewer: i64) -> Result<&'a Value, Fail> {
    visible_folders(v, viewer, true)
        .into_iter()
        .filter(|f| f.s("slug") == slug)
        .min_by_key(|f| (f.at("owner_id").as_i64() != Some(viewer), f.i("id")))
        .ok_or_else(|| err(404, "no such folder"))
}

fn typical(by_month: &Value, months: &Value) -> Value {
    let vals: Vec<i64> = arr(months).iter().map(|m| by_month.get(m.as_str().unwrap_or("")).map(crate::py::int).unwrap_or(0)).collect();
    if vals.len() >= 2 { Value::from(median_int(&vals)) } else { Value::Null }
}

fn members_summary(members: &[Value]) -> Value {
    let mut s: IndexMap<&str, i64> = ["categories", "merchants", "series", "bills", "rules", "added", "left_out"].iter().map(|k| (*k, 0)).collect();
    for m in members {
        let k = match m.s("kind") {
            "txn" => if m.s("mode") == "out" { "left_out" } else { "added" },
            "category" => "categories",
            "merchant" => "merchants",
            "series" => "series",
            "bill" => "bills",
            "rule" => "rules",
            _ => continue,
        };
        *s.get_mut(k).unwrap() += 1;
    }
    json!(s)
}

fn folder_item(v: &View, f: &Value) -> Result<Value, Fail> {
    let fd = &v.d["folders"];
    let ts = &v.d["ts"];
    let fid = fstr(f.at("id"));
    let fig = fd["figures"].get(&fid).ok_or(Fail::Crash("KeyError"))?;
    let members = arr(&fd["members"][&fid]);
    let ms = fd["membership"].get(&fid).ok_or(Fail::Crash("KeyError"))?;
    let cur = ts.s("current");
    let empty = if members.is_empty() { Value::from("no-members") } else if !truthy(ms) { Value::from("no-matches") } else { Value::Null };
    Ok(json!({"id": f.at("id"), "slug": f.at("slug"), "name": f.at("name"), "color": f.at("color"), "sort": f.at("sort"),
        "visibility": f.at("visibility"), "owner_id": f.at("owner_id"), "archived": f.is("archived_at"),
        "members_summary": members_summary(members),
        "month_spend_cents": fig["by_month"].get(cur).cloned().unwrap_or(Value::from(0)),
        "typical_cents": if truthy(ms) { typical(&fig["by_month"], &ts["typical_from"]) } else { Value::Null },
        "count": fig["count_by_month"].get(cur).cloned().unwrap_or(Value::from(0)),
        "empty": empty}))
}

pub fn folders_list(ctx: &Ctx, q: &Q) -> Res {
    let v = ctx.view()?;
    let items = visible_folders(&v, VIEWER, q.get("archived") == Some("1")).into_iter().map(|f| folder_item(&v, f)).collect::<Result<Vec<_>, _>>()?;
    Ok(json!({"folders": items, "as_of": as_of_data(&v), "month": v.d["ts"]["current"],
        "basis": "spend this month in each folder: posted and pending charges, refunds netted, transfers and income not counted; folders can share a charge, so they are never added together"}))
}

fn member_view(v: &View, m: &Value, labels: &HashMap<&str, &Value>) -> (Value, String) {
    let tax = &v.tax;
    let ctx = &v.d["folders"]["ctx"];
    let r = fstr(m.at("ref"));
    match m.s("kind") {
        "category" => {
            let Some(node) = resolve_category(tax, &r) else {
                return (Value::from(tax.label(&r)), "this category was retired: remove it or add the one that replaced it".into());
            };
            let mut detail = tax.path(&node) + if tax.kids(Some(&node)).is_empty() { "" } else { " and its subcategories" };
            if node != r {
                detail += &format!(" (merged from {})", tax.label(&r));
            }
            (Value::from(tax.label(&node)), detail)
        }
        "merchant" => (labels.get(r.as_str()).map(|x| (*x).clone()).unwrap_or(Value::from(r.clone())), "every charge from this merchant".into()),
        "series" => match ctx["series"].get(&r).filter(|s| truthy(s)) {
            Some(s) => (s.at("merchant").clone(), format!("{}, about {} a charge", fstr(s.at("cadence")), engine::fmt(s.i("typical_cents")))),
            None => (Value::from(r.rsplit_once('|').map(|x| x.0).unwrap_or(&r)), "no longer detected as recurring".into()),
        },
        "bill" => match arr(&v.d["bills"]["bills"]).iter().find(|b| fstr(b.at("id")) == r) {
            None => (Value::from(format!("Bill {r}")), "no longer on your list: brings nothing".into()),
            Some(b) => (b.at("label").clone(), if b.is("matched") { format!("its charges from {}", fstr(b.at("merchant"))) } else { "not matched to a charge yet: brings nothing".into() }),
        },
        "rule" => match ctx["rules"].get(&r).filter(|x| truthy(x)) {
            Some(x) => (Value::from(format!("Rule “{}”", fstr(x.at("pattern")))), "charges whose bank text contains it".into()),
            None => (Value::from(format!("Rule {r}")), "the rule was deleted: brings nothing".into()),
        },
        _ => {
            let how = if m.s("mode") == "out" { "left out" } else { "added by hand" };
            match arr(&v.d["txns"]).iter().find(|x| x.s("transaction_id") == r || x.at("split_of").as_str() == Some(r.as_str())) {
                Some(t) => {
                    let amt = if r == t.s("transaction_id") { t.i("amount_cents") } else { whole_cents(t) };
                    (t.at("merchant").clone(), format!("{} · {} · {how}", fstr(t.at("date")), engine::fmt(amt.abs())))
                }
                None => (Value::from("A charge"), format!("no longer in the bank data · {how}")),
            }
        }
    }
}

pub fn folder_page(ctx: &Ctx, slug: &str, q: &Q) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let fd = &d["folders"];
    let ts = &d["ts"];
    let tax = &v.tax;
    let f = folder_by_slug(&v, slug, VIEWER)?;
    let month = month_arg(q.get("month"), ts.s("current"))?;
    if ts["by_month"].get(&month).is_none() {
        return Err(err(404, "no data for that month"));
    }
    let fid = fstr(f.at("id"));
    let fig = fd["figures"].get(&fid).ok_or(Fail::Crash("KeyError"))?;
    let members = arr(&fd["members"][&fid]);
    let ids_v = fd["membership"].get(&fid).ok_or(Fail::Crash("KeyError"))?;
    let ids = arr(ids_v);
    let rows: Vec<&Value> = ids.iter().map(|i| rebuild::folders::row(d, i.as_str().unwrap_or("")).ok_or(Fail::Crash("KeyError"))).collect::<Result<_, _>>()?;
    let in_month: Vec<&Value> = rows.iter().copied().filter(|t| t.s("date").get(..7) == Some(month.as_str())).collect();
    let spend = fig["by_month"].get(&month).map(crate::py::int).unwrap_or(0);
    let typical_v = if !ids.is_empty() { typical(&fig["by_month"], &ts["typical_from"]) } else { Value::Null };
    let mut merchants: IndexMap<String, (Value, Value, i64, i64)> = IndexMap::new();
    for t in in_month.iter().filter(|t| is_spend(t)) {
        let e = merchants.entry(t.s("merchant_key").to_string()).or_insert_with(|| (t.at("merchant").clone(), Value::from(tax.label(t.s("category"))), 0, 0));
        e.2 += -t.i("amount_cents");
        e.3 += 1;
    }
    let mut top: Vec<(String, (Value, Value, i64, i64))> = merchants.into_iter().collect();
    top.sort_by_key(|a| (-a.1.2, fstr(&a.1.0)));
    top.truncate(8);
    let mut others: HashSet<&str> = HashSet::new();
    for g in visible_folders(&v, VIEWER, false) {
        if fstr(g.at("id")) != fid {
            others.extend(arr(&fd["membership"][fstr(g.at("id"))]).iter().filter_map(|x| x.as_str()));
        }
    }
    let skipped: Vec<&Value> = in_month.iter().copied().filter(|t| !is_spend(t)).collect();
    let mut kinds: IndexMap<String, i64> = IndexMap::new();
    for t in &skipped {
        *kinds.entry(role_of(t)).or_default() += 1;
    }
    let mut labels: HashMap<&str, &Value> = HashMap::new();
    for t in arr(&d["txns"]) {
        labels.entry(t.s("merchant_key")).or_insert(t.at("merchant"));
    }
    let counts = &fd["member_counts"][&fid];
    let mviews: Vec<Value> = members.iter().enumerate().map(|(i, m)| {
        let (label, detail) = member_view(&v, m, &labels);
        json!({"kind": m.at("kind"), "ref": m.at("ref"), "mode": m.at("mode"), "label": label, "detail": detail,
            "matches": counts.get(i.to_string()).cloned().unwrap_or(Value::from(0))})
    }).collect();
    let mut nodes: HashSet<String> = HashSet::new();
    for m in members {
        if m.s("kind") == "category"
            && let Some(n) = resolve_category(tax, &fstr(m.at("ref"))) {
                nodes.extend(tax.descendants(&n));
            }
    }
    let have: HashSet<String> = members.iter().filter(|m| m.s("kind") == "merchant").map(|m| fstr(m.at("ref"))).collect();
    let mut sugg: IndexMap<String, (Value, i64, i64)> = IndexMap::new();
    for t in arr(&d["txns"]) {
        if nodes.contains(t.s("category")) && !have.contains(t.s("merchant_key")) && is_spend(t) {
            let e = sugg.entry(t.s("merchant_key").to_string()).or_insert_with(|| (t.at("merchant").clone(), 0, 0));
            e.1 += 1;
            e.2 += -t.i("amount_cents");
        }
    }
    let mut sg: Vec<(String, (Value, i64, i64))> = sugg.into_iter().collect();
    sg.sort_by_key(|a| (-a.1.2, fstr(&a.1.0)));
    sg.truncate(5);
    let limit = q.int("limit", 50)?.clamp(1, 200) as usize;
    let names = account_names(arr(&d["accounts"]));
    let in_ids: HashSet<&str> = in_month.iter().map(|t| t.s("transaction_id")).collect();
    let fname = fstr(f.at("name"));
    let tm = arr(&ts["months"]);
    let delta = if typical_v.is_null() { Value::Null } else { Value::from(spend - crate::py::int(&typical_v)) };
    Ok(json!({
        "folder": folder_item(&v, f)?, "as_of": as_of_data(&v), "month": month, "current": ts["current"],
        "spend_cents": spend, "typical_cents": typical_v, "delta_cents": delta,
        "basis": format!("Spend in {fname} for {month}: posted and pending charges, refunds netted, transfers and income listed but not counted, and a charge several members match counted once"),
        "typical_basis": ts["basis"]["typical"],
        "months": tm[tm.len().saturating_sub(12)..].iter().map(|m| {
            let ms = m.as_str().unwrap_or("");
            json!({"month": m, "cents": fig["by_month"].get(ms).cloned().unwrap_or(Value::from(0)), "count": fig["count_by_month"].get(ms).cloned().unwrap_or(Value::from(0))})
        }).collect::<Vec<_>>(),
        "top_merchants": top.into_iter().map(|(k, (label, eyebrow, cents, count))| json!({"merchant_key": k, "label": label, "eyebrow": eyebrow, "cents": cents, "count": count})).collect::<Vec<_>>(),
        "charges": in_month.iter().take(limit).map(|t| txn_view(t, &names, tax)).collect::<Vec<_>>(), "charges_total": in_month.len(),
        "not_counted": {"count": skipped.len(), "cents": skipped.iter().map(|t| t.i("amount_cents")).sum::<i64>(), "kinds": kinds},
        "members": mviews,
        "suggestions": sg.into_iter().map(|(k, (label, count, cents))| json!({"kind": "merchant", "ref": k, "label": label, "count": count, "cents": cents})).collect::<Vec<_>>(),
        "in_other_folders": in_ids.iter().filter(|i| others.contains(*i)).count(),
        "empty": if members.is_empty() { Value::from("no-members") } else if ids.is_empty() { Value::from("no-matches") } else { Value::Null },
    }))
}
