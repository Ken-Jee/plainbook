use super::args::Ns;
use super::py::{dollars, dumps, repr_str};
use super::{Run, Stop, on, s};
use crate::hub::Hub;
use money_core::Day;
use rebuild::py::arr;
use serde_json::{Map, Value, json};
use views::folders::VIEWER;
use views::py::{Get, fstr, truthy};

const PERIOD_GRAMMAR: &str = "this-month | last-month | this-quarter | last-quarter | ytd | last-year | last-Nd (e.g. last-90d) | \
                              YYYY-MM | YYYY-Qn | YYYY-MM-DD:YYYY-MM-DD";

fn money(v: &Value) -> String {
    match v.as_i64() {
        Some(i) => dollars(i),
        None => format!("{:.2}", v.as_f64().unwrap_or(0.0) / 100.0),
    }
}

fn today_or_message() -> Result<Day, String> {
    match std::env::var("MONEYHUB_TODAY").ok().filter(|v| !v.is_empty()) {
        Some(v) => Day::parse_iso(&v).map_err(|_| super::py::iso_error(&v)),
        None => crate::hub::today(),
    }
}

fn year_zero(p: &str) -> bool {
    let c: Vec<char> = p.chars().collect();
    let dig = |x: char| views::unicode::digit(x);
    if c.len() != 7 || c[4] != '-' || !c[..4].iter().all(|x| dig(*x) == Some(0)) {
        return false;
    }
    match (c[5], c[6]) {
        ('q', q) => ('1'..='4').contains(&q),
        (a, b) => matches!((dig(a), dig(b)), (Some(x), Some(y)) if (1..=12).contains(&(x * 10 + y))),
    }
}

pub fn period(a: &Ns) -> Result<Result<(Day, Day), i32>, Stop> {
    let raw = s(a, "period").unwrap_or("");
    let res = today_or_message().and_then(|today| {
        rebuild::folders::parse_period(raw, today).map_err(|_| {
            let p = views::unicode::strip(raw).to_lowercase();
            if year_zero(&p) { "year must be in 1..9999, not 0".to_string() } else { format!("bad period {}; use {PERIOD_GRAMMAR}", repr_str(&p)) }
        })
    });
    match res {
        Ok(p) => Ok(Ok(p)),
        Err(msg) => {
            if on(a, "json") {
                println!("{}", dumps(&json!({"error": msg, "grammar": PERIOD_GRAMMAR})));
            } else {
                println!("{msg}");
            }
            Ok(Err(2))
        }
    }
}

fn resolve(name: &str, entries: &[(String, String)]) -> (Option<String>, Vec<String>) {
    use rebuild::folders::fold;
    let fname = fold(name);
    let tiers: [&dyn Fn(&str, &str) -> bool; 3] =
        [&|i, _| i == name, &|_, l| l == name, &|i, l| fold(l) == fname || fold(i) == fname];
    let dedupe = |xs: Vec<&String>| {
        let mut out: Vec<String> = vec![];
        for x in xs {
            if !out.contains(x) {
                out.push(x.clone());
            }
        }
        out
    };
    for tier in tiers {
        let hits = dedupe(entries.iter().filter(|(i, l)| tier(i, l)).map(|(i, _)| i).collect());
        if hits.len() == 1 {
            return (hits.into_iter().next(), vec![]);
        }
        if !hits.is_empty() {
            return (None, hits);
        }
    }
    let q = &fname;
    if q.is_empty() {
        return (None, vec![]);
    }
    let loose = entries
        .iter()
        .filter(|(i, l)| {
            let fl = fold(l);
            fl.contains(q.as_str()) || q.contains(fl.as_str()) || fold(i).contains(q.as_str())
        })
        .map(|(i, _)| i)
        .collect();
    (None, dedupe(loose))
}

fn visible(d: &Value, archived: bool) -> Vec<&Value> {
    arr(&d["folders"]["folders"])
        .iter()
        .filter(|f| {
            (f.at("owner_id").as_i64() == Some(VIEWER) || f.at("visibility").as_str() == Some("household"))
                && (archived || !f.is("archived_at"))
        })
        .collect()
}

fn whole_cents(t: &Value) -> i64 {
    match t.get("split_total_cents") {
        Some(x) => views::py::int(x),
        None => t.i("amount_cents"),
    }
}

fn series_spec(key: &str, series: &Value) -> (String, bool, Option<i64>) {
    let (mk, rest) = key.rsplit_once('|').unwrap_or(("", key));
    let (direction, band) = rest.split_once('@').unwrap_or((rest, ""));
    let typ = if band.is_empty() {
        None
    } else if series.is("band") {
        Some(series.i("typical_cents"))
    } else if band.chars().all(|c| views::unicode::digit(c).is_some()) {
        views::unicode::int(band).map(|n| n * 100)
    } else {
        None
    };
    (mk.to_string(), direction == "in", typ)
}

fn in_band(t: &Value, typ: Option<i64>) -> bool {
    match typ {
        None => true,
        Some(typ) => ((whole_cents(t).abs() - typ).abs() as f64) <= 0.12 * typ as f64 + 100.0,
    }
}

fn as_of_data(d: &Value) -> Value {
    let s = &d["sync"];
    if truthy(s.at("last_ok_at")) { s.at("last_ok_at").clone() } else { s.at("last_sync_at").clone() }
}

fn spend_report(v: &views::View, kind: &str, rf: Option<&str>, start: Day, end: Day) -> Result<Value, Stop> {
    let d = &v.d;
    let tax = &v.tax;
    let fd = &d["folders"];
    let (scope_rows, scope, what): (Vec<&Value>, Value, String) = match (kind, rf) {
        ("folder", Some(slug)) => {
            let f = visible(d, true)
                .into_iter()
                .filter(|f| f.s("slug") == slug)
                .min_by_key(|f| (f.at("owner_id").as_i64() != Some(VIEWER), f.i("id")))
                .ok_or_else(|| Stop("ApiError: no such folder".into()))?;
            let ids = arr(&fd["membership"][fstr(f.at("id"))]);
            let rows = ids.iter().map(|i| rebuild::folders::row(d, i.as_str().unwrap_or("")).ok_or_else(|| Stop("KeyError".into()))).collect::<Result<_, _>>()?;
            (rows, json!({"kind": "folder", "slug": f.at("slug"), "name": f.at("name")}), format!("folder {}", fstr(f.at("name"))))
        }
        ("category", Some(id)) => {
            let allowed = tax.descendants(id);
            let rows = arr(&d["txns"]).iter().filter(|t| allowed.iter().any(|a| t.at("category").as_str() == Some(a.as_str()))).collect();
            (rows, json!({"kind": "category", "id": id, "name": tax.label(id), "path": tax.path(id)}), format!("category {}", tax.path(id)))
        }
        _ => (arr(&d["txns"]).iter().collect(), json!({"kind": "all", "name": "Everything"}), "everything".into()),
    };
    let (lo, hi) = (start.iso(), end.iso());
    let day = |t: &Value| t.s("date").chars().take(10).collect::<String>();
    let mut rows: Vec<&Value> = scope_rows.iter().copied().filter(|t| lo <= day(t) && day(t) <= hi).collect();
    rows.sort_by(|a, b| a.s("date").cmp(b.s("date")).then_with(|| a.s("transaction_id").cmp(b.s("transaction_id"))));
    let counted: Vec<&Value> = rows.iter().copied().filter(|t| rebuild::engine::is_spend(t)).collect();
    let skipped: Vec<&Value> = rows.iter().copied().filter(|t| !rebuild::engine::is_spend(t)).collect();
    let mut by_month: indexmap::IndexMap<String, (i64, i64)> = indexmap::IndexMap::new();
    let mut m = lo[..7].to_string();
    while m.as_str() <= &hi[..7] {
        by_month.insert(m.clone(), (0, 0));
        m = rebuild::engine::next_month(&m)?;
    }
    let mut merchants: indexmap::IndexMap<String, (Value, i64, i64)> = indexmap::IndexMap::new();
    for t in &counted {
        let month: String = t.s("date").chars().take(7).collect();
        let e = by_month.get_mut(&month).ok_or_else(|| Stop(format!("KeyError: {}", repr_str(&month))))?;
        e.0 -= t.i("amount_cents");
        e.1 += 1;
        let mm = merchants.entry(fstr(t.at("merchant_key"))).or_insert((t.at("merchant").clone(), 0, 0));
        mm.1 -= t.i("amount_cents");
        mm.2 += 1;
    }
    let mut kinds: Map<String, Value> = Map::new();
    for t in &skipped {
        let r = rebuild::engine::role_of(t).to_string();
        let n = kinds.get(&r).and_then(Value::as_i64).unwrap_or(0) + 1;
        kinds.insert(r, n.into());
    }
    let mut burn = 0i64;
    for sr in arr(&d["recurring"]) {
        let counted_plan = sr.get("counted").is_none_or(truthy);
        if !(sr.is("active") && counted_plan && rebuild::bills::BILL_KINDS.contains(&sr.s("kind"))) {
            continue;
        }
        let (mk, inflow, typ) = series_spec(sr.s("series_key"), sr);
        if !inflow && scope_rows.iter().any(|t| t.s("merchant_key") == mk && whole_cents(t) < 0 && in_band(t, typ)) {
            burn += sr.i("yearly_cents");
        }
    }
    let mut top: Vec<(&String, &(Value, i64, i64))> = merchants.iter().collect();
    top.sort_by(|a, b| b.1.1.cmp(&a.1.1).then_with(|| views::py::cmp(&a.1.0, &b.1.0)));
    let by_merchant: Vec<Value> =
        top.iter().take(10).map(|(k, (l, c, n))| json!({"merchant_key": k, "label": l, "cents": c, "count": n})).collect();
    Ok(json!({
        "scope": scope, "from": lo, "to": hi, "spend_cents": counted.iter().map(|t| -t.i("amount_cents")).sum::<i64>(),
        "count": counted.len(),
        "by_month": by_month.iter().map(|(m, (c, n))| json!({"month": m, "cents": c, "count": n})).collect::<Vec<_>>(),
        "by_merchant": by_merchant,
        "recurring_monthly_cents": burn.div_euclid(12),
        "not_counted": {"count": skipped.len(), "cents": skipped.iter().map(|t| t.i("amount_cents")).sum::<i64>(), "kinds": kinds},
        "basis": format!("spend in {what} from {lo} to {hi}: posted and pending charges, refunds netted, transfers and income not counted, \
                          each charge once; recurring is each active plan's yearly cost ÷ 12"),
        "as_of": as_of_data(d), "today": d["as_of"], "reconcile_ok": d["reconcile"]["ok"],
        "transaction_ids": counted.iter().map(|t| t.at("transaction_id").clone()).collect::<Vec<_>>(),
    }))
}

pub fn folders_cmd(hub: &mut Hub, cmd: &str, a: &Ns, period: Option<(Day, Day)>) -> Run {
    let json_out = on(a, "json");
    if cmd == "folders" {
        let r = crate::writes::view_json(hub, "/api/folders", &[])?;
        if json_out {
            println!("{}", dumps(&r));
        } else {
            for f in arr(&r["folders"]) {
                println!("{}\t{}\t{}", fstr(f.at("slug")), fstr(f.at("name")), money(f.at("month_spend_cents")));
            }
        }
        return Ok(0);
    }
    let v = hub.data()?;
    let (hit, kind, info): (Option<String>, &str, Vec<Value>) = if let Some(name) = s(a, "folder") {
        let live = visible(&v.d, false);
        let entries: Vec<(String, String)> = live.iter().map(|f| (fstr(f.at("slug")), fstr(f.at("name")))).collect();
        let (hit, cands) = resolve(name, &entries);
        let info = live
            .iter()
            .filter(|f| cands.contains(&fstr(f.at("slug"))))
            .map(|f| json!({"slug": f.at("slug"), "name": f.at("name")}))
            .collect();
        (hit, "folder", info)
    } else if let Some(name) = s(a, "category") {
        let tax = &v.tax;
        let entries: Vec<(String, String)> =
            tax.walk(None).into_iter().filter(|n| tax.active(n)).map(|n| (n.clone(), tax.label(&n).to_string())).collect();
        let (hit, cands) = resolve(name, &entries);
        let info = cands.iter().map(|c| json!({"id": c, "label": tax.label(c), "path": tax.path(c)})).collect();
        (hit, "category", info)
    } else {
        (None, "all", vec![])
    };
    if kind != "all" && hit.is_none() {
        let msg = if info.is_empty() { "nothing matches" } else { "not one exact match; pick one of the candidates" };
        println!("{}", dumps(&json!({"candidates": info, "error": msg})));
        return Ok(3);
    }
    let Some((start, end)) = period else { return Ok(1) };
    let r = match spend_report(&v, kind, hit.as_deref(), start, end) {
        Ok(r) => r,
        Err(Stop(m)) if m.starts_with("ApiError: ") => {
            println!("{}", dumps(&json!({"error": &m["ApiError: ".len()..]})));
            return Ok(1);
        }
        Err(e) => return Err(e),
    };
    if json_out {
        println!("{}", dumps(&r));
    } else {
        println!("{} {}..{}: {} over {} charges ({})", fstr(&r["scope"]["name"]), fstr(&r["from"]), fstr(&r["to"]),
            money(&r["spend_cents"]), fstr(&r["count"]), fstr(&r["basis"]));
    }
    Ok(0)
}

pub fn subs_list(hub: &mut Hub, a: &Ns) -> Run {
    let v = hub.data()?;
    let keyed: Vec<&Value> = arr(&v.d["bills"]["bills"]).iter().filter(|b| b.is("keyed")).collect();
    let engine_rows = views::db::rows(&hub.hub,
        "SELECT * FROM bills WHERE active=1 AND (kind IS NOT NULL OR next_date IS NOT NULL OR cadence IS NOT NULL) ORDER BY state, amount_cents DESC", [])?;
    let mut out: Vec<Value> = vec![];
    for row in engine_rows {
        let r = Value::Object(row);
        let b = keyed.iter().rev().find(|b| b.at("id") == r.at("id")).copied().unwrap_or(&r);
        let next = if b.is("next_expected") { b.at("next_expected").clone() } else { r.at("next_date").clone() };
        out.push(json!({"id": r.at("id"), "label": r.at("label"), "state": r.at("state"), "kind": r.at("kind"),
            "amount_cents": r.at("amount_cents"), "cadence": rebuild::bills::cadence_of(&r), "next_expected": next,
            "last_charge": b.at("last_charge"), "ends_on": r.at("ends_on"), "ended": b.is("ended"), "tags": views::py::tags(r.at("tags")),
            "category": r.at("category"), "matched": b.is("matched")}));
    }
    if on(a, "json") {
        println!("{}", dumps(&Value::Array(out)));
    } else {
        let n = |st: &str| out.iter().filter(|r| r.at("state").as_str() == Some(st)).count();
        println!("keyed={} confirmed={} suggested={} declined={} ended={}", out.len(), n("confirmed"), n("suggested"), n("declined"),
            out.iter().filter(|r| r.is("ended")).count());
    }
    Ok(0)
}

pub fn reconcile(hub: &mut Hub) -> Run {
    let v = hub.data()?;
    let r = &v.d["reconcile"];
    for c in arr(&r["checks"]) {
        println!("{} {}: {}", if c.is("ok") { "PASS" } else { "FAIL" }, fstr(c.at("label")), fstr(c.at("detail")));
    }
    let ok = r.is("ok");
    println!("{} over {} transactions, {} accounts", if ok { "all checks pass" } else { "CHECKS FAILED" }, fstr(r.at("transactions")),
        fstr(r.at("accounts")));
    Ok(if ok { 0 } else { 1 })
}

fn group_counts(hub: &Hub, sql: &str) -> Result<Map<String, Value>, Stop> {
    let mut st = hub.hub.prepare(sql)?;
    let mut q = st.query([])?;
    let mut out = Map::new();
    while let Some(row) = q.next()? {
        out.insert(fstr(&views::db::value(row.get_ref(0)?)).replace("None", "null"), views::db::value(row.get_ref(1)?));
    }
    Ok(out)
}

pub fn receipts_reconcile(hub: &mut Hub) -> Run {
    let v = hub.data()?;
    let r = &v.d["reconcile"];
    let split_rows: i64 = hub.hub.query_row("SELECT count(*) FROM txn_splits WHERE source='receipt'", [], |x| x.get(0))?;
    let counts = json!({
        "receipts": group_counts(hub, "SELECT status, count(*) FROM receipts GROUP BY status")?,
        "links": group_counts(hub, "SELECT state, count(*) FROM receipt_links GROUP BY state")?,
        "receipt_split_rows": split_rows,
        "transactions": r["transactions"],
    });
    let checks: Vec<Value> = arr(&r["checks"]).iter().map(|c| json!({"id": c.at("id"), "ok": c.at("ok")})).collect();
    println!("{}", dumps(&json!({"ok": r["ok"], "checks": checks, "counts": counts})));
    Ok(if r.is("ok") { 0 } else { 1 })
}
