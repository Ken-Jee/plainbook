use crate::Error;
use crate::bills::{BILL_KINDS, KEYED_CADENCES, on_or_absent, pyint, pystr, set, yearly_factor};
use crate::engine::{self, CadDays, Projection};
use crate::py::{self, Obj, Py, truthy};
use crate::tx::Tx;
use money_core::{Cents, Day};
use serde_json::{Value, json};
use foldhash::{HashMap, HashMapExt, HashSet};
use std::collections::BTreeMap;

pub const PAY_CADENCES: [&str; 5] = ["weekly", "biweekly", "semimonthly", "monthly", "dates"];
pub const PAY_FLOOR_CENTS: Cents = Cents(10000);
pub const DRIFT_SHARE: f64 = 0.10;
pub const DRIFT_MIN_CENTS: Cents = Cents(300);
pub const LOPSIDED_SHARE: f64 = 0.70;
pub const LOPSIDED_MIN_CENTS: Cents = Cents(10000);
pub const TIGHT_SHARE: f64 = 0.10;
pub const COLUMNS_MIN: i64 = 4;
pub const COLUMNS_MAX: i64 = 6;
pub const PAY_WINDOW_DAYS: i64 = 92;
pub const HORIZON_DAYS: i64 = 220;
pub const CARRY_SETTING: &str = "planner_carry";

fn in_list(v: &Value, list: &[&str]) -> bool {
    v.as_str().is_some_and(|s| list.contains(&s))
}

pub fn bill_series(recurring: &[Value], listed: &[Value], as_of: Day) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for r in recurring {
        if !in_list(r.at("kind"), &BILL_KINDS) || !r.t("active") || !engine::counts_as_due(r) || !r.t("next_expected") {
            continue;
        }
        let mut unsure = Vec::new();
        if r.t("variable") {
            unsure.push("variable");
        }
        if (if r.t("occurrences") { r.i("occurrences") } else { 0 }) < 3 {
            unsure.push("few charges");
        }
        let occ = r.get("occurrences").map_or("?".to_string(), pystr);
        out.push(json!({"key": r.at("series_key"), "label": r.at("merchant"), "kind": r.at("kind"), "cadence": r.at("cadence"),
            "next": r.at("next_expected"), "amount_cents": r.at("typical_cents"), "late": r.t("late"), "estimate": false,
            "uncertain": unsure, "category": r.at("category"), "checking": true, "source": "detected", "account_id": r.at("account_id"),
            "ends_on": r.at("ends_on"), "due_day": r.at("due_day"),
            "unpaid_since": r.at("unpaid_since"), "basis": format!("typical of {occ} charges")}));
    }
    for b in listed {
        let paid_elsewhere = matches!(b.s("paid_from"), "card" | "elsewhere");
        if b.t("keyed") && !b.t("matched") {
            if !on_or_absent(b, "active") || b.t("ended") || !b.t("next_expected") {
                continue;
            }
            let mut unsure = Vec::new();
            if b.t("estimate") {
                unsure.push("estimate");
            }
            if (if b.t("paid_cycles") { b.i("paid_cycles") } else { 0 }) < 3 {
                unsure.push("few charges");
            }
            // A charge up to a week before a due date paid that one.
            let since = if b.t("last_charge") { py::add_days(py::day_of(b.at("last_charge"))?, 8)?.iso() } else { String::new() };
            let day = if b.t("next_date") { json!(py::day_of(b.at("next_date"))?.ymd().2) } else { b.at("due_day").clone() };
            out.push(json!({"key": format!("bill:{}", pystr(b.at("id"))), "label": b.at("label"),
                "kind": if in_list(b.at("kind"), &BILL_KINDS) { b.at("kind").clone() } else { json!("bill") },
                "cadence": if in_list(b.at("cadence"), &KEYED_CADENCES) { b.at("cadence").clone() } else { json!("monthly") },
                "next": b.at("next_expected"), "amount_cents": b.at("amount_cents"), "late": b.t("late"),
                "estimate": b.t("estimate"), "uncertain": unsure, "category": b.at("category"), "checking": !paid_elsewhere,
                "source": "keyed", "due_day": day, "unpaid_since": since, "bill_id": b.at("id"), "ends_on": b.at("ends_on"),
                "basis": if b.t("basis") { b.at("basis").clone() } else { json!("your amount and dates") }}));
            continue;
        }
        if !on_or_absent(b, "active") || b.t("series_key") || b.t("keyed") || !b.t("due_day") {
            continue;
        }
        let by_link = !b.at("paid_by_link").is_null();
        if by_link && !b.t("next_expected") {
            continue;
        }
        let next = if by_link { b.at("next_expected").clone() } else { json!(engine::next_due(pyint(b.at("due_day"))?, as_of)?.iso()) };
        out.push(json!({"key": format!("bill:{}", pystr(b.at("id"))), "label": b.at("label"), "kind": "bill", "cadence": "monthly",
            "due_day": b.at("due_day"), "unpaid_since": "",
            "next": next, "amount_cents": b.at("amount_cents"), "late": false,
            "estimate": true, "uncertain": ["estimate"], "category": b.at("category"), "checking": !paid_elsewhere,
            "source": "listed", "bill_id": b.at("id"), "basis": "from your list; not seen in the bank data yet"}));
    }
    Ok(out)
}

/// Pay on two days of the month, or on one. feb_end also reads February's last working day, its 26th or 27th, as the month's end.
fn month_days(ds: &[Day], gaps: &[i64], feb_end: bool) -> Result<Option<(String, Vec<i64>)>, Error> {
    let mut days = Vec::with_capacity(ds.len());
    for &d in ds {
        let dom = d.ymd().2 as i64;
        let end = dom >= 28 || (feb_end && d == engine::prior_business_day(engine::on_day(d, 31)?)?);
        days.push(if end { 31 } else { dom });
    }
    days.sort();
    let mut clusters: Vec<Vec<i64>> = Vec::new();
    for d in days {
        match clusters.last_mut() {
            Some(c) if d - c[c.len() - 1] <= 3 => c.push(d),
            _ => clusters.push(vec![d]),
        }
    }
    if clusters.len() >= 2 {
        let last_c = &clusters[clusters.len() - 1];
        if clusters[0][0] + 31 - last_c[last_c.len() - 1] <= 3 && last_c[last_c.len() - 1] == 31 {
            let mut popped = clusters.pop().expect("cluster");
            popped.extend(clusters[0].iter().copied());
            clusters[0] = popped;
        }
    }
    if clusters.len() == 2 && gaps.iter().all(|g| (9..=21).contains(g)) {
        let nominal = |c: &Vec<i64>| -> i64 {
            let low = c.iter().filter(|&&x| x <= 3).count();
            let n31 = c.iter().filter(|&&x| x == 31).count();
            if low > 0 && n31 > 0 {
                return if low >= n31 { 1 } else { 31 };
            }
            *c.iter().max().expect("cluster")
        };
        let mut pair: Vec<i64> = clusters.iter().map(nominal).collect();
        pair.sort();
        return Ok(Some(("semimonthly".into(), pair)));
    }
    Ok((clusters.len() == 1 && gaps.iter().all(|g| (25..=35).contains(g))).then(|| ("monthly".into(), vec![])))
}

/// d is one of those days of the month, or the working day before it.
fn paid_on(d: Day, days: &[i64]) -> Result<bool, Error> {
    for m in [d, py::add_days(d, 4)?] {
        for &n in days {
            if d == engine::prior_business_day(engine::on_day(m, n)?)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

pub fn pay_cadence(dates: &[Day], detected: Option<&str>) -> Result<(String, Vec<i64>), Error> {
    let mut ds: Vec<Day> = dates.to_vec();
    ds.sort();
    ds.dedup();
    if ds.len() >= 3 {
        let gaps: Vec<i64> = ds.windows(2).map(|w| w[1].days_since(w[0])).collect();
        let found = match month_days(&ds, &gaps, false)? {
            None => month_days(&ds, &gaps, true)?,
            found => found,
        };
        if gaps.iter().all(|g| (g - 14).abs() <= 1) {
            // Every two weeks never walks off its 14 days: a holiday moves one payday by a day. The 15th and the last day do, slowly.
            let off: Vec<i64> = ds.iter().enumerate().map(|(i, d)| d.days_since(ds[0]) - 14 * i as i64).collect();
            let walk = off.iter().max().expect("off") - off.iter().min().expect("off");
            let mut two_days = found.is_some() && off[0] != off[off.len() - 1];
            for &d in &ds {
                two_days = two_days && paid_on(d, found.as_ref().map_or(&[], |f| &f.1))?;
            }
            if walk == 0 || walk == 1 && !two_days {
                return Ok(("biweekly".into(), vec![]));
            }
        }
        if gaps.iter().all(|g| (g - 7).abs() <= 1) {
            return Ok(("weekly".into(), vec![]));
        }
        if let Some(found) = found {
            return Ok(found);
        }
    }
    Ok((detected.filter(|d| PAY_CADENCES.contains(d)).unwrap_or("biweekly").to_string(), vec![]))
}

/// The next monthly payday, on its usual day of the month. When the last one was off that day the later date wins: bills stay held until then.
fn next_monthly(last: Day, day: i64, as_of: Day) -> Result<Option<Day>, Error> {
    let due = engine::due_near(last, day)?;
    let on = |anchor: Day, from: Day| engine::first_on_or_after(anchor, "monthly", &CadDays::Ints(vec![]), py::add_days(from, 1)?);
    let usual = on(engine::on_day(py::day10("2000-01-01")?, day)?, due.max(as_of))?;
    Ok(if last <= due && engine::lands(last, due) { usual } else { usual.max(on(last, last.max(as_of))?) })
}

pub(crate) fn cadence_text_ints(cad: &str, days: &[i64]) -> Result<String, Error> {
    if cad == "semimonthly" {
        if days.len() < 2 {
            return Err(Error::Py("IndexError"));
        }
        return Ok(format!("semimonthly:{},{}", days[0], days[1]));
    }
    Ok(cad.to_string())
}

fn prev_payday(anchor: Day, cad: &str, days: &CadDays, as_of: Day) -> Result<Option<Day>, Error> {
    let mut t = py::add_days(as_of, -40)?;
    let mut prev = None;
    let roll = engine::ROLL_BACK_CADENCES.contains(&cad);
    let limit = py::add_days(as_of, if roll { 2 } else { 0 })?;
    for _ in 0..12 {
        let Some(c) = engine::first_on_or_after(anchor, cad, days, t)? else { break };
        if c > limit {
            break;
        }
        let paid = if roll { engine::prior_business_day(c)? } else { c };
        if paid <= as_of && (c >= anchor || matches!(cad, "semimonthly" | "dates")) {
            prev = Some(paid);
        }
        t = py::add_days(c, 1)?;
    }
    Ok(prev)
}

pub const DEPOSIT_WORDS: [&str; 7] = ["deposit", "deposits", "dep", "dir", "direct", "ach", "ppd"];

/// A payer's name read like a merchant: the bank's "Deposit - BRAMBLE BRAMBLE DEPOSIT" reads "Bramble". Only the name made
/// from the bank's text is tidied; one the user typed (a rename or an edit) stays as typed. Mirrors planner.pay_label.
pub fn pay_label(label: &Value, t: Option<&Value>) -> Value {
    let (Some(l), Some(t)) = (label.as_str(), t) else { return label.clone() };
    if l.is_empty() || l != engine::clean_merchant(t.at("name").as_str(), t.at("merchant_name").as_str()) {
        return label.clone();
    }
    let mut words: Vec<&str> = Vec::new();
    for w in l.split(' ') {
        let lw = w.to_lowercase();
        if !DEPOSIT_WORDS.contains(&lw.as_str()) && words.last().is_none_or(|p| p.to_lowercase() != lw) {
            words.push(w);
        }
    }
    let small = |w: &str| engine::SMALL.contains(&w.to_lowercase().as_str());
    while words.first().is_some_and(|w| small(w)) {
        words.remove(0);
    }
    while words.last().is_some_and(|w| small(w)) {
        words.pop();
    }
    if words.is_empty() { label.clone() } else { Value::from(words.join(" ")) }
}

pub fn pay_series(recurring: &[Value], txns: &[Tx], rows: &[Value], hint: &Value, as_of: Day) -> Result<Value, Error> {
    let mut words: HashMap<&str, &Value> = HashMap::new();
    for r in rows {
        if r.s("source") == "detected" && r.t("series_key") && let Some(k) = r.at("series_key").as_str() {
            words.insert(k, r);
        }
    }
    let incomes: Vec<&Value> = recurring.iter().filter(|r| r.s("kind") == "income" && r.t("active") && r.t("next_expected")).collect();
    let floor: Vec<usize> = (0..incomes.len()).filter(|&i| incomes[i].c("typical_cents") >= PAY_FLOOR_CENTS).collect();
    let main = py::max_by(&floor, |&i| incomes[i].c("typical_cents")).copied();
    let mut deposits: HashMap<&str, Vec<&Tx>> = HashMap::new();
    let keys: HashSet<&str> = incomes.iter().map(|r| r.s("merchant_key")).collect();
    for t in txns {
        let k = t.merchant_key;
        if keys.contains(k) && t.amount > Cents::ZERO && !t.pending && t.split_of.is_none() {
            deposits.entry(k).or_default().push(t);
        }
    }
    for v in deposits.values_mut() {
        v.sort_by(|a, b| a.date.cmp(b.date));
    }
    let mut found: Vec<Value> = Vec::new();
    let next_day = |d: Day| py::add_days(d, 1);
    for (ri, r) in incomes.iter().enumerate() {
        let empty = Vec::new();
        let deps = deposits.get(r.s("merchant_key")).unwrap_or(&empty);
        let dates: Vec<Day> = deps.iter().map(|t| t.day()).collect::<Result<_, _>>()?;
        let detected = r.at("cadence").as_str();
        let (cad, days) = pay_cadence(&dates, detected)?;
        let word = r.at("series_key").as_str().and_then(|k| words.get(k).copied());
        let is_main = main == Some(ri);
        let on = match word {
            Some(w) => w.t("active"),
            None => is_main,
        };
        let last = match dates.last() {
            Some(&d) => d,
            None => py::day_of(r.at("last_seen"))?,
        };
        let day = if cad == "monthly" { engine::usual_day(&dates, &cad, true)? } else { None };
        let nxt = if cad == "semimonthly" {
            // A payday paid a few days early is still that payday, not one before the next.
            engine::first_on_or_after(last, &cad, &CadDays::Ints(days.clone()), next_day(py::add_days(last, 4)?.max(as_of))?)?
        } else if let Some(day) = day {
            next_monthly(last, day, as_of)?
        } else if matches!(cad.as_str(), "weekly" | "biweekly" | "monthly") {
            engine::first_on_or_after(last, &cad, &CadDays::Ints(vec![]), next_day(last.max(as_of))?)?
        } else {
            Some(py::day_of(r.at("next_expected"))?)
        };
        let nxt = nxt.ok_or(Error::Py("AttributeError"))?;
        let amts: Vec<Cents> = if deps.is_empty() {
            vec![r.c("typical_cents")]
        } else {
            deps[deps.len().saturating_sub(8)..].iter().map(|t| t.amount).collect()
        };
        let typical = Cents(py::median(amts.iter().map(|c| c.0))?.trunc());
        let approx = amts.len() < 2 || (amts[amts.len() - 1] - amts[amts.len() - 2]).0.abs() > 100;
        found.push(json!({"key": r.at("series_key"), "label": pay_label(r.at("merchant"), deps.last().map(|t| t.v)), "kind": "pay", "cadence": cadence_text_ints(&cad, &days)?,
            "next": nxt.iso(), "last": last.iso(), "amount_cents": typical, "approx": approx, "source": "detected", "active": on,
            "default": is_main, "due_day": day, "deposits": deps.len(), "pay_id": word.map_or(Value::Null, |w| w.at("id").clone()),
            "basis": format!("{} deposits, {}, last {}{}", deps.len(), cad, last.iso(), if approx { "; amounts vary, shown ≈" } else { "" })}));
    }
    for row in rows {
        if row.s("source") != "hand" {
            continue;
        }
        let cad = row.at("cadence");
        let text: Option<String> = match cad.as_str() {
            Some(c @ ("semimonthly" | "dates")) => {
                let raw = row.s("days");
                let days: Vec<&str> = raw.split(',').filter(|d| !d.is_empty()).collect();
                if c == "semimonthly" {
                    if days.len() < 2 {
                        return Err(Error::Py("IndexError"));
                    }
                    Some(format!("semimonthly:{},{}", days[0], days[1]))
                } else {
                    Some(format!("dates:{}", days.join(",")))
                }
            }
            Some(c) => Some(c.to_string()),
            None => None,
        };
        let Some(text) = text else { continue };
        let Some((pc, pd)) = engine::parse_cadence(&text) else { continue };
        let anchor = if row.t("anchor_date") { py::day_of(row.at("anchor_date"))? } else { as_of };
        let nxt = engine::first_on_or_after(anchor, &pc, &pd, anchor.max(next_day(as_of)?))?;
        let prev = prev_payday(anchor, &pc, &pd, as_of)?;
        found.push(json!({"key": format!("pay:{}", pystr(row.at("id"))), "label": row.at("label"), "kind": "pay", "cadence": text,
            "next": nxt.map(|d| d.iso()), "last": prev.map(|d| d.iso()), "amount_cents": row.at("amount_cents"), "approx": true,
            "source": "hand", "active": row.t("active"), "default": false, "due_day": anchor.ymd().2, "pay_id": row.at("id"),
            "basis": "your paycheck, entered by hand (≈ until two deposits match it)"}));
    }
    let mut active: Vec<Value> = found.iter().filter(|p| p.t("active") && p.t("next")).cloned().collect();
    let mut calendar = None;
    if active.is_empty() && truthy(hint) && hint.t("anchor") && in_list(hint.at("cadence"), &["weekly", "biweekly"]) {
        let a = py::day_of(hint.at("anchor"))?;
        let hc = hint.s("cadence");
        let empty = CadDays::Ints(vec![]);
        let nxt = engine::first_on_or_after(a, hc, &empty, next_day(as_of)?)?.ok_or(Error::Py("AttributeError"))?;
        let prev = prev_payday(a, hc, &empty, as_of)?;
        let c = json!({"key": "pay:calendar", "label": "Payday (your calendar)", "kind": "pay", "cadence": hc, "next": nxt.iso(),
            "last": prev.map(|p| p.iso()), "amount_cents": null, "approx": true, "source": "calendar", "active": true, "default": true,
            "pay_id": null, "basis": "from your calendar only (estimate)"});
        active = vec![c.clone()];
        calendar = Some(c);
    }
    let needs_pay = !active.iter().any(|p| p.at("source").as_str() != Some("calendar"));
    found.extend(calendar);
    Ok(json!({"series": found, "active": active, "needs_pay": needs_pay}))
}

pub fn paydays(proj: &Projection, pays: &[Value], as_of: Day) -> Result<Vec<Value>, Error> {
    let mut keys: HashMap<&str, &Value> = HashMap::new();
    for p in pays {
        keys.insert(p.s("key"), p);
    }
    let iso = as_of.iso();
    let mut by_day: BTreeMap<String, Value> = BTreeMap::new();
    for o in &proj.occurrences {
        let Some(p) = o.at("key").as_str().and_then(|k| keys.get(k)) else { continue };
        if o.s("date") <= iso.as_str() {
            continue;
        }
        let d = by_day.entry(o.s("date").to_string()).or_insert_with(|| {
            json!({"date": o.at("date"), "pay_cents": 0, "pay_known": true, "approx": false, "series": [], "rules": []})
        });
        let dd = py::obj_mut(d);
        if o.at("amount_cents").is_null() {
            set(dd, "pay_known", json!(false));
        } else {
            let v = py::add(dd.c("pay_cents"), Cents(pyint(o.at("amount_cents"))?))?;
            set(dd, "pay_cents", json!(v));
        }
        let approx = dd.t("approx") || p.t("approx") || o.t("estimate");
        set(dd, "approx", json!(approx));
        dd["series"].as_array_mut().expect("series").push(o.at("key").clone());
        if o.t("rules") {
            dd["rules"].as_array_mut().expect("rules").extend(py::arr(o.at("rules")).iter().cloned());
        }
    }
    Ok(by_day.into_values().collect())
}

pub fn column_count(days: &[Value], as_of: Day) -> Result<i64, Error> {
    let lim = py::add_days(as_of, PAY_WINDOW_DAYS)?.iso();
    let near = days.iter().filter(|d| d.s("date") <= lim.as_str()).count() as i64;
    Ok(0.max((days.len() as i64 - 1).min(COLUMNS_MIN.max(COLUMNS_MAX.min(near)))))
}

pub fn assign(proj: &mut Projection, days: &[Value], n: i64) -> Result<(), Error> {
    let n = n.max(0) as usize;
    let cols: Vec<String> = days.iter().take(n).map(|d| d.s("date").to_string()).collect();
    let end: Option<String> = days.get(n).map(|d| d.s("date").to_string());
    let last_le = |d: &str| cols.iter().enumerate().filter(|(_, c)| c.as_str() <= d).map(|(i, _)| i).max();
    let default = |d: &str| -> Option<usize> {
        if end.as_ref().is_some_and(|e| d >= e.as_str()) {
            return None;
        }
        if cols.is_empty() || d < cols[0].as_str() {
            return Some(0);
        }
        last_le(d).map(|i| i + 1)
    };
    for o in proj.occurrences.iter_mut() {
        if !in_list(o.at("kind"), &BILL_KINDS) {
            continue;
        }
        let mut idx = default(o.s("date"));
        let v = o.at("paycheck");
        if v.as_str() == Some("paid") {
            idx = Some(0);
        } else if truthy(v) {
            let vs = v.as_str().ok_or(Error::Py("AttributeError"))?;
            if py::str_isdigit(vs.trim_start_matches(['+', '-'])) && idx.is_some() {
                let k = idx.expect("idx") as i64 + py::int_str(vs)?;
                idx = Some(0.max((cols.len() as i64).min(k)) as usize);
            } else if let Ok(t) = py::day10(vs) {
                let target = t.iso();
                idx = Some(if cols.is_empty() || target < cols[0] { 0 } else { last_le(&target).map_or(0, |i| i + 1) });
            }
        }
        let col = match idx {
            None => Value::Null,
            Some(0) => json!("current"),
            Some(i) => json!(cols[i - 1]),
        };
        py::obj_mut(o).insert("column".into(), col);
    }
    Ok(())
}

fn row(o: &Value) -> Value {
    json!({"key": o.at("key"), "label": o.at("label"), "date": o.at("date"), "orig_date": o.at("orig_date"),
        "amount_cents": o.at("amount_cents"), "kind": o.at("kind"), "estimate": o.t("estimate"), "late": o.t("late"),
        "uncertain": if o.t("uncertain") { o.at("uncertain").clone() } else { json!([]) }, "paycheck": o.at("paycheck"),
        "paid_early": o.t("paid_early"), "rules": if o.t("rules") { o.at("rules").clone() } else { json!([]) },
        "category": o.at("category"), "source": o.at("source"), "bill_id": o.at("bill_id"), "cadence": o.at("cadence")})
}

fn state(start: Cents, left: Cents) -> &'static str {
    if left < Cents::ZERO {
        return "short";
    }
    if start > Cents::ZERO && (left.0 as f64) < TIGHT_SHARE * start.0 as f64 {
        return "tight";
    }
    "covered"
}

fn any_unsure(rows: &[Value]) -> bool {
    rows.iter().any(|r| r.t("estimate") || r.t("uncertain"))
}

fn forecast(proj: &Projection, days: &[Value], safe: &Value, n: usize, carry: bool) -> Result<(Value, Vec<Value>), Error> {
    let mut by_col: HashMap<&str, Vec<&Value>> = HashMap::new();
    for o in &proj.occurrences {
        if o.t("column") && in_list(o.at("kind"), &BILL_KINDS) && o.get("checking").is_none_or(truthy) {
            by_col.entry(o.s("column")).or_default().push(o);
        }
    }
    let rows_of = |k: &str| -> Vec<Value> { by_col.get(k).map(|v| v.iter().map(|o| row(o)).collect()).unwrap_or_default() };
    let cur_rows = if days.is_empty() {
        let counted: HashSet<(String, Option<&str>)> = py::arr(safe.at("bills"))
            .iter()
            .map(|b| (key_of(b), b.at("orig_date").as_str()))
            .collect();
        let cur = by_col.get("current").map(Vec::as_slice).unwrap_or_default();
        cur.iter().filter(|o| counted.contains(&(pystr(o.at("key")), o.at("orig_date").as_str()))).map(|o| row(o)).collect()
    } else {
        rows_of("current")
    };
    let avail = safe.c("available_cents");
    let safe_c = safe.c("known_safe_cents");
    let estimate = any_unsure(&cur_rows);
    let current = json!({"until": days.first().map_or(safe.at("until").clone(), |d| d.at("date").clone()), "now_cents": safe.at("available_cents"),
        "bills_cents": safe.at("bills_cents"), "safe_cents": safe.at("safe_cents"), "known_safe_cents": safe_c, "bills": cur_rows, "state": if safe.at("complete") == &json!(false) { "incomplete" } else { state(avail, safe_c) },
        "estimate": estimate, "complete": safe.at("complete"), "account_ids": safe.at("account_ids"), "excluded_account_ids": safe.at("excluded_account_ids"), "unknown_bills_count": safe.at("unknown_bills_count")});
    let mut cols = Vec::new();
    let mut prev_left = safe_c;
    let mut carry_known = safe.at("complete") != &json!(false);
    for (k, d) in days.iter().take(n).enumerate() {
        let rows = rows_of(d.s("date"));
        let bills = py::sum(rows.iter().map(|r| r.c("amount_cents")))?;
        let carry_in = if carry { prev_left } else { Cents::ZERO };
        let known = d.t("pay_known");
        let start = py::add(if known { d.c("pay_cents") } else { Cents::ZERO }, carry_in)?;
        let left = py::sub(start, bills)?;
        let unknown = rows.iter().filter(|r| r.at("amount_cents").is_null()).count();
        let complete = known && unknown == 0 && (!carry || carry_known);
        let estimate = d.t("approx") || !known || any_unsure(&rows);
        cols.push(json!({"payday": d.at("date"), "next_payday": days.get(k + 1).map_or(Value::Null, |x| x.at("date").clone()),
            "pay_cents": if known { d.at("pay_cents").clone() } else { Value::Null }, "pay_known": d.at("pay_known"),
            "carry_in_cents": carry_in, "start_cents": start, "bills_cents": bills, "known_left_cents": left, "left_cents": if complete { json!(left) } else { Value::Null }, "carry_complete": !carry || carry_known, "complete": complete, "unknown_bills_count": unknown, "state": if complete { state(start, left) } else { "incomplete" },
            "short_cents": if left < Cents::ZERO { py::neg(left)? } else { Cents::ZERO }, "bills": rows, "estimate": estimate,
            "pay_series": d.at("series"), "pay_rules": d.at("rules")}));
        prev_left = left;
        carry_known = complete;
    }
    Ok((current, cols))
}

fn suggestion(cols: &[Value]) -> Result<Value, Error> {
    if cols.iter().any(|c| c.at("complete") == &json!(false)) { return Ok(Value::Null); }
    for w in cols.windows(2) {
        let (a, b) = (&w[0], &w[1]);
        let (ab, bb) = (a.c("bills_cents"), b.c("bills_cents"));
        let total = py::add(ab, bb)?;
        if total < LOPSIDED_MIN_CENTS || bb.0 as f64 <= LOPSIDED_SHARE * total.0 as f64 {
            continue;
        }
        let mut rows: Vec<&Value> = py::arr(b.at("bills")).iter().collect();
        rows.sort_by_key(|r| -r.c("amount_cents"));
        for r in rows {
            if r.t("paycheck") {
                continue;
            }
            let x = r.c("amount_cents");
            if a.c("left_cents") - x < Cents::ZERO || (ab + x).max(bb - x) >= bb {
                continue;
            }
            let one = json!({"series_key": r.at("key"), "field": "paycheck", "scope": "one", "from_date": r.at("orig_date"), "value": a.at("payday")});
            let fwd = json!({"series_key": r.at("key"), "field": "paycheck", "scope": "forward", "from_date": r.at("orig_date"), "value": "-1"});
            return Ok(json!({"key": r.at("key"), "label": r.at("label"), "amount_cents": x, "date": r.at("date"), "from_payday": b.at("payday"),
                "to_payday": a.at("payday"), "rule_one": one, "rule_forward": fwd}));
        }
    }
    Ok(Value::Null)
}

#[derive(Clone, Debug)]
pub struct Charge<'a> {
    pub date: &'a str,
    pub amount: Cents,
    pub transaction_id: &'a Value,
}

pub fn last_charges<'a>(merged: &[Tx<'a>]) -> HashMap<&'a str, Vec<Charge<'a>>> {
    let mut out: HashMap<&str, Vec<Charge>> = HashMap::new();
    for t in merged {
        if t.amount < Cents::ZERO && !t.pending {
            out.entry(t.merchant_key).or_default().push(Charge {
                date: t.date,
                amount: t.amount,
                transaction_id: t.id_v,
            });
        }
    }
    for v in out.values_mut() {
        v.sort_by(|a, b| a.date.cmp(b.date));
    }
    out
}

pub fn drift(recurring: &[Value], proj: &Projection, charges: &HashMap<&str, Vec<Charge>>, as_of: Day) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for r in recurring {
        if !in_list(r.at("kind"), &BILL_KINDS) || !r.t("active") || r.t("variable") || !engine::counts_as_due(r) {
            continue;
        }
        let Some(s) = r.at("series_key").as_str().and_then(|k| proj.series.get(k)) else { continue };
        if s.forward_cents.is_null() {
            continue;
        }
        let empty = Vec::new();
        let all = charges.get(r.s("merchant_key")).unwrap_or(&empty);
        let banded: Vec<&Charge>;
        let rows: Vec<&Charge> = if r.t("band") {
            let typ = r.get("detected_typical_cents").map_or(r.c("typical_cents"), |v| Cents(py::int_of(v)));
            banded = all.iter().filter(|t| ((-t.amount - typ).0.abs() as f64) <= 0.12 * typ.0 as f64 + 100.0).collect();
            banded
        } else {
            all.iter().collect()
        };
        let Some(last) = rows.last() else { continue };
        let nominal = engine::CADENCES.iter().find(|(n, _, _)| *n == r.s("cadence")).map_or(35, |(_, d, t)| d + t);
        if as_of.days_since(py::day10(last.date)?) > nominal {
            continue;
        }
        let charged = py::neg(last.amount)?;
        let expected = Cents(pyint(&s.forward_cents)?);
        let diff = Cents((charged - expected).0.abs());
        if diff < DRIFT_MIN_CENTS || (diff.0 as f64) < DRIFT_SHARE * expected.0 as f64 {
            continue;
        }
        let frm = match s.next {
            Some(i) => proj.occurrences[i].at("orig_date").clone(),
            None => json!(as_of.iso()),
        };
        out.push(json!({"key": r.at("series_key"), "label": r.at("merchant"), "charged_cents": charged, "expected_cents": expected,
            "charged_on": py::head(last.date, 10), "transaction_id": last.transaction_id,
            "rule": {"series_key": r.at("series_key"), "field": "amount", "scope": "forward", "from_date": frm, "value": charged.0.to_string()}}));
    }
    Ok(out)
}

pub fn mark_drift(proj: &mut Projection, drifts: &[Value]) {
    let keys: HashSet<&str> = drifts.iter().map(|d| d.s("key")).collect();
    for o in proj.occurrences.iter_mut() {
        if !keys.contains(o.s("key")) {
            continue;
        }
        if let Some(u) = py::obj_mut(o).get_mut("uncertain").and_then(Value::as_array_mut)
            && !u.iter().any(|x| x.as_str() == Some("drifted")) {
                u.push(json!("drifted"));
            }
    }
}

pub fn overlay(recurring: &mut [Value], listed: &mut [Value], proj: &Projection) -> Result<(), Error> {
    for r in recurring.iter_mut() {
        let Some(s) = r.at("series_key").as_str().and_then(|k| proj.series.get(k)) else { continue };
        apply(r, s, proj, "typical_cents")?;
    }
    for b in listed.iter_mut() {
        let key = format!("bill:{}", pystr(b.at("id")));
        let Some(s) = proj.series.get(&key) else { continue };
        apply(b, s, proj, "amount_cents")?;
    }
    Ok(())
}

fn apply(row: &mut Value, s: &engine::SeriesSummary, proj: &Projection, field: &str) -> Result<(), Error> {
    let nxt = s.next.map(|i| &proj.occurrences[i]);
    let o = py::obj_mut(row);
    set(o, "next_expected", nxt.map_or(Value::Null, |n| n.at("date").clone()));
    set(o, "next_cents", nxt.map_or(Value::Null, |n| n.at("amount_cents").clone()));
    set(o, "next_orig_date", nxt.map_or(Value::Null, |n| n.at("orig_date").clone()));
    set(o, "uncertain", nxt.map_or(json!([]), |n| n.at("uncertain").clone()));
    set(o, "late", json!(nxt.is_some_and(|n| n.t("late"))));
    set(o, "projected", json!(true));
    set(o, "rules", json!(s.rules));
    if !s.forward_cents.is_null() && o.at(field) != &s.forward_cents {
        let dk = format!("detected_{field}");
        if !o.contains_key(&dk) {
            let cur = o.at(field).clone();
            o.insert(dk, cur);
        }
        set(o, field, s.forward_cents.clone());
        if field == "typical_cents" && o.t("cadence") {
            let f = yearly_factor(o.s("cadence")).unwrap_or(12);
            set(o, "yearly_cents", json!(Cents(pyint(&s.forward_cents)?).checked_mul(f)?));
        }
    }
    Ok(())
}

fn pay_view(p: &Value, proj: &Projection, rule_rows: &[Value], as_of: Day) -> Result<Value, Error> {
    let mut out = Obj::new();
    for k in ["key", "label", "cadence", "next", "last", "amount_cents", "approx", "source", "active", "default", "pay_id", "basis", "deposits"] {
        out.insert(k.into(), p.at(k).clone());
    }
    let rs: Vec<Value> = rule_rows.iter().filter(|r| r.at("series_key") == p.at("key")).cloned().collect();
    let occ: Vec<&Value> = proj.occurrences.iter().filter(|o| o.at("key") == p.at("key")).collect();
    let base = p.at("cadence").as_str();
    let mut by_payday = Obj::new();
    let mut orig = Obj::new();
    for o in &occ {
        let c = engine::cadence_in_force(base, &rs, py::day_of(o.at("orig_date"))?)?;
        by_payday.insert(o.s("date").to_string(), py::opt_str(c.as_deref()));
    }
    for o in &occ {
        orig.insert(o.s("date").to_string(), o.at("orig_date").clone());
    }
    let in_force = match occ.first() {
        Some(o) => by_payday.at(o.s("date")).clone(),
        None => py::opt_str(engine::cadence_in_force(base, &rs, as_of)?.as_deref()),
    };
    out.insert("cadence_by_payday".into(), Value::Object(by_payday));
    out.insert("orig_by_payday".into(), Value::Object(orig));
    out.insert("cadence_in_force".into(), in_force);
    Ok(Value::Object(out))
}

#[allow(clippy::too_many_arguments)]
pub fn build(
    proj: &Projection,
    pay: &Value,
    days: &[Value],
    safe: &Value,
    drifts: &[Value],
    rule_rows: &[Value],
    as_of: Day,
    carry: bool,
    n: i64,
) -> Result<Value, Error> {
    let (mut current, cols) = forecast(proj, days, safe, n.max(0) as usize, carry)?;
    let mut short = cols
        .iter()
        .find(|c| c.s("state") == "short")
        .map_or(Value::Null, |c| json!({"payday": c.at("payday"), "short_cents": c.at("short_cents")}));
    if current.s("state") == "short" {
        short = json!({"payday": null, "short_cents": py::neg(current.c("safe_cents"))?});
    }
    let lasts: Vec<&str> = py::arr(pay.at("active")).iter().filter(|p| p.t("last")).map(|p| p.s("last")).collect();
    let last = py::max_by(&lasts, |s| *s).map_or(Value::Null, |s| json!(s));
    py::obj_mut(&mut current).insert("from".into(), last);
    let mut pays = Vec::new();
    for p in py::arr(pay.at("series")) {
        pays.push(pay_view(p, proj, rule_rows, as_of)?);
    }
    let mut rules: Vec<&Value> = rule_rows.iter().collect();
    rules.sort_by_key(|r| -r.i("id"));
    let rules: Vec<Value> = rules
        .into_iter()
        .take(100)
        .map(|r| {
            let mut o = Obj::new();
            for k in ["id", "series_key", "field", "value", "scope", "from_date", "until_date", "created_at", "undone_at"] {
                o.insert(k.into(), r.at(k).clone());
            }
            Value::Object(o)
        })
        .collect();
    let sugg = suggestion(&cols)?;
    Ok(json!({"as_of": as_of.iso(), "horizon": py::add_days(as_of, HORIZON_DAYS)?.iso(), "carry": carry, "needs_pay": pay.at("needs_pay"),
        "pay": pays, "current": current, "columns": cols, "short": short, "suggestion": sugg, "drift": drifts, "rules": rules,
        "unresolved_rules": proj.unresolved.len(),
        "basis": "pay expected on each payday (≈ when deposits vary or you entered it) minus the bills due from that payday to the day before the next one, with your moves; the first card is Safe to spend's own equation"}))
}

fn key_of(b: &Value) -> String {
    if b.t("series_key") { pystr(b.at("series_key")) } else { format!("bill:{}", pystr(b.at("bill_id"))) }
}

pub fn checks(proj: &Projection, plan: &Value, safe: &Value, recurring: &[Value]) -> Result<Vec<Value>, Error> {
    let n_rules: usize = proj.series.values().map(|s| s.rules.len()).sum();
    let mut out = vec![json!({"id": "rules", "label": "Your edits point at a real bill", "ok": proj.unresolved.is_empty(),
        "detail": format!("{n_rules} rules on projected series, {} pointing at none", proj.unresolved.len()),
        "basis": "every active rule's series is a bill, subscription or paycheck the projection knows"})];
    let mut bad_cols = 0;
    let mut prev = safe.c("known_safe_cents");
    let carry = plan.t("carry");
    let columns = py::arr(plan.at("columns"));
    for c in columns {
        let pay = if c.t("pay_known") { c.c("pay_cents") } else { Cents::ZERO };
        let bills = py::sum(py::arr(c.at("bills")).iter().map(|r| r.c("amount_cents")))?;
        if c.c("start_cents") != pay + c.c("carry_in_cents")
            || c.c("carry_in_cents") != (if carry { prev } else { Cents::ZERO })
            || c.c("bills_cents") != bills
            || c.c("known_left_cents") != c.c("start_cents") - c.c("bills_cents")
        {
            bad_cols += 1;
        }
        prev = c.c("known_left_cents");
    }
    let cur = plan.at("current");
    let mut a: Vec<(String, Value, Value)> =
        py::arr(cur.at("bills")).iter().map(|r| (pystr(r.at("key")), r.at("orig_date").clone(), r.at("amount_cents").clone())).collect();
    let mut b: Vec<(String, Value, Value)> =
        py::arr(safe.at("bills")).iter().map(|x| (key_of(x), x.at("orig_date").clone(), x.at("bill_cents").clone())).collect();
    let ord = |x: &(String, Value, Value), y: &(String, Value, Value)| {
        (&x.0, x.1.to_string(), x.2.to_string()).cmp(&(&y.0, y.1.to_string(), y.2.to_string()))
    };
    a.sort_by(ord);
    b.sort_by(ord);
    let cur_bad = cur.c("now_cents") - cur.c("bills_cents") != cur.c("known_safe_cents") || cur.c("known_safe_cents") != safe.c("known_safe_cents") || a != b;
    out.push(json!({"id": "planner", "label": "The paycheck planner adds up", "ok": bad_cols == 0 && !cur_bad,
        "detail": format!("{} paychecks, {bad_cols} not adding up; this paycheck {} safe to spend", columns.len(), if cur_bad { "differs from" } else { "matches" }),
        "basis": "pay + carry − bills = left in every column; this paycheck is safe to spend's own bills and figure"}));
    let mut occ: HashMap<(String, String), &Value> = HashMap::new();
    for o in &proj.occurrences {
        occ.insert((pystr(o.at("key")), pystr(o.at("orig_date"))), o);
    }
    let mut off = 0;
    for b in py::arr(safe.at("bills")) {
        match occ.get(&(key_of(b), pystr(b.at("orig_date")))) {
            Some(o) if o.at("amount_cents") == b.at("bill_cents") && o.at("date") == b.at("date") => {}
            _ => off += 1,
        }
    }
    for r in recurring {
        let Some(s) = r.at("series_key").as_str().and_then(|k| proj.series.get(k)) else { continue };
        let nxt = s.next.map(|i| &proj.occurrences[i]);
        if r.at("next_expected") != nxt.map_or(&py::NULL, |n| n.at("date")) || r.at("next_cents") != nxt.map_or(&py::NULL, |n| n.at("amount_cents")) {
            off += 1;
        }
    }
    for c in std::iter::once(cur).chain(columns.iter()) {
        for row in py::arr(c.at("bills")) {
            match occ.get(&(pystr(row.at("key")), pystr(row.at("orig_date")))) {
                Some(o) if o.at("amount_cents") == row.at("amount_cents") && o.at("date") == row.at("date") => {}
                _ => off += 1,
            }
        }
    }
    out.push(json!({"id": "projection", "label": "Every screen shows the same projection", "ok": off == 0,
        "detail": format!("{} projected dates, {off} shown differently somewhere", proj.occurrences.len()),
        "basis": "safe to spend, Coming up, Recurring and the planner all read one projection (engine.project)"}));
    Ok(out)
}
