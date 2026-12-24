use super::{Apply, Key, checks, impact, in_tx, insert_feedback, key, plural, snap};
use crate::hub::Hub;
use crate::writes::{Body, R, api, crash, now, str_field};
use rebuild::folders::{KINDS, fold, slugify};
use rebuild::py::{arr, head};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::{BTreeSet, HashMap, HashSet};
use views::View;
use views::py::{Get, fstr, truthy};

pub(super) const ACTIONS: [&str; 6] = ["create", "rename", "archive", "add", "remove", "reorder"];
const MODES: [&str; 2] = ["in", "out"];
const NAME_MAX: usize = 40;

fn visible(f: &Value, viewer: i64) -> bool {
    f.at("owner_id").as_i64() == Some(viewer) || f.at("visibility").as_str() == Some("household")
}

fn folders(d: &View, viewer: i64, archived: bool) -> Vec<&Value> {
    arr(d.d.at("folders").at("folders")).iter().filter(|f| visible(f, viewer) && (archived || !f.is("archived_at"))).collect()
}

fn folder_by_slug<'d>(d: &'d View, slug: &str, viewer: i64) -> R<&'d Value> {
    match folders(d, viewer, true)
        .into_iter()
        .filter(|f| f.at("slug").as_str() == Some(slug))
        .min_by_key(|f| (f.at("owner_id").as_i64() != Some(viewer), f.i("id")))
    {
        Some(f) => Ok(f),
        None => api(404, "no such folder"),
    }
}

fn folder_name(d: &View, body: &Body, viewer: i64, keep: Option<i64>) -> R<String> {
    let raw = str_field(body, "name", 200)?.unwrap_or_default();
    let name = raw.split(views::unicode::is_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ");
    if name.is_empty() {
        return api(400, "name required");
    }
    if name.chars().count() > NAME_MAX {
        return api(400, format!("a folder name is at most {NAME_MAX} characters"));
    }
    let folded = fold(&name);
    if folded.is_empty() {
        return api(400, "a folder name needs a letter or a digit");
    }
    if folders(d, viewer, false).iter().any(|f| fold(&fstr(f.at("name"))) == folded && f.at("id").as_i64() != keep) {
        return api(409, format!("you already have a folder called {name}"));
    }
    Ok(name)
}

fn unique_slug(conn: &Connection, owner: i64, name: &str) -> R<String> {
    let base = slugify(name);
    let have: HashSet<String> = views::db::rows(conn, "SELECT slug FROM folders WHERE owner_id=?", [owner])?
        .into_iter()
        .filter_map(|r| r.at("slug").as_str().map(str::to_string))
        .collect();
    let (mut slug, mut n) = (base.clone(), 2);
    while have.contains(&slug) {
        slug = format!("{}-{n}", head(&base, 29));
        n += 1;
    }
    Ok(slug)
}

fn exists(conn: &Connection, sql: &str, id: i64) -> R<bool> {
    Ok(conn.query_row(sql, [id], |_| Ok(())).optional()?.is_some())
}

fn id_ref(conn: &Connection, r: &str, sql: &str) -> R<Option<String>> {
    match crate::writes::digits(r, 11).transpose()? {
        Some(n) if exists(conn, sql, n)? => Ok(Some(n.to_string())),
        _ => Ok(None),
    }
}

fn member_ref(conn: &Connection, d: &View, kind: &str, r: &str) -> R<String> {
    let txns = arr(d.d.at("txns"));
    match kind {
        "category" => {
            if !d.tax.has(r) || !d.tax.active(r) {
                return api(400, "unknown category");
            }
        }
        "merchant" => {
            if !txns.iter().any(|t| t.at("merchant_key").as_str() == Some(r)) {
                return api(404, "no such merchant");
            }
        }
        "series" => {
            if d.d.at("folders").at("ctx").at("series").get(r).is_none() {
                return api(404, "no such series");
            }
        }
        "bill" => {
            return match id_ref(conn, r, "SELECT 1 FROM bills WHERE id=? AND active=1")? {
                Some(s) => Ok(s),
                None => api(404, "no such bill"),
            };
        }
        "rule" => {
            return match id_ref(conn, r, "SELECT 1 FROM rules WHERE id=?")? {
                Some(s) => Ok(s),
                None => api(404, "no such rule"),
            };
        }
        _ => {
            if !txns.iter().any(|t| t.at("transaction_id").as_str() == Some(r) || t.at("split_of").as_str() == Some(r)) {
                return api(404, "no such transaction");
            }
        }
    }
    Ok(r.to_string())
}

fn member_label(d: &View, kind: &str, r: &str) -> Value {
    let tax = &d.tax;
    let ctx = d.d.at("folders").at("ctx");
    match kind {
        "category" => match views::folders::resolve_category(tax, r) {
            Some(node) => json!(tax.label(&node)),
            None => json!(tax.label(r)),
        },
        "merchant" => {
            let mut labels: HashMap<&str, &Value> = HashMap::new();
            for t in arr(d.d.at("txns")) {
                labels.entry(t.s("merchant_key")).or_insert(t.at("merchant"));
            }
            labels.get(r).map_or_else(|| json!(r), |v| (*v).clone())
        }
        "series" => match ctx.at("series").get(r).filter(|s| truthy(s)) {
            Some(s) => s.at("merchant").clone(),
            None => json!(r.rsplit_once('|').map_or(r, |x| x.0)),
        },
        "bill" => match arr(d.d.at("bills").at("bills")).iter().find(|b| fstr(b.at("id")) == r) {
            Some(b) => b.at("label").clone(),
            None => json!(format!("Bill {r}")),
        },
        "rule" => match ctx.at("rules").get(r).filter(|x| truthy(x)) {
            Some(x) => json!(format!("Rule \u{201c}{}\u{201d}", fstr(x.at("pattern")))),
            None => json!(format!("Rule {r}")),
        },
        _ => match arr(d.d.at("txns")).iter().find(|t| t.at("transaction_id").as_str() == Some(r) || t.at("split_of").as_str() == Some(r)) {
            Some(t) => t.at("merchant").clone(),
            None => json!("A charge"),
        },
    }
}

fn membership(d: &View, fid: Option<i64>) -> HashSet<String> {
    match fid.filter(|f| *f != 0) {
        Some(f) => arr(d.d.at("folders").at("membership").at(&f.to_string())).iter().map(fstr).collect(),
        None => HashSet::new(),
    }
}

fn member_row<'d>(d: &'d View, i: &str) -> Option<&'d Value> {
    rebuild::folders::row(&d.d, i).filter(|r| r.is_object())
}

pub(super) fn feedback_folder(hub: &mut Hub, body: &Body, viewer: i64, access: &crate::permission::Access) -> R<Value> {
    let mut stray: Vec<&String> =
        body.keys().filter(|k| !["target", "action", "id"].contains(&k.as_str()) && !super::FOLDER_KEYS.contains(&k.as_str())).collect();
    stray.sort();
    if let Some(k) = stray.first() {
        return api(400, format!("{} is not for folders", head(k, 40)));
    }
    let action = str_field(body, "action", 20)?.unwrap_or_default();
    let d0 = hub.data()?;
    let stamp = now();
    let mut touch: Vec<Key> = Vec::new();
    let mut payload = Body::new();
    let mut fid: Option<i64> = None;
    let mut member_mode: Option<Value> = None;
    let slug: String;
    let apply: Apply;
    if action == "create" {
        let name = folder_name(&d0, body, viewer, None)?;
        let s = unique_slug(&hub.hub, viewer, &name)?;
        let max: Option<i64> = hub.hub.query_row("SELECT max(sort) FROM folders WHERE owner_id=?", [viewer], |r| r.get(0))?;
        let sort = max.unwrap_or(0) + 1;
        payload.insert("label".into(), json!(name));
        let (st, sl) = (stamp.clone(), s.clone());
        apply = Box::new(move |hub| {
            hub.hub.execute(
                "INSERT INTO folders(owner_id, visibility, slug, name, sort, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                params![viewer, "private", sl, name, sort, st, st],
            )?;
            let new = hub.hub.last_insert_rowid();
            Ok(vec![key("folders", new), key("folder_members", new)])
        });
        slug = s;
    } else if action == "reorder" {
        let slugs: Vec<String> = match body.get("slugs") {
            Some(Value::Array(a)) if (1..=200).contains(&a.len()) && a.iter().all(Value::is_string) => {
                let v: Vec<String> = a.iter().map(fstr).collect();
                if v.iter().collect::<HashSet<_>>().len() != v.len() {
                    return api(400, "slugs must be a list of distinct folder slugs");
                }
                v
            }
            _ => return api(400, "slugs must be a list of distinct folder slugs"),
        };
        let live = folders(&d0, viewer, false);
        let first = slugs.iter().map(|x| folder_by_slug(&d0, x, viewer)).collect::<R<Vec<_>>>()?;
        if first.iter().any(|f| f.is("archived_at")) {
            return api(409, "that folder is archived");
        }
        let firsts: HashSet<i64> = first.iter().map(|f| f.i("id")).collect();
        let order: Vec<i64> =
            first.iter().map(|f| f.i("id")).chain(live.iter().filter(|f| !firsts.contains(&f.i("id"))).map(|f| f.i("id"))).collect();
        touch = order.iter().map(|id| key("folders", *id)).collect();
        slug = "*".into();
        payload.insert("label".into(), json!("Folders"));
        let st = stamp.clone();
        apply = Box::new(move |hub| {
            for (k, id) in order.iter().enumerate() {
                hub.hub.execute("UPDATE folders SET sort=?, updated_at=? WHERE id=?", params![k as i64 + 1, st, id])?;
            }
            Ok(vec![])
        });
    } else {
        let s = match str_field(body, "slug", 64)?.filter(|s| !s.is_empty()) {
            Some(s) => Some(s),
            None => str_field(body, "id", 64)?.filter(|s| !s.is_empty()),
        };
        let Some(s) = s else { return api(400, "slug required") };
        let f = folder_by_slug(&d0, &s, viewer)?;
        let id = f.i("id");
        fid = Some(id);
        if f.is("archived_at") {
            return api(409, "that folder is archived");
        }
        payload.insert("label".into(), f.at("name").clone());
        let st = stamp.clone();
        if action == "rename" {
            let name = folder_name(&d0, body, viewer, Some(id))?;
            payload.insert("from".into(), f.at("name").clone());
            payload.insert("to".into(), json!(name));
            touch = vec![key("folders", id)];
            apply = Box::new(move |hub| {
                hub.hub.execute("UPDATE folders SET name=?, updated_at=? WHERE id=?", params![name, st, id])?;
                Ok(vec![])
            });
        } else if action == "archive" {
            touch = vec![key("folders", id)];
            apply = Box::new(move |hub| {
                hub.hub.execute("UPDATE folders SET archived_at=?, updated_at=? WHERE id=?", params![st, st, id])?;
                Ok(vec![])
            });
        } else {
            let kind = str_field(body, "kind", 20)?;
            let r = str_field(body, "ref", 300)?;
            let Some(kind) = kind.filter(|k| KINDS.contains(&k.as_str())) else {
                return api(400, format!("kind must be one of {}", KINDS.join(", ")));
            };
            let Some(mut r) = r.filter(|r| !r.is_empty()) else { return api(400, "ref required") };
            let members = arr(d0.d.at("folders").at("members").at(&id.to_string()));
            let have = |k: &str, r: &str| members.iter().find(|m| m.at("kind").as_str() == Some(k) && m.at("ref").as_str() == Some(r));
            if action == "remove" {
                if body.get("mode").is_some_and(|v| !v.is_null()) {
                    return api(400, "remove takes no mode");
                }
                let Some(m) = have(&kind, &r) else { return api(404, "not in this folder") };
                member_mode = Some(m.at("mode").clone());
                let (k, rr) = (kind.clone(), r.clone());
                let (whole, part) = r.split_at(r.find('~').unwrap_or(r.len()));
                let hold = super::hold_of(&d0, whole).filter(|_| kind == "txn").map(|h| h + part);
                apply = Box::new(move |hub| {
                    hub.hub.execute("DELETE FROM folder_members WHERE folder_id=? AND kind=? AND ref IN (?,?)", params![id, k, rr, hold])?;
                    Ok(vec![])
                });
            } else {
                let mode = str_field(body, "mode", 10)?.filter(|m| !m.is_empty()).unwrap_or_else(|| "in".into());
                if !MODES.contains(&mode.as_str()) {
                    return api(400, "mode must be in or out");
                }
                if mode == "out" && kind != "txn" {
                    return api(400, "only a single charge can be left out");
                }
                r = member_ref(&hub.hub, &d0, &kind, &r)?;
                if have(&kind, &r).is_some_and(|c| c.at("mode").as_str() == Some(mode.as_str())) {
                    return api(409, if mode == "out" { "already left out of this folder" } else { "already in this folder" });
                }
                member_mode = Some(json!(mode));
                let (k, rr) = (kind.clone(), r.clone());
                apply = Box::new(move |hub| {
                    hub.hub.execute(
                        "INSERT INTO folder_members(folder_id, kind, ref, mode, created_at, created_by) VALUES(?,?,?,?,?,?) \
                         ON CONFLICT(folder_id, kind, ref) DO UPDATE SET mode=excluded.mode, created_at=excluded.created_at, \
                         created_by=excluded.created_by",
                        params![id, k, rr, mode, st, "user"],
                    )?;
                    Ok(vec![])
                });
            }
            touch = vec![key("folder_members", id)];
            payload.insert("kind".into(), json!(kind));
            payload.insert("ref".into(), json!(r));
            payload.insert("mode".into(), member_mode.clone().unwrap_or(Value::Null));
            payload.insert("member".into(), member_label(&d0, &kind, &r));
        }
        slug = s;
    }

    let (fb_id, summary, imp, n, cents, months, folder) = in_tx(hub, |hub| {
        let mut entries = snap(&hub.hub, &touch)?;
        let inserted = apply(hub)?;
        if action == "create" {
            fid = inserted.first().and_then(|k| k.1.as_i64());
        }
        entries.extend(inserted.into_iter().map(|(t, k)| json!({"table": t, "key": k, "rows": []})));
        hub.bump();
        let d1 = hub.data()?;
        let (m0, m1) = (membership(&d0, fid), membership(&d1, fid));
        let mut moved: Vec<&Value> = Vec::new();
        for i in m0.symmetric_difference(&m1) {
            match member_row(&d1, i).or_else(|| member_row(&d0, i)) {
                Some(t) => moved.push(t),
                None => return crash("KeyError"),
            }
        }
        let charges: HashSet<_> = moved.iter().map(|t| super::bank_id(t)).collect();
        let mut cents = money_core::Cents::ZERO;
        for t in &moved {
            let a = money_core::Cents(t.i("amount_cents")).checked_abs().map_err(super::overflow)?;
            cents = cents.checked_add(a).map_err(super::overflow)?;
        }
        let cents = cents.0;
        let imp = impact(&d0, &d1, None)?;
        payload.insert("entered".into(), json!(m1.difference(&m0).count()));
        payload.insert("left".into(), json!(m0.difference(&m1).count()));
        payload.insert("after".into(), Value::Array(snap(&hub.hub, &super::keys_of(&entries))?));
        let n = charges.len() as i64;
        let what = format!("{n} charge{} ({})", plural(n), views::engine::fmt(cents));
        let label = fstr(payload.at("label"));
        let member = fstr(payload.at("member"));
        let summary = match action.as_str() {
            "create" => format!("Made the folder {label}"),
            "rename" => format!("Renamed {} to {}", fstr(payload.at("from")), fstr(payload.at("to"))),
            "archive" => format!("Archived {label}; Undo brings it back"),
            "reorder" => "Folders reordered".to_string(),
            "remove" => format!("Removed {member} from {label}") + &if n != 0 { format!(": {what} left it") } else { String::new() },
            _ if member_mode.as_ref().and_then(Value::as_str) == Some("out") => {
                format!("Left out of {label}: {member}") + &if n != 0 { format!(", {what}") } else { String::new() }
            }
            _ => format!("Added {member} to {label}: ") + &if n != 0 { what } else { "no charges yet".to_string() },
        };
        let folder = match fid.filter(|f| *f != 0) {
            Some(f) => match arr(d1.d.at("folders").at("folders")).iter().find(|x| x.at("id").as_i64() == Some(f)) {
                Some(x) => Some(x.clone()),
                None => return crash("StopIteration"),
            },
            None => None,
        };
        let target_id = folder.as_ref().map_or_else(|| slug.clone(), |f| fstr(f.at("slug")));
        let fb_id = insert_feedback(hub, access, (&stamp, "folder", &target_id, &action, payload, None, entries, n, cents, &summary))?;
        let months: BTreeSet<String> = moved.iter().map(|t| head(t.s("date"), 7).to_string()).collect();
        Ok((fb_id, summary, imp, n, cents, months, folder))
    })?;
    let c = checks(hub)?;
    let folder = folder.map_or(Value::Null, |f| {
        json!({"id": f.at("id"), "slug": f.at("slug"), "name": f.at("name"), "archived": f.is("archived_at")})
    });
    Ok(json!({"id": fb_id, "target": "folder", "action": action, "summary": summary, "check_key": null,
        "applied": {"transactions": n, "cents": cents, "months": months},
        "safe_delta_cents": imp.safe_delta, "spend_delta_cents": imp.spend_delta, "undo": true,
        "remaining_checks": c.at("count"), "progress": c.at("progress"), "folder": folder}))
}
