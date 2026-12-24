use crate::py::fstr;
use crate::db::{self, Row};
use crate::engine::{self, ENTRY_PREFIX};
use crate::py::{tags, truthy, Get, Obj};
use crate::tax::Taxonomy;
use crate::trials;
use crate::{Ctx, Fail, Res, View};
use money_core::Day;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::sync::atomic::Ordering;

const DUE_KINDS: &[&str] = &["bill", "subscription", "debt_payment"];

pub(crate) fn transaction_series<'a>(d: &'a Value, t: &Value) -> Option<&'a Value> {
    closest_series(arr(d, "recurring").iter().filter(|r| arr(d.at("recurring_members"), r.s("series_key")).iter()
        .any(|id| id == t.at("transaction_id") || id == t.at("split_of"))), t)
}

/// Of the series that hold this transaction, the one for its merchant and direction nearest its amount.
fn closest_series<'a>(holding: impl Iterator<Item = &'a Value>, t: &Value) -> Option<&'a Value> {
    let key = format!("{}|{}", t.s("merchant_key"), if crate::folders::whole_cents(t) > 0 { "in" } else { "out" });
    let prefix = format!("{key}@");
    holding.filter(|r| r.s("series_key") == key || r.s("series_key").starts_with(&prefix))
        .min_by_key(|r| ((crate::folders::whole_cents(t).abs() - r.i("typical_cents")).abs(), r.s("series_key")))
}

/// Each transaction id with the series that hold it.
fn series_by_transaction(d: &Value) -> HashMap<&str, Vec<&Value>> {
    let mut out: HashMap<&str, Vec<&Value>> = HashMap::new();
    for r in arr(d, "recurring") {
        for id in arr(d.at("recurring_members"), r.s("series_key")).iter().filter_map(Value::as_str) {
            out.entry(id).or_default().push(r);
        }
    }
    out
}

fn arr<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.at(k).as_array().map(Vec::as_slice).unwrap_or(&[])
}

pub fn series_row(v: &View, r: &Value) -> Value {
    if !v.recurring_annotated.load(Ordering::Relaxed) {
        return r.clone();
    }
    let names = engine::account_names(arr(&v.d, "accounts"));
    annotate(r, &names, &v.tax)
}

fn annotate(r: &Value, names: &HashMap<String, Value>, tax: &Taxonomy) -> Value {
    let mut o = r.as_object().cloned().unwrap_or_default();
    o.insert("account".into(), names.get(r.s("account_id")).cloned().unwrap_or(Value::Null));
    o.insert("path".into(), Value::from(tax.path(r.s("category"))));
    Value::Object(o)
}

fn trial_notes(rows: &[Row], today: Day) -> Vec<(Value, Value)> {
    rows.iter()
        .filter(|r| r.s("state") == "confirmed" && r.s("trial_state") == "confirmed")
        .filter_map(|r| {
            let v = trials::view(r, today);
            truthy(v.at("trial_ends_on")).then(|| {
                (r.at("id").clone(), json!({"note": v.at("note"), "trial_ends_on": v.at("trial_ends_on"),
                                            "trial_state": r.at("trial_state"), "phase": v.at("phase")}))
            })
        })
        .collect()
}

fn note_for(notes: &[(Value, Value)], id: &Value) -> Value {
    notes.iter().rev().find(|(k, _)| k == id).map(|(_, v)| v.clone()).unwrap_or(Value::Null)
}

fn keyed_views(v: &View, notes: &[(Value, Value)]) -> Vec<Value> {
    let d = &v.d;
    let end62 = v.as_of.add_days(62).expect("a date").iso();
    let mut occ: HashMap<&str, Vec<&Value>> = HashMap::new();
    for o in arr(d.at("projection"), "occurrences") {
        if o.s("date") <= end62.as_str() {
            occ.entry(o.s("key")).or_default().push(o.at("date"));
        }
    }
    let mut out = Vec::new();
    for b in arr(d.at("bills"), "bills") {
        if !b.is("keyed") || b.is("matched") || !b.get("active").is_none_or(truthy) {
            continue;
        }
        let cad = trials::cadence_of(b);
        let amt = if b.is("amount_cents") { b.i("amount_cents") } else { 0 };
        let mult = match cad {
            "weekly" => 52,
            "biweekly" => 26,
            "monthly" => 12,
            "quarterly" => 4,
            _ => 1,
        };
        let key = format!("bill:{}", fstr(b.at("id")));
        let dates: Vec<Value> = occ.get(key.as_str()).map(|x| x.iter().map(|d| (*d).clone()).collect()).unwrap_or_default();
        let cat = b.s("category");
        let path = if b.at("category").is_string() && v.tax.has(cat) { Value::from(v.tax.path(cat)) } else { Value::Null };
        let kind = if b.is("kind") { b.at("kind").clone() } else { Value::from("bill") };
        out.push(json!({"bill_id": b.at("id"), "merchant": b.at("label"), "label": b.at("label"), "kind": kind, "category": b.at("category"),
            "path": path, "cadence": cad, "typical_cents": b.at("amount_cents"), "yearly_cents": if b.at("amount_cents").is_null() { Value::Null } else { json!(amt * mult) },
            "next_expected": b.at("next_expected"), "late": b.is("late"), "last_charge": b.at("last_charge"), "ends_on": b.at("ends_on"),
            "ended": b.is("ended"), "cancel_intent": b.is("cancel_intent"), "tags": tags(b.at("tags")), "estimate": b.is("estimate"), "paid_from": b.at("paid_from"),
            "dates": dates, "keyed": true, "basis": b.at("basis"), "trial": note_for(notes, b.at("id")),
            "next_cents": b.at("next_cents"), "orig_date": b.at("next_orig_date"),
            "rules": if b.is("rules") { b.at("rules").clone() } else { json!([]) }}));
    }
    out
}

/// The subscriptions Bills adds up, found in the bank or added by hand: how many, their yearly cost, and how many have no amount.
/// A free trial counts once it ends.
pub(crate) fn counted_subs(v: &View) -> (usize, i64, usize) {
    let today = v.as_of.iso();
    let running: Vec<&Value> = arr(v.d.at("bills"), "bills")
        .iter()
        .filter(|b| b.s("trial_state") == "confirmed" && b.s("trial_ends_on") > today.as_str())
        .map(|b| b.at("id"))
        .collect();
    let keyed = keyed_views(v, &[]);
    let bank = arr(&v.d, "recurring")
        .iter()
        .filter(|r| engine::is_subscription(r) && r.is("active") && engine::counts_as_due(r) && !running.contains(&r.at("keyed_bill_id")));
    let added = keyed.iter().filter(|k| k.s("kind") == "subscription" && !k.is("ended") && !running.contains(&k.at("bill_id")));
    bank.chain(added).fold((0, 0, 0), |(n, yearly, unknown), r| {
        (n + 1, yearly + r.i("yearly_cents"), unknown + usize::from(r.at("yearly_cents").is_null()))
    })
}

pub fn suggested(ctx: &Ctx, tax: &Taxonomy) -> Result<Vec<Value>, Fail> {
    let today = ctx.today.iso();
    let rows = db::rows(ctx.hub, "SELECT * FROM bills WHERE state='suggested' AND active=1 ORDER BY amount_cents DESC, id", [])?;
    Ok(rows
        .iter()
        .map(|r| {
            let cat = r.s("category");
            let path = if r.at("category").is_string() && tax.has(cat) { Value::from(tax.path(cat)) } else { Value::Null };
            let trial = r.is("trial_state");
            let converted = trial && r.is("trial_ends_on") && r.at("trial_ends_on").as_str().is_some_and(|e| e <= today.as_str());
            json!({"id": r.at("id"), "label": r.at("label"), "kind": if r.is("kind") { r.at("kind").clone() } else { Value::from("subscription") },
                   "amount_cents": r.at("amount_cents"), "cadence": trials::cadence_of(r),
                   "next_date": r.at("next_date"), "ends_on": r.at("ends_on"), "tags": tags(r.at("tags")), "category": r.at("category"),
                   "path": path, "basis": r.at("basis"), "price_source": r.at("price_source"),
                   "trial": trial, "trial_ends_on": if trial { r.at("trial_ends_on").clone() } else { Value::Null },
                   "trial_converted": converted})
        })
        .collect())
}

fn obj(v: Value) -> Obj {
    match v {
        Value::Object(o) => o,
        _ => Map::new(),
    }
}

fn recurring_upcoming(v: &View, rec: &[Value], keyed: &[Value], manual: &[&Value], notes: &[(Value, Value)]) -> Result<Vec<Value>, Fail> {
    let mut out: Vec<Value> = Vec::new();
    for r in engine::upcoming(rec) {
        let mut o = obj(json!({"series_key": r.at("series_key"), "merchant": r.at("merchant"), "merchant_key": r.at("merchant_key"),
            "date": r.at("next_expected"), "amount_cents": engine::next_cents(r, "typical_cents"), "kind": r.at("kind"),
            "late": r.at("late"), "variable": r.at("variable"), "trial": note_for(notes, r.at("keyed_bill_id"))}));
        engine::proj_fields(r, &mut o);
        out.push(Value::Object(o));
    }
    for k in keyed {
        if !(k.is("next_expected") && !k.is("ended") && k.at("kind").as_str() != Some("income")) {
            continue;
        }
        let amount = if k.at("next_cents").is_null() { k.at("typical_cents") } else { k.at("next_cents") };
        let orig = if k.is("orig_date") { k.at("orig_date") } else { k.at("next_expected") };
        let est = k.is("estimate");
        out.push(json!({"series_key": null, "bill_id": k.at("bill_id"), "merchant": k.at("merchant"), "merchant_key": null,
            "date": k.at("next_expected"), "amount_cents": amount, "kind": k.at("kind"), "late": k.at("late"), "variable": false,
            "keyed": true, "estimate": k.at("estimate"), "basis": k.at("basis"), "trial": k.at("trial"),
            "key": format!("bill:{}", fstr(k.at("bill_id"))), "orig_date": orig,
            "rules": if k.is("rules") { k.at("rules").clone() } else { json!([]) },
            "uncertain": if est { json!(["estimate"]) } else { json!([]) }, "cadence": k.at("cadence")}));
    }
    for b in manual {
        let active = b.get("active").is_none_or(truthy);
        if b.is("keyed") || !b.is("due_day") || !active || (b.is("projected") && !b.is("next_expected")) {
            continue;
        }
        let date = if b.is("projected") {
            b.at("next_expected").clone()
        } else {
            Value::from(engine::next_due(crate::py::int(b.at("due_day")), v.as_of)?.iso())
        };
        let orig = if b.is("next_orig_date") { b.at("next_orig_date") } else { b.at("next_expected") };
        out.push(json!({"series_key": null, "bill_id": b.at("id"), "merchant": b.at("label"), "merchant_key": null, "date": date,
            "amount_cents": engine::next_cents(b, "amount_cents"), "kind": if b.is("kind") { b.at("kind").clone() } else { Value::from("bill") },
            "late": b.is("lapsed") && b.is("late"), "variable": false, "estimate": true, "lapsed": b.is("lapsed"),
            "basis": if b.is("lapsed") { b.at("basis").clone() } else { Value::from("from your list; not seen in the bank data yet") }, "trial": null, "key": format!("bill:{}", fstr(b.at("id"))),
            "orig_date": orig, "rules": if b.is("rules") { b.at("rules").clone() } else { json!([]) },
            "uncertain": ["estimate"], "cadence": "monthly"}));
    }
    out.sort_by(|a, b| a.s("date").cmp(b.s("date")));
    Ok(out)
}

fn recent_charges(series: &[Value], txns: &[Value], as_of: Day) -> Vec<Value> {
    let a = as_of.add_days(-7).expect("a date").iso();
    let today = as_of.iso();
    let mut by_key: HashMap<(Option<&str>, String), Vec<&Value>> = HashMap::new();
    for t in txns {
        if t.i("amount_cents") < 0 {
            let day: String = t.s("date").chars().take(10).collect();
            by_key.entry((t.at("merchant_key").as_str(), day)).or_default().push(t);
        }
    }
    let mut out = Vec::new();
    for x in series {
        let last: String = x.s("last_seen").chars().take(10).collect();
        if !x.at("kind").as_str().is_some_and(|k| DUE_KINDS.contains(&k)) || !x.is("active") || !(a <= last && last <= today) {
            continue;
        }
        let Some(hits) = by_key.get(&(x.at("merchant_key").as_str(), last.clone())) else { continue };
        let typ = if x.is("typical_cents") { x.i("typical_cents") } else { 0 };
        let mut best = hits[0];
        for t in &hits[1..] {
            if (-t.i("amount_cents") - typ).abs() < (-best.i("amount_cents") - typ).abs() {
                best = t;
            }
        }
        out.push(json!({"merchant": x.at("merchant"), "merchant_key": x.at("merchant_key"), "date": last,
                        "txn_id": best.at("transaction_id"), "amount_cents": -best.i("amount_cents")}));
    }
    out.sort_by(|p, q| q.s("date").cmp(p.s("date")));
    out
}

pub fn recurring(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let names = engine::account_names(arr(d, "accounts"));
    let rec: Vec<Value> = arr(d, "recurring").iter().map(|r| annotate(r, &names, &v.tax)).collect();
    v.recurring_annotated.store(true, Ordering::Relaxed);
    let subs: Vec<&Value> = rec.iter().filter(|r| engine::is_subscription(r) && r.is("active") && r.is("counted")).collect();
    let cancel: Vec<&&Value> = subs.iter().filter(|r| (r.s("status") == "cancel" || r.is("cancel_intent")) && !matches!(r.s("status"), "cancelled" | "notbill" | "dismiss")).collect();
    let listed = arr(d.at("bills"), "bills");
    let manual: Vec<&Value> = listed.iter().filter(|b| !b.is("matched")).collect();
    let rows = trials::trial_rows(ctx)?;
    let notes = trial_notes(&rows, ctx.today);
    let keyed = keyed_views(&v, &notes);
    let ksubs: Vec<&Value> = keyed.iter().filter(|k| k.s("kind") == "subscription" && !k.is("ended")).collect();
    let kcancel: Vec<_> = ksubs.iter().filter(|k| k.is("cancel_intent")).collect();
    let subs_y: i64 = subs.iter().map(|r| r.i("yearly_cents")).sum::<i64>() + ksubs.iter().map(|k| k.i("yearly_cents")).sum::<i64>();
    let bills_y: i64 = rec
        .iter()
        .filter(|r| matches!(r.s("kind"), "bill" | "debt_payment") && r.is("active") && r.is("counted"))
        .map(|r| r.i("yearly_cents"))
        .sum();
    let today = v.as_of.iso();
    let total = rebuild::bills::bills_total(
        &rec.iter().filter(|r| rebuild::bills::bank_bill(r)).collect::<Vec<_>>(),
        &listed.iter().filter(|b| rebuild::bills::added_bill(b, &today)).collect::<Vec<_>>(),
    );
    let unknown_subs = ksubs.iter().filter(|k| k.at("yearly_cents").is_null()).count();
    let unknown_bills = total.i("unknown_count") as usize;
    let upcoming = recurring_upcoming(&v, &rec, &keyed, &manual, &notes)?;
    let trial_notes: Map<String, Value> = notes.iter().map(|(k, x)| (fstr(k), x.clone())).collect();
    Ok(json!({
        "series": rec,
        "upcoming": upcoming,
        "recent_charges": recent_charges(arr(d, "recurring"), arr(d, "txns"), v.as_of),
        "trial_banner": trials::banner(&rows, ctx.today),
        "trial_notes": trial_notes,
        "bills": listed,
        "keyed": keyed,
        "suggested": suggested(ctx, &v.tax)?,
        "paydays": d.at("paydays"),
        "calendar": calendar(d, &db::rows(ctx.hub, "SELECT series_key FROM pay_series WHERE source='detected' AND active=0", [])?)?,
        "summary": {
            "subs_count": subs.len() + ksubs.len(), "unknown_subs_count": unknown_subs, "unknown_bills_count": unknown_bills,
            "unknown_cancel_count": kcancel.iter().filter(|k| k.at("yearly_cents").is_null()).count(), "unknown_manual_count": manual.iter().filter(|b| b.at("amount_cents").is_null()).count(), "complete": unknown_subs + unknown_bills == 0,
            "subs_monthly_cents": subs_y.div_euclid(12),
            "subs_yearly_cents": subs_y,
            "cancel_count": cancel.len() + kcancel.len(),
            "cancel_yearly_cents": cancel.iter().map(|r| r.i("yearly_cents")).sum::<i64>() + kcancel.iter().map(|r| r.i("yearly_cents")).sum::<i64>(),
            "bills_monthly_cents": bills_y.div_euclid(12),
            "bills_yearly_cents": bills_y,
            "listed": listed.len(), "matched": listed.iter().filter(|b| b.is("matched")).count(), "manual": manual.len(),
            "manual_monthly_cents": manual.iter().map(|b| if b.is("amount_cents") { b.i("amount_cents") } else { 0 }).sum::<i64>(),
            "unlisted": arr(d.at("bills"), "unlisted_series").len(),
            "bills_total": total,
        },
    }))
}

fn calendar(d: &Value, disabled_pay: &[Row]) -> Res {
    let projection = d.at("projection");
    let mut inactive_pay: HashSet<_> = arr(d.at("pay"), "series").iter().filter(|p| !p.is("active")).map(|p| p.s("key")).collect();
    let disabled_pay: HashSet<_> = disabled_pay.iter().map(|p| p.s("series_key")).collect();
    inactive_pay.extend(disabled_pay.iter().copied());
    let items: Vec<_> = arr(d, "txns").iter().filter(|t| !t.is("pending") && t.s("date") <= projection.s("as_of")).collect();
    let mut occurrences = Vec::new();
    let mut posted = HashSet::new();
    let holding = series_by_transaction(d);
    for t in crate::pages::merge_splits(&items) {
        // merge_splits gives a split its bank id back, so transaction_id alone finds the series.
        let Some(r) = holding.get(t.s("transaction_id")).and_then(|rs| closest_series(rs.iter().copied(), &t)) else { continue };
        if r.s("status") == "notbill" { continue; }
        if r.s("kind") == "income" && disabled_pay.contains(r.s("series_key")) { continue; }
        if !DUE_KINDS.contains(&r.s("kind")) && r.s("kind") != "income" { continue; }
        posted.insert((r.s("series_key").to_owned(), t.s("date").to_owned()));
        occurrences.push(json!({"key": r.at("series_key"), "date": t.at("date"), "label": r.at("merchant"),
            "amount_cents": t.i("amount_cents").abs(), "kind": if r.s("kind") == "income" { "pay" } else { r.s("kind") },
            "cadence": r.at("cadence"), "actual": true, "txn_id": t.at("transaction_id")}));
    }
    occurrences.extend(arr(projection, "occurrences").iter().filter(|r| !inactive_pay.contains(r.s("key")) && !posted.contains(&(r.s("key").to_owned(), r.s("date").to_owned()))).cloned());
    occurrences.sort_by(|a, b| a.s("date").cmp(b.s("date")).then_with(|| a.s("key").cmp(b.s("key"))));
    let mut days = std::collections::BTreeMap::<String, Vec<Value>>::new();
    for row in &occurrences {
        days.entry(row.s("date").to_owned()).or_default().push(row.clone());
    }
    let mut totals = Map::new();
    for (date, rows) in days {
        let total = |pay: bool| -> Result<Value, Fail> {
            let selected: Vec<_> = rows.iter().filter(|r| (r.s("kind") == "pay") == pay).collect();
            if selected.iter().any(|r| r.at("amount_cents").is_null()) { return Ok(Value::Null); }
            let cents = money_core::Cents::try_sum(selected.iter().map(|r| money_core::Cents(r.i("amount_cents"))))
                .map_err(|_| crate::err(400, "calendar total exceeds supported amount"))?;
            Ok(json!(cents.0))
        };
        totals.insert(date, json!({"charges_cents": total(false)?, "pay_cents": total(true)?, "count": rows.len()}));
    }
    let history_from = arr(d, "txns").iter().map(|t| t.s("date")).min();
    Ok(json!({"as_of": projection.at("as_of"), "history_from": history_from, "horizon": projection.at("horizon"),
        "occurrences": occurrences, "days": totals}))
}

pub fn subscriptions(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let (d, tax, as_of) = (&v.d, &v.tax, v.as_of);
    let names: HashMap<&str, &Value> = arr(d, "accounts")
        .iter()
        .map(|a| (a.s("account_id"), if a.is("subtype") { a.at("subtype") } else { a.at("type") }))
        .collect();
    let listed: HashSet<Option<&str>> =
        arr(d.at("bills"), "bills").iter().filter(|b| b.is("matched")).map(|b| b.at("series_key").as_str()).collect();
    let subs: Vec<&Value> = arr(d, "recurring").iter().filter(|r| engine::is_subscription(r)).collect();
    let rows = trials::trial_rows(ctx)?;
    let notes = trial_notes(&rows, ctx.today);
    let view = |r: &Value| -> Value {
        let pc = r.at("price_change");
        let price = if truthy(pc) {
            let (f, t) = (pc.at("from_cents"), pc.at("to_cents"));
            let pct = if truthy(f) {
                Value::from(crate::py::round_half_even(100.0 * (num(t) / num(f) - 1.0)))
            } else {
                Value::Null
            };
            json!({"from_cents": f, "to_cents": t, "pct": pct})
        } else {
            Value::Null
        };
        let sk = r.at("series_key");
        let on_list = listed.contains(&sk.as_str());
        let basis = format!("{} charges, {}; typical is their median{}", fstr(r.at("occurrences")), fstr(r.at("cadence")),
                            if r.is("band") { "; one plan of several from this merchant" } else { "" });
        let y = r.i("yearly_cents");
        json!({"series_key": sk, "merchant": r.at("merchant"), "merchant_key": r.at("merchant_key"), "category": r.at("category"),
            "path": tax.path(r.s("category")), "cadence": r.at("cadence"), "typical_cents": r.at("typical_cents"),
            "monthly_cents": y.div_euclid(12), "yearly_cents": r.at("yearly_cents"), "variable": r.at("variable"),
            "first_seen": r.at("first_seen"), "last_charge": r.at("last_seen"), "next_expected": r.at("next_expected"), "late": r.at("late"),
            "occurrences": r.at("occurrences"), "account": names.get(r.s("account_id")).copied().cloned().unwrap_or(Value::Null),
            "on_your_list": on_list, "price_change": price,
            "status": r.at("status"), "cancelled_at": r.at("cancelled_at"),
            "charged_after_cancel": r.get("charged_after_cancel").cloned().unwrap_or(Value::Bool(false)),
            "keyed": r.is("keyed_bill_id"), "tags": tags(r.at("tags")), "ends_on": r.at("ends_on"), "trial": note_for(&notes, r.at("keyed_bill_id")),
            "flags": [], "actions": ["keep", "cancel", "cancelled"], "basis": basis})
    };
    let mut active: Vec<Value> = subs.iter().filter(|r| r.is("active") && engine::counts_as_due(r)).map(|r| view(r)).collect();
    let cancelled: Vec<Value> =
        subs.iter().filter(|r| r.s("status") == "cancelled" && !r.is("charged_after_cancel")).map(|r| view(r)).collect();
    let cut = as_of.add_days(-200).expect("a date").iso();
    let stopped: Vec<Value> = subs
        .iter()
        .filter(|r| !r.is("active") && r.at("status").as_str() != Some("cancelled") && r.s("last_seen") >= cut.as_str())
        .map(|r| view(r))
        .collect();
    let push = |x: &mut Value, f: String| x["flags"].as_array_mut().expect("flags").push(Value::from(f));
    for x in active.iter_mut() {
        let first = Day::parse_iso(x.s("first_seen")).map_err(|_| Fail::Crash("ValueError"))?;
        let months = as_of.days_since(first) as f64 / 30.4;
        if x.i("monthly_cents") <= 3000 && months >= 6.0 && !x.is("on_your_list") && !x.is("status") {
            push(x, "forgotten?".into());
        }
        if x.is("charged_after_cancel") {
            push(x, "charged after you cancelled".into());
        }
        let pc = x.at("price_change");
        if truthy(pc) && num(pc.at("to_cents")) > num(pc.at("from_cents")) {
            push(x, "price went up".into());
        }
    }
    let mut by_cat: Vec<(String, Vec<usize>)> = Vec::new();
    for (i, x) in active.iter().enumerate() {
        let c = x.s("category").to_string();
        match by_cat.iter_mut().find(|(k, _)| *k == c) {
            Some((_, l)) => l.push(i),
            None => by_cat.push((c, vec![i])),
        }
    }
    let mut dups = Vec::new();
    for (cat, idx) in &by_cat {
        if idx.len() >= 2 && tax.depth(cat) >= 2 {
            for &i in idx {
                let others: Vec<String> = idx.iter().filter(|&&j| j != i).map(|&j| fstr(active[j].at("merchant"))).collect();
                push(&mut active[i], format!("overlaps {}", others.join(", ")));
            }
            dups.push(json!({"category": cat, "path": tax.path(cat),
                "series_keys": idx.iter().map(|&i| active[i].at("series_key").clone()).collect::<Vec<_>>(),
                "monthly_cents": idx.iter().map(|&i| active[i].i("monthly_cents")).sum::<i64>()}));
        }
    }
    active.sort_by_key(|x| -x.i("yearly_cents"));
    let keyed: Vec<Value> = keyed_views(&v, &notes).into_iter().filter(|k| k.s("kind") == "subscription").collect();
    let yearly: i64 = active.iter().map(|x| x.i("yearly_cents")).sum::<i64>()
        + keyed.iter().filter(|k| !k.is("ended")).map(|k| k.i("yearly_cents")).sum::<i64>();
    let has = |x: &Value, f: &str| x.at("flags").as_array().is_some_and(|a| a.iter().any(|g| g.as_str() == Some(f)));
    Ok(json!({"active": active, "keyed": keyed, "suggested_count": suggested(ctx, tax)?.len(),
        "trial_banner": trials::banner(&rows, ctx.today), "cancelled": cancelled, "stopped": stopped, "duplicates": dups,
        "forgotten": active.iter().filter(|x| has(x, "forgotten?")).map(|x| x.at("series_key").clone()).collect::<Vec<_>>(),
        "summary": {"count": active.len() + keyed.iter().filter(|k| !k.is("ended")).count(), "monthly_cents": yearly.div_euclid(12),
                    "yearly_cents": yearly, "unknown_count": keyed.iter().filter(|k| !k.is("ended") && k.at("yearly_cents").is_null()).count(), "complete": keyed.iter().all(|k| k.is("ended") || !k.at("yearly_cents").is_null()), "cancelled_count": cancelled.len(),
                    "cancelled_yearly_cents": cancelled.iter().map(|x| x.i("yearly_cents")).sum::<i64>(),
                    "stopped_count": stopped.len(), "price_up_count": active.iter().filter(|x| has(x, "price went up")).count()},
        "basis": "recurring charges found in the bank data with a steady cadence and amount, counted as subscriptions (a plan of \
                  $100+ a cycle counts as a bill instead); a merchant with several plans shows each plan; monthly = yearly ÷ 12, the \
                  same count and total as Bills › Subs; nothing here contacts anyone",
        "as_of": as_of.iso()}))
}

fn num(v: &Value) -> f64 {
    match v {
        Value::Number(n) => n.as_f64().unwrap_or(0.0),
        Value::Bool(b) => *b as i64 as f64,
        _ => 0.0,
    }
}

pub fn entries(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let (d, tax) = (&v.d, &v.tax);
    let matches = d.at("entry_match").as_object().cloned().unwrap_or_default();
    let mut out = Vec::new();
    for e in arr(d, "entries").iter().rev() {
        let id = fstr(e.at("id"));
        let cat = e.s("category");
        let label = if e.at("category").is_string() && tax.has(cat) { Value::from(tax.label(cat)) } else { Value::Null };
        let m = matches.get(&id);
        let tid = match m {
            Some(x) if truthy(x) => x.clone(),
            _ => Value::from(format!("{ENTRY_PREFIX}{id}")),
        };
        out.push(json!({"id": e.at("id"), "date": e.at("date"), "amount_cents": e.at("amount_cents"), "note": e.at("note"),
            "category": e.at("category"), "category_label": label, "suggested": e.at("cat_state").as_str() != Some("user"),
            "source": e.at("source"), "state": e.at("state"), "matched": m.is_some(), "transaction_id": tid}));
    }
    let matched = out.iter().filter(|e| e.is("matched")).count();
    let sugg = out.iter().filter(|e| e.is("suggested") && e.at("state").as_str() != Some("dismissed")).count();
    Ok(json!({"entries": out, "summary": {"count": out.len(), "matched": matched, "suggested": sugg},
        "basis": "money you told the app about; one the bank also shows (same amount, within days) is matched to it and counted once"}))
}

pub fn planner(ctx: &Ctx) -> Res {
    let v = ctx.view()?;
    let mut out = v.d.at("planner").as_object().cloned().unwrap_or_default();
    out.insert("sync".into(), v.d.at("sync").clone());
    let found = if v.d.at("planner").is("needs_pay") { pay_suggestions(&v.d, ctx.hub, true)? } else { Vec::new() };
    out.insert("pay_suggestion".into(), found.into_iter().next().unwrap_or(Value::Null));
    Ok(Value::Object(out))
}

fn crash(e: rebuild::Error) -> Fail {
    Fail::Crash(match e {
        rebuild::Error::Py(name) => name,
        rebuild::Error::Money(_) => "OverflowError",
        _ => "OperationalError",
    })
}

/// Recent deposits to tick the paychecks among, and the paycheck the ticked ones (`ids`) make. Twin of Hub.pay_picks.
pub fn pay_picks(ctx: &Ctx, q: &crate::Q) -> Res {
    let v = ctx.view()?;
    let ids: Vec<String> = q.get("ids").unwrap_or("").split(',').filter(|x| !x.is_empty()).take(200).map(String::from).collect();
    pick_paychecks(&v.d, &ids, q.get("cadence"))
}

pub fn pick_paychecks(d: &Value, ids: &[String], cadence: Option<&str>) -> Res {
    let as_of = money_core::Day::parse_iso(d.s("as_of")).map_err(|_| Fail::Crash("ValueError"))?;
    rebuild::paysuggest::picks(arr(d, "txns"), as_of, ids, cadence).map_err(crash)
}

/// Deposits that look like a paycheck, best first; `answered` also leaves out payers the user already said yes or no to.
pub fn pay_suggestions(d: &Value, hub: &rusqlite::Connection, answered: bool) -> Result<Vec<Value>, Fail> {
    let mut skip: std::collections::HashSet<String> = arr(d.at("pay"), "series").iter().map(|p| p.s("key").to_string()).collect();
    if answered {
        for r in db::rows(hub, "SELECT series_key FROM pay_series WHERE source='detected' AND series_key IS NOT NULL", [])? {
            skip.insert(r.s("series_key").to_string());
        }
    }
    let as_of = money_core::Day::parse_iso(d.s("as_of")).map_err(|_| Fail::Crash("ValueError"))?;
    rebuild::paysuggest::suggest(arr(d, "txns"), as_of, &skip).map_err(crash)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn calendar_finds_the_series_a_scan_finds() {
        let series = |key: &str, cents: i64, kind: &str| json!({"series_key": key, "typical_cents": cents, "kind": kind, "merchant": "Gym", "cadence": "monthly"});
        let txn = |id: &str, date: &str, cents: i64| json!({"transaction_id": id, "date": date, "amount_cents": cents, "merchant_key": "gym"});
        let mut half = txn("s#1", "2030-01-04", -600);
        half["split_of"] = json!("s");
        half["split_total_cents"] = json!(-1000);
        let mut rest = txn("s#2", "2030-01-04", -400);
        rest["split_of"] = json!("s");
        rest["split_total_cents"] = json!(-1000);
        let d = json!({
            "recurring": [series("gym|out@2500", 2500, "bill"), series("gym|out@1000", 1000, "bill"), series("gym|in", 1000, "income"), series("gymnast|out", 1000, "bill")],
            "recurring_members": {"gym|out@2500": ["a", "both", "b"], "gym|out@1000": ["c", "both", "s"], "gym|in": ["refund", "a"], "gymnast|out": ["a", "c"]},
            "txns": [txn("a", "2030-01-01", -2500), txn("both", "2030-01-02", -1100), txn("c", "2030-01-03", -1000), half, rest,
                     txn("refund", "2030-01-05", 1000), txn("loose", "2030-01-06", -1000)],
            "projection": {"as_of": "2030-01-31", "occurrences": []},
        });
        let calendar = calendar(&d, &[]).unwrap();
        let got: Vec<_> = arr(&calendar, "occurrences").iter().map(|o| (o.s("txn_id"), o.s("key"), o.i("amount_cents"))).collect();
        assert_eq!(got, [("a", "gym|out@2500", 2500), ("both", "gym|out@1000", 1100), ("c", "gym|out@1000", 1000), ("s", "gym|out@1000", 1000), ("refund", "gym|in", 1000)]);
        for t in arr(&d, "txns") {
            let scanned = transaction_series(&d, t).map(|r| r.s("series_key"));
            let id = if t.is("split_of") { t.s("split_of") } else { t.s("transaction_id") };
            assert_eq!(got.iter().find(|g| g.0 == id).map(|g| g.1), scanned, "{id}");
        }
    }
}
