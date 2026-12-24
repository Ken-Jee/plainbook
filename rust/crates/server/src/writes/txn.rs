use super::{api, crash, s200, str_field, truthy, Body, R};
use crate::hub::Hub;
use super::now;
use rebuild::taxonomy::{slug, ROLES};
use rusqlite::{params, Connection, Params};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use views::py::Get;

pub(super) type Sql = rusqlite::types::Value;

pub(super) struct Row(pub Vec<(String, Sql)>);

impl Row {
    pub fn get(&self, k: &str) -> &Sql {
        static NULL: Sql = Sql::Null;
        self.0.iter().find(|(c, _)| c == k).map_or(&NULL, |(_, v)| v)
    }
    pub fn set(&mut self, k: &str, v: Sql) {
        match self.0.iter_mut().find(|(c, _)| c == k) {
            Some(slot) => slot.1 = v,
            None => self.0.push((k.to_string(), v)),
        }
    }
    pub fn of(pairs: &[(&str, Sql)]) -> Row {
        Row(pairs.iter().map(|(k, v)| (k.to_string(), v.clone())).collect())
    }
    pub fn to_json(&self) -> Value {
        Value::Object(self.0.iter().map(|(k, v)| (k.clone(), sql_json(v))).collect())
    }
}

pub(super) fn fetch<P: Params>(conn: &Connection, sql: &str, args: P) -> R<Option<Row>> {
    let mut st = conn.prepare(sql)?;
    let cols: Vec<String> = st.column_names().map(|s| s.to_string()).collect();
    let mut q = st.query(args)?;
    let Some(r) = q.next()? else { return Ok(None) };
    let mut out = Vec::with_capacity(cols.len());
    for (i, c) in cols.into_iter().enumerate() {
        out.push((c, r.get::<_, Sql>(i)?));
    }
    Ok(Some(Row(out)))
}

pub(super) fn sql_truthy(v: &Sql) -> bool {
    match v {
        Sql::Null => false,
        Sql::Integer(i) => *i != 0,
        Sql::Real(f) => *f != 0.0,
        Sql::Text(t) => !t.is_empty(),
        Sql::Blob(b) => !b.is_empty(),
    }
}

pub(super) fn sql_json(v: &Sql) -> Value {
    views::db::value(rusqlite::types::ValueRef::from(v))
}

pub(super) fn sql_int(v: &Sql) -> R<i64> {
    match v {
        Sql::Null => Ok(0),
        Sql::Integer(i) => Ok(*i),
        Sql::Real(f) if f.is_finite() => Ok(f.trunc() as i64),
        Sql::Text(t) if t.is_empty() => Ok(0),
        Sql::Text(t) => views::unicode::int(t).map_or_else(|| crash("ValueError"), Ok),
        _ => crash("TypeError"),
    }
}

pub(super) fn text(v: Option<String>) -> Sql {
    v.map_or(Sql::Null, Sql::Text)
}

pub(super) fn str_or_none(body: &Body, k: &str) -> R<Option<String>> {
    Ok(s200(body, k)?.filter(|s| !s.is_empty()))
}

fn known(tax: &views::tax::Taxonomy, v: &Value) -> R<bool> {
    match v {
        Value::String(s) => Ok(tax.has(s) && tax.active(s)),
        Value::Array(_) | Value::Object(_) => crash("TypeError"),
        _ => Ok(false),
    }
}

pub fn patch_transaction(hub: &mut Hub, tid: &str, body: &Body) -> R<Value> {
    override_transaction(hub, tid, body)?;
    super::view_json(hub, &format!("/api/transactions/{tid}"), &[])
}

pub(super) fn override_transaction(hub: &mut Hub, tid: &str, body: &Body) -> R<()> {
    let view = hub.data()?;
    let d = &view.d;
    let txns = rebuild::py::arr(&d["txns"]);
    let tid = txns.iter().find(|x| x.s("transaction_id") == tid).and_then(|x| x.at("split_of").as_str()).unwrap_or(tid);
    if (d["splits"].get(tid).is_some() || txns.iter().any(|x| x.s("transaction_id") == tid && x.is("split_of"))) && body.keys().any(|k| !["note", "tags", "reviewed"].contains(&k.as_str())) {
        return api(400, "edit the split instead");
    }
    if !txns.iter().any(|x| x.s("transaction_id") == tid || x.at("split_of").as_str() == Some(tid)) {
        return api(404, "no such transaction");
    }
    if let Some(cat) = body.get("category").filter(|c| !c.is_null())
        && !known(&view.tax, cat)? {
            return api(400, "unknown category");
        }
    let mut cur = fetch(&hub.hub, "SELECT * FROM txn_overrides WHERE transaction_id=?", [tid])?;
    if cur.is_none() && let Some(pending) = txns.iter().find(|x| x.s("transaction_id") == tid || x.at("split_of").as_str() == Some(tid)).and_then(|x| x.at("pending_transaction_id").as_str()) {
        cur = fetch(&hub.hub, "SELECT * FROM txn_overrides WHERE transaction_id=?", [pending])?;
    }
    let mut row = cur.unwrap_or_else(|| Row::of(&[("category", Sql::Null), ("merchant_label", Sql::Null), ("note", Sql::Null)]));
    for k in ["category", "merchant_label", "note"] {
        if body.contains_key(k) {
            row.set(k, text(if k == "note" { str_field(body, k, 500)?.filter(|s| !s.is_empty()) } else { str_or_none(body, k)? }));
        }
    }
    if let Some(tags) = body.get("tags") {
        let Some(tags) = tags.as_array().filter(|a| a.len() <= 30) else { return api(400, "tags must be a list of at most 30 names") };
        let mut names = Vec::new();
        for tag in tags {
            let Some(name) = tag.as_str().filter(|s| !s.chars().any(char::is_control)).map(str::trim).filter(|s| !s.is_empty() && s.chars().count() <= 60) else { return api(400, "tag names must be 1–60 characters") };
            if !names.iter().any(|s: &String| s.to_lowercase() == name.to_lowercase()) { names.push(name.to_string()); }
        }
        row.set("tags", Sql::Text(serde_json::to_string(&names).unwrap()));
    }
    if let Some(reviewed) = body.get("reviewed") {
        let Some(value) = reviewed.as_bool() else { return api(400, "reviewed must be true or false") };
        row.set("reviewed", Sql::Integer(i64::from(value)));
    }
    hub.hub.execute(
        "INSERT INTO txn_overrides(transaction_id, category, merchant_label, note, updated_at, tags, reviewed) VALUES(?,?,?,?,?,?,?) \
         ON CONFLICT(transaction_id) DO UPDATE SET category=excluded.category, merchant_label=excluded.merchant_label, \
         note=excluded.note, updated_at=excluded.updated_at, tags=excluded.tags, reviewed=excluded.reviewed",
        params![tid, row.get("category"), row.get("merchant_label"), row.get("note"), now(), match row.get("tags") { Sql::Text(s) => s.as_str(), _ => "[]" }, row.get("reviewed")],
    )?;
    hub.bump();
    Ok(())
}

pub fn patch_merchant(hub: &mut Hub, key: &str, body: &Body) -> R<Value> {
    let tax = super::taxonomy(hub)?;
    let cat = s200(body, "category")?;
    if let Some(c) = &cat
        && !(tax.has(c) && tax.active(c)) {
            return api(400, "unknown category");
        }
    let cur = fetch(&hub.hub, "SELECT * FROM merchants WHERE merchant_key=?", [key])?;
    let mut row = cur.unwrap_or_else(|| {
        Row::of(&[("label", Sql::Null), ("category", Sql::Null), ("what", Sql::Null), ("kind", Sql::Null)])
    });
    for k in ["label", "category", "what", "kind"] {
        if body.contains_key(k) {
            row.set(k, text(str_or_none(body, k)?));
        }
    }
    let decided = body.contains_key("category") || truthy(body, "confirm");
    if truthy(body, "confirm") && !body.contains_key("category") && !sql_truthy(row.get("category")) {
        let view = hub.data()?;
        let shown = view.d["txns"]
            .as_array()
            .and_then(|ts| ts.iter().find(|t| t.s("merchant_key") == key))
            .and_then(|t| t["category"].as_str().map(str::to_owned));
        let Some(shown) = shown else { return api(404, "no such merchant") };
        row.set("category", Sql::Text(tax.normalise(Some(&shown))));
    }
    let confirmed = if decided { 1 } else { sql_int(row.get("confirmed"))? };
    let source = if decided || !sql_truthy(row.get("source")) { Sql::Text("user".into()) } else { row.get("source").clone() };
    hub.hub.execute(
        "INSERT INTO merchants(merchant_key, label, category, updated_at, confirmed, source, what, kind, confidence, reason) VALUES(?,?,?,?,?,?,?,?,?,?) \
         ON CONFLICT(merchant_key) DO UPDATE SET label=excluded.label, category=excluded.category, updated_at=excluded.updated_at, \
         confirmed=excluded.confirmed, source=excluded.source, what=excluded.what, kind=excluded.kind",
        params![key, row.get("label"), row.get("category"), now(), confirmed, &source, row.get("what"), row.get("kind"),
            row.get("confidence"), row.get("reason")],
    )?;
    hub.bump();
    Ok(json!({"merchant_key": key, "label": sql_json(row.get("label")), "category": sql_json(row.get("category")),
        "confirmed": confirmed != 0, "source": sql_json(&source)}))
}

pub fn add_rule(hub: &mut Hub, body: &Body) -> R<Value> {
    let pat = s200(body, "pattern")?.unwrap_or_default();
    let pat = views::unicode::strip(&pat);
    if pat.chars().count() < 2 {
        return api(400, "pattern too short");
    }
    let cat = str_or_none(body, "category")?;
    let tax = super::taxonomy(hub)?;
    if let Some(c) = &cat
        && !(tax.has(c) && tax.active(c)) {
            return api(400, "unknown category");
        }
    let field = str_or_none(body, "field")?.unwrap_or_else(|| "any".into());
    if !["any", "name", "merchant"].contains(&field.as_str()) {
        return api(400, "bad field");
    }
    let label = str_or_none(body, "label")?;
    hub.hub.execute(
        "INSERT INTO rules(pattern, field, category, label, created_at) VALUES(?,?,?,?,?)",
        params![pat, field, cat, label, now()],
    )?;
    let id = hub.hub.last_insert_rowid();
    hub.bump();
    match fetch(&hub.hub, "SELECT * FROM rules WHERE id=?", [id])? {
        Some(r) => Ok(r.to_json()),
        None => crash("TypeError"),
    }
}

pub fn delete_rule(hub: &mut Hub, rid: i64) -> R<Value> {
    let n = hub.hub.execute("DELETE FROM rules WHERE id=?", [rid])?;
    if n == 0 {
        return api(404, "no such rule");
    }
    hub.bump();
    Ok(json!({"deleted": rid}))
}

pub fn add_node(hub: &mut Hub, body: &Body) -> R<Value> {
    let tax = super::taxonomy(hub)?;
    let label = str_field(body, "label", 40)?.unwrap_or_default();
    let label = views::unicode::strip(&label).to_string();
    let parent = s200(body, "parent_id")?;
    if label.chars().count() < 2 {
        return api(400, "label too short");
    }
    if let Some(p) = &parent {
        if !tax.has(p) {
            return api(400, "unknown parent");
        }
        if tax.depth(p) >= 3 {
            return api(400, "too deep");
        }
    }
    let role = s200(body, "role")?;
    if parent.is_none() && !role.as_deref().is_some_and(|r| ROLES.contains(&r)) {
        return api(400, "a bucket needs a role");
    }
    let nid = slug(&label, parent.as_deref());
    if tax.has(&nid) {
        return api(409, "already exists");
    }
    let stamp = now();
    let own_role = if parent.is_none() { role } else { None };
    hub.hub.execute(
        "INSERT INTO taxonomy(id, parent_id, label, role, sort, source, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        params![nid, parent, label, own_role, 500, "user", stamp, stamp],
    )?;
    hub.bump();
    Ok(json!({"id": nid, "parent_id": parent, "label": label}))
}

const MERGE_TABLES: [&str; 8] =
    ["merchants", "txn_overrides", "rules", "bills", "txn_splits", "item_rules", "receipt_items", "receipt_links"];

/// The merged category plans what all of them planned, month by month. A month in which none has a plan has none.
fn merge_plans(conn: &Connection, moved: &[String], target: &str) -> R<()> {
    let mut months: BTreeMap<String, Vec<(&str, Option<(i64, bool)>)>> = BTreeMap::new();
    for cat in moved.iter().map(String::as_str).chain([target]) {
        for b in views::db::rows(conn, "SELECT * FROM budget_versions WHERE category=?", [cat])? {
            let plan = (!b.is("removed")).then(|| (b.i("amount_cents"), b.is("rollover")));
            months.entry(b.s("month_from").to_owned()).or_default().push((cat, plan));
        }
        if cat != target {
            conn.execute("DELETE FROM budgets WHERE category=?", [cat])?;
        }
    }
    let mut now: BTreeMap<&str, (i64, bool)> = BTreeMap::new();
    for (month, changes) in months {
        for (cat, plan) in changes {
            match plan {
                Some(plan) => now.insert(cat, plan),
                None => now.remove(cat),
            };
        }
        if now.is_empty() {
            conn.execute("INSERT OR IGNORE INTO budget_stops(category, month_from) VALUES(?,?)", params![target, month])?;
            continue;
        }
        let Some(cents) = now.values().try_fold(0i64, |sum, (cents, _)| sum.checked_add(*cents)) else { return crash("OverflowError") };
        let rollover = now.get(target).map_or_else(|| now.values().any(|(_, on)| *on), |(_, on)| *on);
        conn.execute(
            "INSERT INTO budgets(category, month_from, amount_cents, rollover) VALUES(?,?,?,?) \
             ON CONFLICT(category, month_from) DO UPDATE SET amount_cents=excluded.amount_cents, rollover=excluded.rollover",
            params![target, month, cents, rollover as i64],
        )?;
    }
    Ok(())
}

pub fn patch_node(hub: &mut Hub, nid: &str, body: &Body) -> R<Value> {
    let tax = super::taxonomy(hub)?;
    let Some(node) = tax.nodes.get(nid) else { return api(404, "no such category") };
    let stored = fetch(&hub.hub, "SELECT * FROM taxonomy WHERE id=?", [nid])?.unwrap_or_else(|| Row(Vec::new()));
    let mut label = node.label.clone();
    let mut parent_id = node.parent_id.clone();
    let mut role = stored.get("role").clone();
    let mut archived = stored.get("archived").clone();
    let mut merged_into = stored.get("merged_into").clone();
    if body.contains_key("label") {
        let l = str_field(body, "label", 40)?.unwrap_or_default();
        let l = views::unicode::strip(&l);
        if l.chars().count() < 2 {
            return api(400, "label too short");
        }
        label = l.to_string();
    }
    if body.contains_key("parent_id") {
        let parent = s200(body, "parent_id")?;
        match &parent {
            Some(p) => {
                let desc = tax.descendants(nid);
                if !tax.has(p) || p == nid || desc.contains(p) {
                    return api(400, "bad parent");
                }
                let below = desc.iter().map(|x| tax.depth(x)).max().unwrap_or(0) - tax.depth(nid);
                if tax.depth(p) + 1 + below > 3 {
                    return api(400, "too deep");
                }
            }
            None if !(sql_truthy(&role) || truthy(body, "role")) => return api(400, "a bucket needs a role"),
            None => {}
        }
        parent_id = parent;
    }
    if body.contains_key("role") {
        let r = s200(body, "role")?;
        if r.as_deref().is_some_and(|r| !ROLES.contains(&r)) {
            return api(400, "unknown role");
        }
        role = text(r);
    }
    if parent_id.is_some() && (body.contains_key("parent_id") || body.contains_key("role")) {
        role = Sql::Null; // only a top-level group has a role of its own
    }
    let mut merged = false;
    super::transaction::tx(hub, true, || {
        if truthy(body, "merge_into") {
            let target = s200(body, "merge_into")?.unwrap_or_default();
            if !tax.has(&target) || target == nid || tax.descendants(nid).contains(&target) {
                return api(400, "bad merge target");
            }
            merged = true;
            archived = Sql::Integer(1);
            merged_into = Sql::Text(target.clone());
            let moved = tax.descendants(nid);
            merge_plans(&hub.hub, &moved, &target)?;
            for old in moved {
                for table in MERGE_TABLES {
                    hub.hub.execute(&format!("UPDATE {table} SET category=? WHERE category=?"), params![target, old])?;
                }
                if old != nid {
                    hub.hub.execute("UPDATE taxonomy SET archived=1, merged_into=?, updated_at=? WHERE id=?", params![target, now(), old])?;
                }
            }
        }
        if let Some(a) = body.get("archived").filter(|_| !merged) {
            archived = Sql::Integer(views::py::truthy(a) as i64);
        }
        hub.hub.execute(
            "UPDATE taxonomy SET label=?, parent_id=?, role=?, archived=?, merged_into=?, updated_at=? WHERE id=?",
            params![label, parent_id, role, sql_int(&archived)?, merged_into, now(), nid],
        )?;
        Ok(())
    })?;
    let mut out = Map::new();
    out.insert("id".into(), nid.into());
    out.insert("label".into(), label.into());
    out.insert("parent_id".into(), parent_id.into());
    out.insert("role".into(), sql_json(&role));
    out.insert("archived".into(), sql_truthy(&archived).into());
    out.insert("merged_into".into(), sql_json(&merged_into));
    Ok(Value::Object(out))
}
