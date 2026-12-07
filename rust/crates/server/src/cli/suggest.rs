use super::args::Ns;
use super::py::{bind, dollars, repr_str};
use super::{Run, Stop, on, s};
use crate::hub::Hub;
use hub_store::hubdb::now;
use money_core::Day;
use rebuild::bills::{KEYED_CADENCES, KEYED_KINDS, nth};
use rebuild::py::arr;
use rusqlite::{Connection, params_from_iter};
use serde_json::{Map, Value, json};
use std::path::Path;
use views::py::{Get, fstr, truthy};

fn day10(s: &str) -> Result<Day, Stop> {
    let head: String = s.chars().take(10).collect();
    Day::parse_iso(&head).map_err(|_| Stop(format!("ValueError: {}", super::py::iso_error(&head))))
}

fn step(d: Day, cadence: &str) -> Result<Day, Stop> {
    Ok(nth(d, cadence, 1)?)
}

fn roll(mut d: Day, cadence: &str, as_of: Day) -> Result<Day, Stop> {
    let floor = as_of.add_days(-5).map_err(|_| Stop("OverflowError: date value out of range".into()))?;
    while d < floor {
        d = step(d, cadence)?;
    }
    Ok(d)
}

fn tokens(s: &str) -> Vec<String> {
    let low = s.to_lowercase();
    let mut out: Vec<String> = vec![];
    for w in low.split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit())) {
        if w.len() >= 3 && !out.iter().any(|x| x == w) {
            out.push(w.to_string());
        }
    }
    out
}

fn meet(a: &[String], b: &[String]) -> bool {
    a.iter().any(|x| b.contains(x))
}

fn median_int(vals: &[i64]) -> i64 {
    let mut v = vals.to_vec();
    v.sort();
    let n = v.len();
    if n % 2 == 1 { v[n / 2] } else { ((v[n / 2 - 1] as i128 + v[n / 2] as i128) / 2) as i64 }
}

fn median_f(vals: &[i64]) -> f64 {
    let mut v = vals.to_vec();
    v.sort();
    let n = v.len();
    if n % 2 == 1 { v[n / 2] as f64 } else { (v[n / 2 - 1] as f64 + v[n / 2] as f64) / 2.0 }
}

fn read_seed(path: Option<&str>) -> Result<Vec<Map<String, Value>>, Stop> {
    let Some(p) = path.filter(|p| !p.is_empty() && Path::new(p).is_file()) else { return Ok(vec![]) };
    let raw: Value = serde_json::from_str(&super::store::read_text(Path::new(p))?)
        .map_err(|e| Stop(format!("json.decoder.JSONDecodeError: {e}")))?;
    let list = match raw {
        Value::Object(mut m) => m.shift_remove("subscriptions").unwrap_or(Value::Null),
        other => other,
    };
    Ok(match list {
        Value::Array(xs) => xs.into_iter().filter_map(|s| match s {
            Value::Object(m) => Some(m),
            _ => None,
        }).collect(),
        v if !truthy(&v) => vec![],
        _ => return Err(Stop("TypeError: object is not iterable".into())),
    })
}

fn seed_int(v: &Value) -> Result<i64, Stop> {
    match v {
        Value::Number(n) => Ok(n.as_i64().unwrap_or_else(|| n.as_f64().unwrap_or(0.0).trunc() as i64)),
        Value::Bool(b) => Ok(*b as i64),
        Value::String(s) => crate::writes::py_int(s)
            .map(|n| n as i64)
            .ok_or_else(|| Stop(format!("ValueError: invalid literal for int() with base 10: {}", repr_str(s)))),
        _ => Err(Stop("TypeError: int() argument must be a string, a bytes-like object or a real number".into())),
    }
}

fn str_list(v: &Value) -> Vec<String> {
    arr(v).iter().map(fstr).collect()
}

struct Plan {
    row: Map<String, Value>,
}

fn suggest(
    txns: &[Value],
    recurring: &[Value],
    tax: &views::tax::Taxonomy,
    as_of: Day,
    seeds: &[Map<String, Value>],
    listed: &[String],
) -> Result<Vec<Map<String, Value>>, Stop> {
    let live = |r: &Value| r.is("active") && matches!(r.s("kind"), "subscription" | "bill");
    let mut groups: Vec<String> = vec![];
    for r in recurring {
        let key = fstr(r.at("merchant_key"));
        if live(r) && r.s("category").starts_with("subscriptions.tech") && !groups.contains(&key) {
            groups.push(key);
        }
    }
    let mut out: indexmap::IndexMap<String, Plan> = indexmap::IndexMap::new();
    for key in &groups {
        let mut rows: Vec<&Value> = txns.iter().filter(|t| t.s("merchant_key") == key && t.i("amount_cents") < 0).collect();
        rows.sort_by(|a, b| a.s("date").cmp(b.s("date")));
        if rows.is_empty() {
            continue;
        }
        let mut days: Vec<Day> = rows.iter().map(|t| day10(t.s("date"))).collect::<Result<_, _>>()?;
        days.sort();
        days.dedup();
        let series = recurring.iter().find(|r| r.s("merchant_key") == key && live(r));
        let last = *days.last().expect("non-empty");
        let recent = as_of.days_since(last) <= 45;
        let tail = &days[days.len().saturating_sub(4)..];
        let gaps: Vec<i64> = tail.windows(2).map(|w| w[1].days_since(w[0])).collect();
        let monthlyish = !gaps.is_empty() && (24.0..=38.0).contains(&median_f(&gaps));
        if !recent || !(series.is_some() || (days.len() >= 2 && monthlyish)) {
            continue;
        }
        let last3: Vec<i64> = rows[rows.len().saturating_sub(3)..].iter().map(|t| -t.i("amount_cents")).collect();
        let (hi, lo) = (*last3.iter().max().expect("non-empty"), *last3.iter().min().expect("non-empty"));
        let moving = ((hi - lo) as f64) > f64::max(300.0, 0.15 * hi as f64);
        let mut amount = if moving { json!(median_int(&last3)) } else { json!(-rows[rows.len() - 1].i("amount_cents")) };
        if let Some(sr) = series.filter(|_| !moving) {
            amount = sr.at("typical_cents").clone();
        }
        let cadence = match series {
            Some(sr) if KEYED_CADENCES.contains(&sr.s("cadence")) => sr.s("cadence").to_string(),
            _ => "monthly".into(),
        };
        let nxt = roll(step(last, &cadence)?, &cadence, as_of)?;
        let latest = rows[rows.len() - 1];
        let cat = latest.s("category");
        let cat = if cat.is_empty() || !tax.has(cat) || !cat.starts_with("subscriptions") { "subscriptions.tech.software" } else { cat };
        let n = days.len();
        let basis = format!(
            "{n} charge{} since {}{}{}",
            if n != 1 { "s" } else { "" },
            &days[0].iso()[..7],
            if series.is_some() { ", detected as a plan" } else { "" },
            if moving { "; the amount moves, so this is the median of the last three" } else { "; the latest charge" },
        );
        if listed.contains(key) {
            continue;
        }
        let label = if latest.is("merchant") { latest.at("merchant").clone() } else { json!(key) };
        let row = json!({"label": label, "amount_cents": amount, "cadence": cadence, "next_date": nxt.iso(), "ends_on": null,
            "kind": "subscription", "tags": [], "category": cat, "match_key": key, "basis": basis, "price_source": null});
        out.insert(key.clone(), Plan { row: row.as_object().cloned().unwrap_or_default() });
    }
    for sd in seeds {
        if !sd.is("label") || !(sd.is("amount_cents") || sd.is("ask_amount")) {
            continue;
        }
        let label = fstr(sd.at("label"));
        let matched = str_list(sd.at("match"));
        let joined = matched.join(" ");
        let toks = tokens(if joined.is_empty() { &label } else { &joined });
        let mut hit: Option<String> =
            out.iter().find(|(k, v)| meet(&toks, &tokens(&format!("{} {k}", fstr(v.row.at("label")))))).map(|(k, _)| k.clone());
        if hit.is_none() && sd.is("match") {
            let mut newest: Vec<&Value> = txns.iter().collect();
            newest.sort_by(|a, b| b.s("date").cmp(a.s("date")));
            hit = newest
                .into_iter()
                .find(|t| {
                    t.i("amount_cents") < 0
                        && meet(&toks, &tokens(&format!("{} {} {}", fstr(t.at("merchant")), if t.is("name") { fstr(t.at("name")) } else { String::new() }, fstr(t.at("merchant_key")))))
                })
                .map(|t| fstr(t.at("merchant_key")));
        }
        let empty = Map::new();
        let base = hit.as_ref().and_then(|h| out.get(h)).map_or(&empty, |p| &p.row);
        let cadence = match sd.at("cadence").as_str() {
            Some(c) if KEYED_CADENCES.contains(&c) => c.to_string(),
            _ => base.get("cadence").map_or("monthly".into(), fstr),
        };
        let mut nxt = if sd.is("next_date") { sd.at("next_date").clone() } else { base.get("next_date").cloned().unwrap_or(Value::Null) };
        if !truthy(&nxt)
            && let Some(h) = &hit {
                let last = txns.iter().filter(|t| t.s("merchant_key") == h && t.i("amount_cents") < 0).map(|t| t.s("date").chars().take(10).collect::<String>()).max();
                if let Some(last) = last {
                    nxt = json!(roll(step(day10(&last)?, &cadence)?, &cadence, as_of)?.iso());
                }
            }
        let cat = match sd.at("category").as_str() {
            Some(c) if tax.has(c) => json!(c),
            _ => match base.get("category") {
                Some(c) if truthy(c) => c.clone(),
                _ => json!("subscriptions.tech.ai"),
            },
        };
        let mut tags: Vec<String> = vec![];
        for t in str_list(sd.at("tags")).into_iter().chain(base.get("tags").map(str_list).unwrap_or_default()) {
            if !tags.contains(&t) {
                tags.push(t);
            }
        }
        let kind = match sd.at("kind").as_str() {
            Some(k) if KEYED_KINDS.contains(&k) => k.to_string(),
            _ => "subscription".into(),
        };
        let mut basis = "your word".to_string();
        if sd.is("said") {
            basis += &format!(" ({})", fstr(sd.at("said")));
        }
        if base.get("basis").is_some_and(truthy) {
            basis += &format!("; {}", fstr(&base["basis"]));
        }
        let amount = if sd.is("amount_cents") { json!(seed_int(sd.at("amount_cents"))?) } else { Value::Null };
        let row = json!({"label": sd.at("label"), "amount_cents": amount, "cadence": cadence, "next_date": nxt, "ends_on": sd.at("ends_on"),
            "kind": kind, "tags": tags, "category": cat, "match_key": hit, "basis": basis, "price_source": sd.at("price_source")});
        let key = hit.clone().unwrap_or_else(|| format!("seed:{}", label.to_lowercase()));
        out.insert(key, Plan { row: row.as_object().cloned().unwrap_or_default() });
    }
    let mut rows: Vec<Map<String, Value>> = out.into_values().map(|p| p.row).collect();
    rows.sort_by_key(|r| -(r.at("amount_cents").as_i64().unwrap_or(0) as i128));
    Ok(rows)
}

fn strings(conn: &Connection, sql: &str) -> Result<Vec<String>, Stop> {
    let mut st = conn.prepare(sql)?;
    let v = st.query_map([], |r| Ok(fstr(&views::db::value(r.get_ref(0)?))))?.collect::<Result<_, _>>()?;
    Ok(v)
}

fn due_day(v: &Value) -> Result<Value, Stop> {
    if !truthy(v) {
        return Ok(Value::Null);
    }
    let s = fstr(v);
    let part: String = s.chars().skip(8).take(2).collect();
    views::unicode::int(&part)
        .map(Value::from)
        .ok_or_else(|| Stop(format!("ValueError: invalid literal for int() with base 10: {}", repr_str(&part))))
}

fn store_subs(conn: &Connection, rows: &[Map<String, Value>], stamp: &str) -> Result<Vec<(&'static str, usize)>, Stop> {
    let mut keys = strings(conn, "SELECT match_key FROM bills WHERE match_key IS NOT NULL")?;
    keys.extend(strings(conn, "SELECT series_key FROM bills WHERE series_key IS NOT NULL")?.into_iter().map(|k| match k.rsplit_once('|') {
        Some((a, _)) => a.to_string(),
        None => k,
    }));
    let mut labels: Vec<String> = strings(conn, "SELECT label FROM bills")?.iter().map(|l| views::unicode::strip(l).to_lowercase()).collect();
    let (mut added, mut skipped) = (0, 0);
    for r in rows {
        let label = fstr(r.at("label"));
        let low = views::unicode::strip(&label).to_lowercase();
        let mk = r.at("match_key");
        if (truthy(mk) && keys.contains(&fstr(mk))) || labels.contains(&low) {
            skipped += 1;
            continue;
        }
        let kind = if r.is("kind") { r.at("kind").clone() } else { json!("subscription") };
        let tags = str_list(r.at("tags")).join(",");
        let vals = [
            json!(label.chars().take(60).collect::<String>()),
            due_day(r.at("next_date"))?,
            r.at("amount_cents").clone(),
            json!(0),
            r.at("category").clone(),
            json!("suggested"),
            json!(stamp),
            json!(stamp),
            kind,
            r.at("cadence").clone(),
            r.at("next_date").clone(),
            r.at("ends_on").clone(),
            if tags.is_empty() { Value::Null } else { json!(tags) },
            json!("suggested"),
            mk.clone(),
            r.at("basis").clone(),
            r.at("price_source").clone(),
        ];
        let binds = vals.iter().map(bind).collect::<Result<Vec<_>, _>>()?;
        conn.execute(
            "INSERT INTO bills(label, due_day, amount_cents, variable, category, source, created_at, updated_at, kind, cadence, next_date, \
             ends_on, tags, state, match_key, basis, price_source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            params_from_iter(binds),
        )?;
        labels.push(low);
        if truthy(mk) {
            keys.push(fstr(mk));
        }
        added += 1;
    }
    Ok(vec![
        ("proposed", rows.len()),
        ("added", added),
        ("skipped", skipped),
        ("with_end_date", rows.iter().filter(|r| r.is("ends_on")).count()),
        ("live_priced", rows.iter().filter(|r| r.is("price_source")).count()),
    ])
}

fn private(f: Option<&str>) -> Option<String> {
    use std::os::unix::fs::PermissionsExt;
    let f = f.filter(|f| !f.is_empty())?;
    let meta = std::fs::metadata(f).ok()?;
    (meta.permissions().mode() & 0o077 != 0).then(|| f.to_string())
}

fn dry_run_line(rows: &[Map<String, Value>]) -> String {
    format!(
        "proposed={} with_end_date={} live_priced={}",
        rows.len(),
        rows.iter().filter(|r| r.is("ends_on")).count(),
        rows.iter().filter(|r| r.is("price_source")).count()
    )
}

fn counts_line(counts: &[(&str, usize)]) -> String {
    counts.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join(" ")
}

pub fn subs_suggest(hub: &mut Hub, a: &Ns) -> Run {
    if let Some(f) = private(s(a, "seed")) {
        println!("STOP: {f} must be 0600 (private data)");
        return Ok(1);
    }
    let v = hub.data()?;
    let d = &v.d;
    let mut listed: Vec<String> = vec![];
    for b in arr(&d["bills"]["bills"]) {
        if b.is("matched") && b.is("merchant_key") {
            listed.push(fstr(b.at("merchant_key")));
        }
    }
    let rows = suggest(arr(&d["txns"]), arr(&d["recurring"]), &v.tax, v.as_of, &read_seed(s(a, "seed"))?, &listed)?;
    if on(a, "dry_run") {
        println!("{}", dry_run_line(&rows));
        return Ok(0);
    }
    let counts = store_subs(&hub.hub, &rows, &now())?;
    hub.bump();
    println!("{}", counts_line(&counts));
    Ok(0)
}


fn norm(s: &str) -> String {
    s.to_lowercase().chars().filter(|c| c.is_ascii_lowercase() || c.is_ascii_digit()).collect()
}

struct Trial {
    label: String,
    amount: Value,
    cadence: String,
    next: Day,
    ends: Day,
    category: Value,
    key: Value,
    basis: String,
    converted: bool,
}

#[allow(clippy::too_many_arguments)]
fn trial_row(label: &str, amount: Value, cadence: &str, ends: Day, as_of: Day, basis: String, key: Value, cat: Value) -> Result<Trial, Stop> {
    Ok(Trial {
        label: label.chars().take(60).collect(),
        amount: if truthy(&amount) { amount } else { Value::Null },
        cadence: cadence.to_string(),
        next: roll(ends, cadence, as_of)?,
        ends,
        category: cat,
        key,
        basis,
        converted: ends <= as_of,
    })
}

fn from_series(txns: &[Value], recurring: &[Value], as_of: Day) -> Result<Vec<Trial>, Stop> {
    if txns.is_empty() {
        return Ok(vec![]);
    }
    let days: Vec<Day> = txns.iter().map(|t| day10(t.s("date"))).collect::<Result<_, _>>()?;
    let start = *days.iter().min().expect("non-empty");
    let mut out = vec![];
    for r in recurring {
        if !r.is("active") || r.s("kind") != "subscription" || !KEYED_CADENCES.contains(&r.s("cadence")) {
            continue;
        }
        let key = r.s("merchant_key");
        let first = day10(r.s("first_seen"))?;
        let mine: Vec<(&Value, Day)> = txns.iter().zip(&days).filter(|(t, d)| t.s("merchant_key") == key && **d < first).map(|(t, d)| (t, *d)).collect();
        let check: Vec<&(&Value, Day)> =
            mine.iter().filter(|(t, d)| (-100..=0).contains(&t.i("amount_cents")) && first.days_since(*d) <= 45).collect();
        let basis = if let Some((t, _)) = check.last() {
            format!("its first charge ({}) came after a ${} charge from the same merchant: a free trial's start", first.iso(),
                dollars(-t.i("amount_cents")))
        } else if mine.is_empty() && first.days_since(start) >= 56 && as_of.days_since(first) <= 200 {
            format!("{} charges since {} and none from this merchant in the {} days of bank history before, so it may have started as a free trial",
                fstr(r.at("occurrences")), &first.iso()[..7], first.days_since(start))
        } else {
            continue;
        };
        out.push(trial_row(r.s("merchant"), r.at("typical_cents").clone(), r.s("cadence"), first, as_of, basis, json!(key), r.at("category").clone())?);
    }
    Ok(out)
}

fn store_trials(conn: &Connection, rows: &[Trial], stamp: &str, tax: &views::tax::Taxonomy) -> Result<Vec<(&'static str, usize)>, Stop> {
    let (mut added, mut attached, mut skipped) = (0, 0, 0);
    for r in rows {
        let have = views::db::rows(conn, "SELECT id, label, state, trial_state, match_key FROM bills", [])?;
        let hit: Vec<&Map<String, Value>> = have
            .iter()
            .filter(|h| norm(h.s("label")) == norm(&r.label) || (truthy(&r.key) && h.at("match_key") == &r.key))
            .collect();
        let cat = match r.category.as_str() {
            Some(c) if c.starts_with("subscriptions") && tax.has(c) => c,
            _ => "subscriptions.other",
        };
        if let Some(h) = hit.first() {
            if hit.len() == 1 && h.s("state") == "suggested" && !h.is("trial_state") {
                conn.execute(
                    "UPDATE bills SET trial_state='suggested', trial_ends_on=?, basis=COALESCE(basis || '; ', '') || ?, updated_at=? WHERE id=?",
                    rusqlite::params![r.ends.iso(), r.basis, stamp, h.i("id")],
                )?;
                attached += 1;
            } else {
                skipped += 1;
            }
            continue;
        }
        let (_, _, day) = r.next.ymd();
        let vals = [
            json!(r.label), json!(day), r.amount.clone(), json!(0), json!(cat), json!("suggested"), json!(stamp), json!(stamp),
            json!("subscription"), json!(r.cadence), json!(r.next.iso()), json!("suggested"), r.key.clone(), json!(r.basis),
            json!("suggested"), json!(r.ends.iso()),
        ];
        let binds = vals.iter().map(bind).collect::<Result<Vec<_>, _>>()?;
        conn.execute(
            "INSERT INTO bills(label, due_day, amount_cents, variable, category, source, created_at, updated_at, kind, cadence, next_date, \
             state, match_key, basis, trial_state, trial_ends_on) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            params_from_iter(binds),
        )?;
        added += 1;
    }
    Ok(vec![
        ("proposed", rows.len()),
        ("added", added),
        ("attached", attached),
        ("skipped", skipped),
        ("converted", rows.iter().filter(|r| r.converted).count()),
        ("without_amount", rows.iter().filter(|r| !truthy(&r.amount)).count()),
    ])
}

pub fn trials_suggest(hub: &mut Hub, a: &Ns) -> Run {
    let v = hub.data()?;
    let rows = from_series(arr(&v.d["txns"]), arr(&v.d["recurring"]), v.as_of)?;
    if on(a, "dry_run") {
        println!("proposed={} converted={}", rows.len(), rows.iter().filter(|r| r.converted).count());
        return Ok(0);
    }
    let counts = store_trials(&hub.hub, &rows, &now(), &v.tax)?;
    hub.bump();
    println!("{}", counts_line(&counts));
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use views::tax::{Node, Taxonomy};

    fn node(id: &str, parent: Option<&str>) -> Node {
        Node { id: id.into(), parent_id: parent.map(Into::into), label: id.into(), role: None, sort: 0, archived: false, merged_into: None }
    }

    fn ok<T>(r: Result<T, Stop>) -> T {
        r.unwrap_or_else(|e| panic!("{}", e.0))
    }

    fn charge(day: &str, cents: i64) -> Value {
        json!({"transaction_id": day, "date": day, "merchant_key": "inkwell", "merchant": "Inkwell", "amount_cents": cents,
            "category": "subscriptions.tech.software"})
    }

    // The counts lines are the ones moneyhub_oss/cli.py prints for subs-suggest (dry run, then subsuggest.store's dict).
    #[test]
    fn subs_suggest_lines_match_the_python_reference() {
        let tax = Taxonomy::new(vec![
            node("subscriptions", None),
            node("subscriptions.tech", Some("subscriptions")),
            node("subscriptions.tech.software", Some("subscriptions.tech")),
        ]);
        let as_of = Day::parse_iso("2030-06-15").unwrap();
        let txns = vec![charge("2030-04-02", -900), charge("2030-05-02", -900), charge("2030-06-02", -900)];
        let recurring = vec![json!({"merchant_key": "inkwell", "merchant": "Inkwell", "active": true, "kind": "subscription",
            "category": "subscriptions.tech.software", "cadence": "monthly", "typical_cents": 900})];
        let rows = ok(suggest(&txns, &recurring, &tax, as_of, &[], &[]));
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].at("tags"), &json!([]));
        assert_eq!(rows[0].s("basis"), "3 charges since 2030-04, detected as a plan; the latest charge");
        assert_eq!(rows[0].s("next_date"), "2030-07-02");
        assert_eq!(dry_run_line(&rows), "proposed=1 with_end_date=0 live_priced=0");

        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE bills(id INTEGER PRIMARY KEY, label TEXT, due_day INTEGER, amount_cents INTEGER, variable INTEGER, category TEXT, \
             source TEXT, created_at TEXT, updated_at TEXT, kind TEXT, cadence TEXT, next_date TEXT, ends_on TEXT, tags TEXT, state TEXT, \
             match_key TEXT, series_key TEXT, basis TEXT, price_source TEXT)",
        )
        .unwrap();
        let first = ok(store_subs(&conn, &rows, "2030-06-15T00:00:00"));
        assert_eq!(counts_line(&first), "proposed=1 added=1 skipped=0 with_end_date=0 live_priced=0");
        let again = ok(store_subs(&conn, &rows, "2030-06-15T00:00:00"));
        assert_eq!(counts_line(&again), "proposed=1 added=0 skipped=1 with_end_date=0 live_priced=0");
    }
}
