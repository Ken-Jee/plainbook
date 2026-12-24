use crate::db::rows;
use crate::dt::Dt;
use crate::catbars::{amount_for, credit_for};
use crate::engine::{self, daily_balances, fmt, is_spend, next_cents, parse, proj_fields, upcoming};
use crate::py::{truthy, Get};
use crate::py::fstr;
use crate::{err, Ctx, Fail, Q, Res, View};
use money_core::Day;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

fn arr<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.at(k).as_array().map(Vec::as_slice).unwrap_or(&[])
}

fn own<'a>(txns: &'a [Value], acct: &str) -> Vec<&'a Value> {
    txns.iter().filter(|t| t.s("account_id") == acct).collect()
}

fn cash_history(accounts: &[Value], txns: &[Value], as_of: Day, days: usize) -> Vec<Value> {
    let mut total = vec![0i64; days];
    let mut labels: Option<Vec<String>> = None;
    for a in accounts.iter().filter(|a| a.s("type") == "depository" && a.at("current_cents").as_i64().is_some()) {
        let hist = daily_balances(a.i("current_cents"), &own(txns, a.s("account_id")), as_of, days, false);
        for (i, h) in hist.iter().enumerate() {
            total[i] += h.1;
        }
        labels = Some(hist.into_iter().map(|h| h.0).collect());
    }
    labels.unwrap_or_default().into_iter().zip(total).map(|(d, c)| json!({"date": d, "cents": c})).collect()
}

pub(crate) fn net_worth_history(v: &View, current_total: &Value) -> Res {
    let raw = v.memo("home.net_worth_history", || {
        let (accounts, txns) = (arr(&v.d, "accounts"), arr(&v.d, "txns"));
        let days = 90;
        let mut total = vec![0i64; days];
        let mut labels: Option<Vec<String>> = None;
        for a in accounts.iter().filter(|a| matches!(a.s("type"), "depository" | "credit") && a.at("current_cents").as_i64().is_some()) {
            let credit = a.s("type") == "credit";
            let hist = daily_balances(a.i("current_cents"), &own(txns, a.s("account_id")), v.as_of, days, credit);
            for (i, h) in hist.iter().enumerate() {
                total[i] += if credit { -h.1 } else { h.1 };
            }
            labels = Some(hist.into_iter().map(|h| h.0).collect());
        }
        Ok::<_, Fail>(labels.unwrap_or_default().into_iter().zip(total).map(|(d, c)| json!({"date": d, "cents": c})).collect())
    })?;
    Ok(Value::Array(raw.as_array().into_iter().flatten().map(|x| {
        let current = x.s("date") == v.as_of.to_string();
        json!({"date": x.at("date"),
            "cents": if current { current_total.i("total_cents") } else { x.i("cents") },
            "provenance": if current { "linked_balances_and_manual_valuations" } else { "transaction_reconstruction" },
            "partial": !current,
            "excluded_account_ids": current_total.at("excluded_account_ids"),
            "complete": current && current_total.is("complete"),
            "exclusions": current_total.at("exclusions"),
            "excluded_account_types": if current { json!(["unclassified"]) } else { json!(["investment", "loan", "unclassified"]) }})
    }).collect()))
}

pub fn net_worth(accounts: &[Value], debts: &Value) -> Value {
    let manual: i64 = arr(debts, "rows").iter().filter(|d| {
        !accounts.iter().any(|a| matches!(a.s("type"), "credit" | "loan")
            && a.at("current_cents").as_i64().is_some()
            && !d.s("linked_account_id").is_empty() && a.s("account_id") == d.s("linked_account_id"))
    }).map(|d| d.i("balance_cents")).sum();
    engine::net_worth(accounts, manual)
}

#[cfg(test)]
mod manual_debt_tests {
    use super::*;
    #[test]
    fn explicit_identity_only_and_missing_links_still_count() {
        let accounts = vec![json!({"account_id":"loan1", "name":"Same", "type":"loan", "current_cents":200}),
            json!({"account_id":"cash", "type":"depository", "current_cents":1000})];
        let debts = json!({"rows":[
            {"name":"Same", "balance_cents":100},
            {"linked_account_id":"loan1", "balance_cents":200},
            {"linked_account_id":"missing", "balance_cents":50}]});
        assert_eq!(net_worth(&accounts, &debts).i("total_cents"), 650);
        assert_eq!(net_worth(&accounts, &json!({"rows":[]})).i("total_cents"), 800);
    }
}

#[test]
fn checking_balance_never_uses_savings() {
    let savings = json!({"account_id":"s","type":"depository","subtype":"savings","current_cents":200000});
    let checking = json!({"account_id":"c","type":"depository","subtype":"checking","current_cents":3000});
    for accounts in [vec![], vec![savings.clone()]] {
        let b = checking_balance(&accounts, &[]);
        assert_eq!(b["accounts"], json!([]));
        assert_eq!(b["complete"], false);
    }
    let euro = json!({"account_id":"e","type":"depository","subtype":"checking","current_cents":2000,"currency":"EUR"});
    let partial = checking_balance(&[checking.clone(), euro], &[]);
    assert_eq!(partial["available_cents"], 3000);
    assert_eq!(partial["complete"], false);
    assert_eq!(partial["excluded_account_ids"], json!(["e"]));
    let b = checking_balance(&[savings, checking], &[]);
    assert_eq!(b["available_cents"], 3000);
    assert_eq!(b["accounts"][0]["account_id"], "c");
}

fn checking_balance(accounts: &[Value], txns: &[Value]) -> Value {
    use rebuild::engine::{checking_accounts, has_dollar_balance};
    let mut checking = checking_accounts(accounts);
    let excluded: Vec<_> = checking.iter().filter(|a| !has_dollar_balance(a)).map(|a| a.at("account_id").clone()).collect();
    checking.retain(|a| has_dollar_balance(a));
    let ids: HashSet<&str> = checking.iter().map(|a| a.s("account_id")).collect();
    let mut pend: HashMap<&str, Vec<i64>> = HashMap::new();
    for t in txns {
        if t.is("pending") && ids.contains(t.s("account_id")) && t.get("currency").is_none_or(|c| c == "USD") {
            pend.entry(t.s("account_id")).or_default().push(t.i("amount_cents"));
        }
    }
    let rows: Vec<Value> = checking
        .iter()
        .map(|a| {
            let posted = a.i("current_cents");
            let avail = if a.at("available_cents").is_null() { Value::from(posted) } else { a.at("available_cents").clone() };
            let p = pend.get(a.s("account_id")).map(Vec::as_slice).unwrap_or(&[]);
            json!({"account_id": a.at("account_id"), "name": a.at("name"), "mask": a.at("mask"), "available_cents": avail,
                   "posted_cents": posted, "pending_cents": p.iter().sum::<i64>(), "pending_count": p.len()})
        })
        .collect();
    let sum = |k: &str| rows.iter().map(|r| r.i(k)).sum::<i64>();
    json!({"complete":!rows.is_empty() && excluded.is_empty(),"excluded_account_ids":excluded,"available_cents": sum("available_cents"), "posted_cents": sum("posted_cents"), "pending_cents": sum("pending_cents"),
        "pending_count": sum("pending_count"), "accounts": rows,
        "basis": "checking accounts: available is the bank's figure (what safe to spend starts from); posted is the current balance; \
pending is the charges (−) and deposits (+) the bank still lists as pending"})
}

fn cash_after(safe: &Value, day: &str) -> i64 {
    safe.i("available_cents") - arr(safe, "bills").iter().filter(|b| b.s("date") <= day).map(|b| b.i("amount_cents")).sum::<i64>()
}

const DUE: &[&str] = &["bill", "subscription", "debt_payment"];

fn bills_on(day: Day, v: &View) -> Res {
    let d = &v.d;
    let iso = day.iso();
    let mut occ: HashMap<String, &Value> = HashMap::new();
    for o in arr(&d["projection"], "occurrences") {
        if o.s("date") == iso && !o.is("late") && DUE.contains(&o.s("kind")) {
            occ.insert(crate::json::dumps(o.at("key")).into_iter().map(char::from).collect(), o);
        }
    }
    let key = |k: &Value| -> String { crate::json::dumps(k).into_iter().map(char::from).collect() };
    let listed = arr(&d["bills"], "bills");
    let active = |b: &Value| b.get("active").is_none_or(truthy);
    let on_list: HashMap<String, &Value> =
        listed.iter().filter(|b| b.is("matched") && b.is("series_key") && active(b)).map(|b| (key(b.at("series_key")), b)).collect();
    let mut items: Vec<Value> = Vec::new();
    for r in arr(d, "recurring") {
        let Some(o) = occ.get(&key(r.at("series_key"))) else { continue };
        if !(r.is("active") && DUE.contains(&r.s("kind")) && engine::counts_as_due(r)) {
            continue;
        }
        let lb = on_list.get(&key(r.at("series_key"))).copied();
        if credit_for(lb, day)? {
            continue;
        }
        let st = amount_for(lb, day)?;
        let occurrences = r.get("occurrences").map_or("?".to_string(), fstr);
        items.push(json!({"merchant": r.at("merchant"), "merchant_key": r.at("merchant_key"), "series_key": r.at("series_key"),
            "amount_cents": st.map_or_else(|| o.at("amount_cents").clone(), Value::from),
            "variable": r.is("variable") && st.is_none(), "estimate": false, "card": false, "statement": st.is_some(),
            "basis": if st.is_some() { "the biller's statement".to_string() } else { format!("typical of {occurrences} charges") }}));
    }
    for b in listed {
        let k = format!("\"bill:{}\"", fstr(b.at("id")));
        let Some(o) = occ.get(&k) else { continue };
        if !active(b) || b.is("matched") || b.text("paid_from") == "elsewhere" || credit_for(Some(b), day)? {
            continue;
        }
        let st = amount_for(Some(b), day)?;
        items.push(json!({"merchant": b.at("label"), "merchant_key": null, "bill_id": b.at("id"),
            "amount_cents": st.map_or_else(|| o.at("amount_cents").clone(), Value::from),
            "variable": b.is("variable") && st.is_none(), "estimate": st.is_none() && (!b.is("keyed") || b.is("estimate")),
            "card": b.text("paid_from") == "card", "statement": st.is_some(),
            "basis": if st.is_some() { "the biller's statement; not seen in the bank data yet" } else { "from your list; not seen in the bank data yet" }}));
    }
    let safe = &d["safe"];
    let ident = |x: &Value| -> Option<String> {
        if x.is("series_key") {
            Some(key(x.at("series_key")))
        } else if x.is("bill_id") {
            Some(key(x.at("bill_id")))
        } else {
            None
        }
    };
    let counted: HashMap<String, i64> = arr(safe, "bills")
        .iter()
        .filter_map(|x| ident(x).map(|k| (k, x.get("bill_cents").map_or_else(|| x.i("amount_cents"), crate::py::int))))
        .collect();
    let mut extra = 0;
    for x in items.iter().filter(|x| !x.is("card")) {
        let k = ident(x).unwrap_or_else(|| "null".into());
        match counted.get(&k) {
            None => extra += x.i("amount_cents"),
            Some(c) if x.is("statement") => extra += x.i("amount_cents") - c,
            _ => {}
        }
    }
    let total: i64 = items.iter().filter(|x| !x.is("card")).map(|x| x.i("amount_cents")).sum();
    let unknown = items.iter().filter(|x| x.at("amount_cents").is_null()).count();
    let complete = unknown == 0 && safe.at("complete") == &json!(true);
    let cash = if items.is_empty() || !complete { Value::Null } else { Value::from(cash_after(safe, &iso) - extra) };
    let estimate = items.iter().any(|x| x.is("estimate") || x.is("variable"));
    Ok(json!({"date": iso, "bills": items, "total_cents": if unknown == 0 { json!(total) } else { Value::Null }, "known_total_cents": total, "unknown_count": unknown, "complete": complete, "cash_after_cents": cash, "estimate": estimate,
        "basis": "available on checking, minus every bill expected up to that day (the safe-to-spend list), minus these"}))
}

fn spend_between(txns: &[Value], a: &str, b: &str) -> Value {
    let rows: Vec<&Value> = txns.iter().filter(|t| a <= t.s("date") && t.s("date") <= b && is_spend(t)).collect();
    json!({"from": a, "to": b, "spent_cents": rows.iter().map(|t| -t.i("amount_cents")).sum::<i64>(), "count": rows.len(),
        "basis": format!("posted and pending charges dated {a} to {b}, refunds netted, transfers and income excluded")})
}

pub(crate) fn unusual_charges(v: &View, since: &str) -> Vec<Value> {
    let d = &v.d;
    let txns = arr(d, "txns");
    let nodes = &d["ts"]["nodes"];
    let mut expected: HashMap<&str, i64> = HashMap::new();
    for r in arr(d, "recurring") {
        if DUE.contains(&r.s("kind")) {
            expected.insert(r.s("merchant_key"), r.i("typical_cents"));
        }
    }
    let window = v.as_of.add_days(-180).map(|x| x.iso()).unwrap_or_default();
    let mut by_merchant: HashMap<&str, Vec<&Value>> = HashMap::new();
    for x in txns {
        by_merchant.entry(x.s("merchant_key")).or_default().push(x);
    }
    let mut out = Vec::new();
    for t in txns {
        if t.s("date") < since || t.i("amount_cents") >= 0 || !is_spend(t) {
            continue;
        }
        let out_c = -t.i("amount_cents");
        let mut cat = t.at("category").clone();
        while cat.as_str().and_then(|c| nodes.get(c)).filter(|n| truthy(n)).map_or(0, |n| n.get("depth").map_or(0, crate::py::int)) > 1 {
            cat = nodes[cat.as_str().unwrap()]["parent_id"].clone();
        }
        let typ = cat.as_str().and_then(|c| nodes.get(c)).filter(|n| truthy(n)).map_or(Value::Null, |n| n.at("typical_cents").clone());
        let big = out_c >= 15000;
        let tf = typ.as_f64().unwrap_or(0.0);
        let share = truthy(&typ) && (out_c as f64) >= 0.5 * tf && out_c >= 5000;
        if !(big || share) {
            continue;
        }
        if let Some(usual) = expected.get(t.s("merchant_key"))
            && ((out_c - usual).abs() as f64) <= f64::max(1000.0, 0.2 * *usual as f64) {
                continue;
            }
        let prior = by_merchant[t.s("merchant_key")]
            .iter()
            .filter(|x| {
                x.at("transaction_id") != t.at("transaction_id") && window.as_str() <= x.s("date") && x.s("date") < t.s("date")
                    && (-x.i("amount_cents") as f64) >= 0.8 * out_c as f64
            })
            .count();
        if prior >= 3 {
            continue;
        }
        let event = if t.is("pending_transaction_id") { t.at("pending_transaction_id") } else { t.at("transaction_id") };
        out.push(json!({"id": t.at("transaction_id"), "event_id": event, "merchant": t.at("merchant"), "merchant_key": t.at("merchant_key"),
            "amount_cents": t.at("amount_cents"), "date": t.at("date"), "pending": t.is("pending"), "category": cat,
            "confirmed": t.is("confirmed"), "typical_cents": typ, "why": if share && !big { "share" } else { "big" }}));
    }
    out.sort_by(|a, b| (b.s("date"), -b.i("amount_cents")).cmp(&(a.s("date"), -a.i("amount_cents"))));
    out
}

fn changed(v: &View, since: Option<&str>) -> Res {
    let Some(since) = since else {
        return Ok(json!({"since": null, "new_count": 0, "new_cents": 0, "posted_bills": [], "unusual": []}));
    };
    if Dt::parse(&since.replace('Z', "+00:00")).is_none() {
        return Err(err(400, "bad since"));
    }
    let d = &v.d;
    let txns = arr(d, "txns");
    let fresh: Vec<&Value> = txns.iter().filter(|t| t.text("updated_at") > since).collect();
    let spend: Vec<&Value> = fresh.iter().copied().filter(|t| is_spend(t)).collect();
    let series: HashSet<&str> = arr(d, "recurring").iter().filter(|r| DUE.contains(&r.s("kind"))).map(|r| r.s("merchant_key")).collect();
    let posted: Vec<Value> = spend
        .iter()
        .filter(|t| series.contains(t.s("merchant_key")) && !t.is("pending"))
        .take(5)
        .map(|t| json!({"merchant": t.at("merchant"), "merchant_key": t.at("merchant_key"), "amount_cents": t.at("amount_cents"), "date": t.at("date")}))
        .collect();
    let ids: HashSet<&str> = spend.iter().map(|t| t.s("transaction_id")).collect();
    let from = v.as_of.add_days(-60).map(|x| x.iso()).unwrap_or_default();
    let unusual: Vec<Value> = unusual_charges(v, &from)
        .into_iter()
        .filter(|u| ids.contains(u.s("id")))
        .take(3)
        .map(|u| json!({"merchant": u.at("merchant"), "amount_cents": u.at("amount_cents"), "date": u.at("date"), "id": u.at("id"), "why": u.at("why")}))
        .collect();
    let new: HashSet<&str> = fresh.iter().map(|t| if t.is("split_of") { t.s("split_of") } else { t.s("transaction_id") }).collect();
    Ok(json!({"since": since, "new_count": new.len(), "new_cents": spend.iter().map(|t| t.i("amount_cents")).sum::<i64>(),
        "posted_bills": posted, "unusual": unusual}))
}

fn action(ctx: &Ctx, v: &View, checks: &Value, _cred: &Value) -> Result<Value, Fail> {
    let n = crate::recurring::suggested(ctx, &v.tax)?.len();
    if n > 0 {
        return Ok(json!({"kind": "subs", "text": format!("{n} subscription{} to confirm", if n > 1 { "s" } else { "" }),
            "link": "#/bills?view=subs", "count": n}));
    }
    let c = checks.i("count");
    if c != 0 {
        return Ok(json!({"kind": "checks", "text": format!("{c} thing{} to confirm", if c > 1 { "s" } else { "" }), "link": "#/checks"}));
    }
    let safe = &v.d["safe"];
    let soon = arr(safe, "bills").iter().find(|b| (0..=2).contains(&parse(b.s("date")).days_since(v.as_of)));
    if let Some(b) = soon.filter(|_| safe.at("complete") == &json!(true)) {
        let when = ["today", "tomorrow", "in 2 days"][parse(b.s("date")).days_since(v.as_of) as usize];
        let after = cash_after(safe, b.s("date"));
        let est = if b.is("estimate") { " (estimate)" } else { "" };
        let link = if b.is("series_key") {
            format!("#/merchant?key={}", b.s("series_key").rsplit_once('|').map_or(b.s("series_key"), |x| x.0))
        } else {
            "#/bills".into()
        };
        return Ok(json!({"kind": "bill", "text": format!("{} ({}) comes out {when}; cash after it is {}{est}", fstr(b.at("merchant")),
            fmt(b.i("amount_cents")), fmt(after)), "link": link}));
    }
    Ok(Value::Null)
}

pub fn home(ctx: &Ctx, q: &Q) -> Res {
    let v = ctx.view()?;
    let d = &v.d;
    let as_of = v.as_of;
    let (accounts, txns, rec) = (arr(d, "accounts"), arr(d, "txns"), arr(d, "recurring"));
    let sts = &d["safe"];
    let nw = crate::valuation::current(ctx)?["net_worth"].clone();
    let cash_hist = v.memo("home.cash_history", || Ok::<_, Fail>(Value::Array(cash_history(accounts, txns, as_of, 90))))?;
    let month = as_of.month();
    let budgets = rows(ctx.hub, "SELECT * FROM budget_versions", [])?;
    let plan = if budgets.is_empty() { None } else { Some(crate::pages::plan_month(txns, &budgets, &month, &v.tax)).filter(|p| p.is("rows")) };
    let ins = v.memo("insights", || Ok::<_, Fail>(Value::Array(crate::insights::insights(&v))))?;
    let ins = ins.as_array().map(Vec::as_slice).unwrap_or(&[]);
    let checks = crate::checks::checks_value(ctx, &v)?;
    let changed = changed(&v, q.get("since"))?;
    let cred = Value::Null;
    let action = action(ctx, &v, &checks, &cred)?;
    let tot = &d["ts"]["totals"];
    let tomorrow = v.memo("home.tomorrow", || bills_on(as_of.add_days(1).map_err(|_| Fail::Crash("OverflowError"))?, &v))?;
    let monday = as_of.add_days(-(as_of.weekday() as i64)).map_err(|_| Fail::Crash("OverflowError"))?;
    let up: Vec<Value> = upcoming(rec)
        .into_iter()
        .take(4)
        .map(|r| {
            let mut m: Map<String, Value> = json!({"series_key": r.at("series_key"), "merchant": r.at("merchant"), "merchant_key": r.at("merchant_key"),
                "date": r.at("next_expected"), "amount_cents": next_cents(r, "typical_cents"), "kind": r.at("kind"), "variable": r.at("variable"),
                "late": r.at("late"), "status": r.at("status")})
            .as_object()
            .cloned()
            .unwrap();
            proj_fields(r, &mut m);
            Value::Object(m)
        })
        .collect();
    let failed: Vec<Value> = arr(&d["reconcile"], "checks").iter().filter(|c| !c.is("ok")).map(|c| c.at("label").clone()).collect();
    let pf = |k: &str| plan.as_ref().map_or(Value::Null, |p| p.at(k).clone());
    Ok(json!({
        "safe": sts,
        "balance": v.memo("home.balance", || Ok::<_, Fail>(checking_balance(accounts, txns)))?,
        "net_worth": nw,
        "cash_history": cash_hist,
        "net_worth_history": net_worth_history(&v, &nw)?,
        "daily": v.memo("home.daily", || Ok::<_, Fail>(crate::periods::daily_cumulative(&v)))?,
        "month": {"month": month, "day": as_of.ymd().2, "days": tot.at("days"), "spent_cents": tot.at("this_month_cents"),
                  "typical_cents": tot.at("typical_cents"), "projection_cents": tot.at("projection_cents"),
                  "planned_cents": pf("planned_cents"), "left_cents": pf("left_cents"), "has_plan": plan.is_some(), "basis": d["ts"]["basis"]},
        "upcoming": up,
        "payday": d["paydays"],
        "tomorrow": tomorrow,
        "week": v.memo("home.week", || Ok::<_, Fail>(spend_between(txns, &monday.iso(), &as_of.iso())))?,
        "insight": ins.first().cloned().unwrap_or(Value::Null),
        "insights": ins,
        "checks_count": checks.at("count"),
        "changed": changed,
        "action": action,
        "reconcile": {"ok": d["reconcile"]["ok"], "failed": failed},
        "meta": crate::status::meta(ctx)?,
    }))
}
