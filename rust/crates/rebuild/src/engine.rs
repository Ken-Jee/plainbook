use crate::Error;
use crate::py::{self, Obj, Py, add_days, date, day10, month_end, truthy};
use crate::taxonomy::{OUTFLOW_ROLES, Taxonomy};
use indexmap::IndexMap;
use money_core::{Cents, Day};
use crate::tx::{Rules, Targets, Tx};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::collections::BTreeSet;
use foldhash::{HashMap, HashMapExt, HashSet};

pub const CADENCES: [(&str, i64, i64); 5] =
    [("weekly", 7, 2), ("biweekly", 14, 3), ("monthly", 30, 5), ("quarterly", 91, 10), ("yearly", 365, 20)];
pub const SUBSCRIPTION_ROLES: [&str; 2] = ["subscription", "discretionary"];
pub const BILL_ROLES: [&str; 1] = ["fixed"];
pub const BILL_LIKE_ROLES: [&str; 3] = ["fixed", "subscription", "debt"];
/// A single flexible charge this size, or a fifth of a typical month's flexible spending if more, is a one-off.
const ONE_OFF_FLOOR_CENTS: i64 = 20000;
pub const FLEX_ROLES: [&str; 4] = ["essential", "discretionary", "fees", "unsorted"];
pub const SILENT_STATUSES: [&str; 2] = ["notbill", "cancelled"];
pub const ROLL_BACK_CADENCES: [&str; 2] = ["semimonthly", "monthly"];
pub const PROJECT_CAP: usize = 400;

fn step_days(c: &str) -> Option<i64> {
    match c {
        "weekly" => Some(7),
        "biweekly" => Some(14),
        _ => None,
    }
}

fn step_months(c: &str) -> Option<i64> {
    match c {
        "monthly" => Some(1),
        "quarterly" => Some(3),
        "yearly" => Some(12),
        _ => None,
    }
}

pub fn snap_days(c: &str) -> i64 {
    match c {
        "weekly" => 2,
        "biweekly" | "semimonthly" => 3,
        "monthly" => 5,
        "quarterly" => 10,
        "yearly" => 20,
        _ => 0,
    }
}


pub fn counts_as_due(r: &Value) -> bool {
    if r.t("ended") {
        return false;
    }
    if r.at("status").as_str() == Some("cancelled") && r.t("charged_after_cancel") {
        return true;
    }
    !r.at("status").as_str().is_some_and(|s| SILENT_STATUSES.contains(&s))
}

pub fn role_of<'a>(t: &'a Value) -> std::borrow::Cow<'a, str> {
    if t.t("role") {
        return std::borrow::Cow::Borrowed(t.s("role"));
    }
    let cat = if t.t("category") { t.s("category") } else { "other" };
    std::borrow::Cow::Owned(default_tax().role(cat).to_string())
}

pub fn role_with<'a>(t: &'a Value, tax: &'a Taxonomy) -> &'a str {
    if t.t("role") {
        return t.s("role");
    }
    tax.role(if t.t("category") { t.s("category") } else { "other" })
}

pub fn default_tax() -> &'static Taxonomy {
    static T: std::sync::LazyLock<Taxonomy> = std::sync::LazyLock::new(|| Taxonomy::new(crate::taxonomy::default_rows()));
    &T
}

/// The role of a charge dated after today. The row stays on every list; no total counts it before its day.
pub const UPCOMING: &str = "upcoming";
/// Roles no total counts: a pending row its posted charge replaced, and a charge dated after today.
pub const NOT_COUNTED: [&str; 2] = ["superseded", UPCOMING];

pub fn is_upcoming(date: &str, role: &str, today: &str) -> bool {
    py::head(date, 10) > today && role != "superseded"
}

/// Money already spent counts today, though the bank dates it later: a pending row, one bought by today, and one
/// that replaced a pending or a typed row (`typed`). True when a row got another day.
pub fn settle_days(raw: &mut [Value], typed: &HashSet<&str>, today: &str) -> bool {
    let mut moved = false;
    for t in raw.iter_mut().filter(|t| py::head(t.s("date"), 10) > today) {
        let bought = t.s("authorized_date");
        if t.t("pending") || t.t("pending_transaction_id") || typed.contains(t.s("transaction_id")) || (!bought.is_empty() && py::head(bought, 10) <= today) {
            py::obj_mut(t).insert("date".into(), json!(today));
            moved = true;
        }
    }
    moved
}

pub fn is_spend(t: &Value) -> bool {
    OUTFLOW_ROLES.contains(&role_of(t).as_ref())
}

pub fn merge_splits<'a>(txns: impl IntoIterator<Item = &'a Value> + Clone) -> Result<Vec<Cow<'a, Value>>, Error> {
    if !txns.clone().into_iter().any(|t| t.t("split_of")) {
        return Ok(txns.into_iter().map(Cow::Borrowed).collect());
    }
    let mut out: Vec<Cow<Value>> = Vec::new();
    let mut groups: py::FastIndexMap<String, (usize, Cents)> = py::FastIndexMap::default();
    for t in txns {
        if !t.t("split_of") {
            out.push(Cow::Borrowed(t));
            continue;
        }
        let sid = t.s("split_of").to_string();
        let (gi, big) = match groups.get(&sid) {
            Some(&g) => g,
            None => {
                let mut g = t.clone();
                let o = py::obj_mut(&mut g);
                o.insert("transaction_id".into(), json!(sid));
                o.insert("amount_cents".into(), json!(0));
                o.shift_remove("split_of");
                out.push(Cow::Owned(g));
                groups.insert(sid.clone(), (out.len() - 1, Cents::ZERO));
                (out.len() - 1, Cents::ZERO)
            }
        };
        let amt = t.c("amount_cents");
        let g = py::obj_mut(out[gi].to_mut());
        let total = py::add(g.c("amount_cents"), amt)?;
        g.insert("amount_cents".into(), json!(total));
        let a = py::abs(amt)?;
        let mut nb = big;
        if a > big {
            nb = a;
            g.insert("category".into(), t.at("category").clone());
            g.insert("role".into(), t.at("role").clone());
        }
        groups.insert(sid, (gi, nb));
    }
    Ok(out)
}


pub fn month_of(d: &str) -> &str {
    py::head(d, 7)
}

fn ym(m: &str) -> Result<(i64, i64), Error> {
    Ok((py::int_str(py::head(m, 4))?, py::int_str(py::slice(m, 5, Some(7)))?))
}

pub fn prev_month(m: &str) -> Result<String, Error> {
    let (y, mo) = ym(m)?;
    Ok(if mo == 1 { format!("{}-12", y - 1) } else { format!("{y}-{:02}", mo - 1) })
}

pub fn next_month(m: &str) -> Result<String, Error> {
    let (y, mo) = ym(m)?;
    Ok(if mo == 12 { format!("{}-01", y + 1) } else { format!("{y}-{:02}", mo + 1) })
}

pub fn days_in_month(month: &str) -> Result<i64, Error> {
    let (y, m) = ym(month)?;
    dim(y, m)
}

pub fn dim(y: i64, m: i64) -> Result<i64, Error> {
    let nxt = if m == 12 { date(y + 1, 1, 1)? } else { date(y, m + 1, 1)? };
    Ok(nxt.days_since(date(y, m, 1)?))
}


pub fn add_months(d: Day, n: i64) -> Result<Day, Error> {
    let (y0, m0, day) = d.ymd();
    let total = y0 as i64 * 12 + (m0 as i64 - 1) + n;
    let (y, m) = (total.div_euclid(12), total.rem_euclid(12) + 1);
    let last = month_end(y, m)?;
    date(y, m, (day as i64).min(last.ymd().2 as i64))
}

pub fn step(d: Day, cadence: &str) -> Result<Day, Error> {
    match cadence {
        "weekly" => add_days(d, 7),
        "biweekly" => add_days(d, 14),
        c => add_months(d, step_months(c).ok_or(Error::Py("KeyError"))?),
    }
}

pub fn next_due(due_day: i64, as_of: Day) -> Result<Day, Error> {
    let (y, m, _) = as_of.ymd();
    let dm = dim(y.into(), m.into())?;
    let d = due_day.min(dm);
    let cand = replace_day(as_of, d)?;
    if cand < as_of {
        let c = add_months(replace_day(as_of, 1)?, 1)?;
        let (y, m, _) = c.ymd();
        let dm2 = dim(y.into(), m.into())?;
        return replace_day(c, due_day.min(dm2));
    }
    Ok(cand)
}

fn replace_day(d: Day, day: i64) -> Result<Day, Error> {
    let (y, m, _) = d.ymd();
    date(y as i64, m as i64, day)
}

/// That day in d's month: the 31st of February is its last day.
pub fn on_day(d: Day, day: i64) -> Result<Day, Error> {
    let (y, m, _) = d.ymd();
    replace_day(d, day.min(dim(y.into(), m.into())?))
}

pub fn due_near(d: Day, day: i64) -> Result<Day, Error> {
    let first = replace_day(d, 1)?;
    let near = [on_day(add_months(first, -1)?, day)?, on_day(first, day)?, on_day(add_months(first, 1)?, day)?];
    Ok(near.into_iter().min_by_key(|x| d.days_since(*x).abs()).expect("three months"))
}

/// A payment due that day posts that day or the next business day, or on the Friday before a weekend.
pub fn lands(d: Day, due: Day) -> bool {
    let wd = due.weekday() as i64;
    let latest = if wd == 4 { 3 } else if wd > 4 { 8 - wd } else { 1 };
    (-(wd - 4).max(0)..=latest).contains(&d.days_since(due))
}

/// The day of the month that at least two thirds of the latest dates are due on, so one late payment doesn't move it.
/// Of two days that fit as well, a bill is due on the earlier and pay comes on the later: the money is held longer.
pub fn usual_day(dates: &[Day], cadence: &str, pay: bool) -> Result<Option<i64>, Error> {
    let recent = &dates[dates.len().saturating_sub(6)..];
    let (Some(_), Some(last)) = (step_months(cadence), recent.last()) else { return Ok(None) };
    let mut best: Option<((usize, i64, i64, i64), i64)> = None;
    for day in recent.iter().map(|d| d.ymd().2 as i64) {
        let (mut hits, mut off) = (0, 0);
        for d in recent {
            let due = due_near(*d, day)?;
            if if pay && due.weekday() <= 4 { *d == due } else { lands(*d, due) } {
                hits += 1;
                off += d.days_since(due).abs();
            }
        }
        let near = due_near(*last, day)?.days_since(*last);
        let fit = if pay { (hits, 0, near, day) } else { (hits, -off, -near, -day) };
        if best.is_none_or(|(b, _)| fit > b) {
            best = Some((fit, day));
        }
    }
    Ok(best.filter(|((hits, ..), _)| 3 * hits >= 2 * recent.len()).map(|(_, day)| day))
}

/// A payment this many days before or after a due date paid that one.
const PAID_AROUND: std::ops::RangeInclusive<i64> = -5..=10;

/// The next due date on or after edge, and the first due date since the last payment.
///
/// One step on from the last payment, or the usual day of the month. A last payment off that day was late, extra, or the first
/// on a new day: the earlier date comes first and the other once it has passed, so the money is held either way.
pub fn next_unpaid(dates: &[Day], cadence: &str, edge: Day) -> Result<(Day, Day), Error> {
    let last = *dates.last().ok_or(Error::Py("IndexError"))?;
    let mut day = usual_day(dates, cadence, false)?;
    let after = |d: Day, day: Option<i64>| match day {
        Some(day) => on_day(step(replace_day(d, 1)?, cadence)?, day),
        None => step(d, cadence),
    };
    let paid = |d: Day, day: i64| -> Result<Option<Day>, Error> {
        let due = due_near(d, day)?;
        Ok((lands(d, due) || PAID_AROUND.contains(&d.days_since(due))).then_some(due))
    };
    let mut ahead = vec![step(last, cadence)?];
    if let Some(n) = day {
        let before = if dates.len() > 1 { paid(dates[dates.len() - 2], n)? } else { None };
        if let Some(due) = paid(last, n)? {
            if lands(last, due) {
                ahead.clear();
            }
            ahead.insert(0, after(due, day)?);
        } else if let Some(due) = before && after(due, day)?.days_since(last) > -PAID_AROUND.start() {
            ahead.insert(0, after(due, day)?); // extra: the next due date is still to be paid
        } else {
            day = None;
        }
    }
    let mut nxt = ahead.iter().copied().filter(|d| *d >= edge).min().unwrap_or(ahead[0]);
    while nxt < edge {
        nxt = after(nxt, day)?;
    }
    Ok((nxt, *ahead.iter().min().expect("a due date")))
}

/// The dates of a bill's payments. One small charge beside steady ones, like a landlord's $25 fee, pays no rent.
fn payments(items: &[&Tx], typical: Cents) -> Result<Vec<Day>, Error> {
    let recent = &items[items.len().saturating_sub(8)..];
    let (small, whole): (Vec<&Tx>, Vec<&Tx>) = recent.iter().copied().partition(|t| 2 * t.amount.0.abs() < typical.0);
    if let [small] = small[..] {
        let amounts = whole.iter().map(|t| t.amount.0.abs());
        let spread = amounts.clone().max().unwrap_or(0) - amounts.min().unwrap_or(0);
        if spread as f64 <= 1000f64.max(0.2 * typical.0 as f64) {
            let dates = uniq_dates(&items.iter().copied().filter(|t| t.id != small.id).collect::<Vec<_>>())?;
            if dates.len() > 2 {
                return Ok(dates);
            }
        }
    }
    uniq_dates(items)
}

/// A charge of this size can be the bill's payment: near its usual amount, or half to double when that varies.
pub fn pays_bill(r: &Value, charge: Cents) -> bool {
    let (typical, cents) = (r.c("typical_cents").0, charge.0);
    if r.t("variable") { (typical..=4 * typical).contains(&(2 * cents)) } else { (cents - typical).abs() as f64 <= 0.2 * typical as f64 + 100.0 }
}

/// A pending charge of a bill's size is its payment: the bank has already taken it off the available balance.
/// With two bills at one shop, it pays only the one nearest its size.
fn pay_pending(rows: &mut [Value], pending: &[&Tx], as_of: Day) -> Result<(), Error> {
    let mut bills: Vec<(&mut Value, Value, Option<&Tx>)> =
        rows.iter_mut().filter_map(|r| py::obj_mut(r).remove("if_paid").map(|if_paid| (r, if_paid, None))).collect();
    let off = |r: &Value, t: &Tx| (-t.amount - r.c("typical_cents")).0.abs();
    for &t in pending {
        let hits = bills.iter_mut().filter(|(r, if_paid, _)| {
            t.merchant_key == r.s("merchant_key") && t.amount < Cents::ZERO && if_paid.get(py::head(t.date, 10)).is_some() && pays_bill(r, -t.amount)
        });
        if let Some((r, _, paid)) = hits.min_by_key(|(r, ..)| (off(r, t), r.c("typical_cents").0))
            && paid.is_none_or(|p| off(r, t) < off(r, p)) {
                *paid = Some(t);
            }
    }
    for (r, if_paid, paid) in bills {
        let Some(t) = paid else { continue };
        let nxt = if_paid.at(py::head(t.date, 10)).clone();
        let o = py::obj_mut(r);
        o.insert("late".into(), json!(py::day_of(&nxt)? < as_of));
        o.insert("next_expected".into(), nxt);
        o.remove("unpaid_since");
        o.insert("pending_charge".into(), json!({"account_id": t.v.at("account_id"), "amount_cents": -t.amount}));
    }
    Ok(())
}

pub fn prior_business_day(d: Day) -> Result<Day, Error> {
    add_days(d, -(0.max(d.weekday() as i64 - 4)))
}

#[derive(Clone, Debug, PartialEq)]
pub enum CadDays {
    Ints(Vec<i64>),
    Dates(Vec<Day>),
}

impl CadDays {
    pub fn ints(&self) -> &[i64] {
        match self {
            CadDays::Ints(v) => v,
            CadDays::Dates(_) => &[],
        }
    }
    pub fn to_json(&self) -> Value {
        match self {
            CadDays::Ints(v) => json!(v),
            CadDays::Dates(v) => json!(v.iter().map(|d| d.iso()).collect::<Vec<_>>()),
        }
    }
}

pub fn parse_cadence(value: &str) -> Option<(String, CadDays)> {
    let (name, rest) = match value.split_once(':') {
        Some((n, r)) => (n, Some(r)),
        None => (value, None),
    };
    let rest_s = rest.unwrap_or("");
    if step_days(name).is_some() || step_months(name).is_some() {
        return if rest_s.is_empty() { Some((name.into(), CadDays::Ints(vec![]))) } else { None };
    }
    if name == "semimonthly" {
        let mut set = BTreeSet::new();
        for x in rest_s.split(',') {
            if py::strip(x).is_empty() {
                continue;
            }
            match py::int_str(x) {
                Ok(v) => {
                    set.insert(v);
                }
                Err(Error::Py("OverflowError")) => return None,
                Err(_) => return None,
            }
        }
        let days: Vec<i64> = set.into_iter().collect();
        return if days.len() == 2 && days.iter().all(|d| (1..=31).contains(d)) { Some((name.into(), CadDays::Ints(days))) } else { None };
    }
    if name == "dates" {
        let mut set = BTreeSet::new();
        for x in rest_s.split(',') {
            let s = py::strip(x);
            if s.is_empty() {
                continue;
            }
            set.insert(Day::parse_iso(s).ok()?);
        }
        let ds: Vec<Day> = set.into_iter().collect();
        return if ds.is_empty() { None } else { Some((name.into(), CadDays::Dates(ds))) };
    }
    None
}

pub fn first_on_or_after(anchor: Day, cadence: &str, days: &CadDays, t: Day) -> Result<Option<Day>, Error> {
    if let Some(n) = step_days(cadence) {
        let k = -(anchor.days_since(t).div_euclid(n));
        return Ok(Some(add_days(anchor, n * k)?));
    }
    if let Some(n) = step_months(cadence) {
        let (ty, tm, _) = t.ymd();
        let (ay, am, _) = anchor.ymd();
        let mut k = ((ty as i64 - ay as i64) * 12 + tm as i64 - am as i64).div_euclid(n) - 1;
        while add_months(anchor, n * k)? < t {
            k += 1;
        }
        while add_months(anchor, n * (k - 1))? >= t {
            k -= 1;
        }
        return Ok(Some(add_months(anchor, n * k)?));
    }
    if cadence == "semimonthly" {
        let (ty, tm, _) = t.ymd();
        let (mut y, mut m) = (ty as i64, tm as i64);
        for _ in 0..3 {
            let last = dim(y, m)?;
            for &d in days.ints() {
                let c = date(y, m, d.min(last))?;
                if c >= t {
                    return Ok(Some(c));
                }
            }
            (y, m) = if m == 12 { (y + 1, 1) } else { (y, m + 1) };
        }
        return Ok(None);
    }
    if cadence == "dates" && let CadDays::Dates(ds) = days {
        return Ok(ds.iter().copied().find(|d| *d >= t));
    }
    Ok(None)
}

fn until10(r: &Value) -> Option<&str> {
    if r.t("until_date") { Some(py::head(r.s("until_date"), 10)) } else { None }
}

pub fn covers(r: &Value, d: Day) -> bool {
    let iso = d.iso();
    let from = py::head(r.s("from_date"), 10);
    if r.s("scope") == "one" {
        return from == iso;
    }
    if from > iso.as_str() {
        return false;
    }
    until10(r).is_none_or(|u| iso.as_str() <= u)
}

pub fn newest<'a>(rules: &'a [Value], field: &str, d: Day) -> Option<&'a Value> {
    rules.iter().rev().find(|r| r.s("field") == field && covers(r, d))
}

pub fn rule_start(r: &Value) -> Result<Day, Error> {
    let mut s = py::day_of(r.at("from_date"))?;
    if r.s("field") == "day" && let Ok(v) = py::day_of(r.at("value")) {
        s = s.min(v);
    }
    Ok(s)
}

pub fn in_force(r: &Value, t: Day) -> Result<bool, Error> {
    Ok(rule_start(r)? <= t && until10(r).is_none_or(|u| t.iso().as_str() <= u))
}

pub fn probe(gens: &[Value], t: Day) -> Result<Day, Error> {
    let mut p = t;
    for r in gens {
        if r.s("field") == "day" {
            let from = py::day_of(r.at("from_date"))?;
            if rule_start(r)? <= t && t < from && until10(r).is_none_or(|u| t.iso().as_str() <= u) {
                p = p.max(from);
            }
        }
    }
    Ok(p)
}

fn slot(days: &[i64], frm: Day) -> Result<i64, Error> {
    let (y, m, fd) = frm.ymd();
    let last = dim(y.into(), m.into())?;
    let fd = fd as i64;
    if let Some(&hit) = days.iter().find(|&&d| d.min(last) == fd) {
        return Ok(hit);
    }
    py::min_by(days, |&d| ((d.min(last) - fd).abs(), d)).copied().ok_or(Error::Py("ValueError"))
}

fn shift_slot(days: &[i64], frm: Day, to: Day) -> Result<Vec<i64>, Error> {
    let s = slot(days, frm)?;
    let mut set: BTreeSet<i64> = days.iter().copied().filter(|&d| d != s).collect();
    set.insert(to.ymd().2 as i64);
    let out: Vec<i64> = set.into_iter().collect();
    Ok(if out.len() == days.len() { out } else { days.to_vec() })
}

#[derive(Clone, Debug, PartialEq)]
pub struct Regime {
    pub anchor: Day,
    pub cad: String,
    pub days: CadDays,
}

pub fn regime(base: Regime, gens: &[Value], t: Day) -> Result<Regime, Error> {
    let mut g = base;
    let p = probe(gens, t)?;
    for r in gens {
        if !in_force(r, p)? {
            continue;
        }
        if r.s("field") == "cadence" {
            let (c, d) = parse_cadence(r.s("value")).ok_or(Error::Py("TypeError"))?;
            g.cad = c;
            g.days = d;
            g.anchor = py::day_of(r.at("from_date"))?;
        } else {
            g.anchor = py::day_of(r.at("value"))?;
            if g.cad == "semimonthly" {
                g.days = CadDays::Ints(shift_slot(g.days.ints(), py::day_of(r.at("from_date"))?, g.anchor)?);
            }
        }
    }
    Ok(g)
}

pub fn cadence_text(cad: &str, days: &CadDays) -> String {
    match (cad, days) {
        ("semimonthly", d) => format!("semimonthly:{}", d.ints().iter().map(|x| x.to_string()).collect::<Vec<_>>().join(",")),
        ("dates", CadDays::Dates(ds)) => format!("dates:{}", ds.iter().map(|d| d.iso()).collect::<Vec<_>>().join(",")),
        (c, _) => c.to_string(),
    }
}

pub fn rule_ok(r: &Value) -> bool {
    let v = r.at("value");
    let s = if truthy(v) { v.as_str() } else { Some("") };
    if r.s("field") == "cadence" {
        return s.is_some_and(|s| parse_cadence(s).is_some());
    }
    s.is_some_and(|s| day10(s).is_ok())
}

pub fn gen_rules_of(rules: &[Value]) -> Vec<Value> {
    let mut active: Vec<&Value> = rules.iter().filter(|r| !r.t("undone_at")).collect();
    active.sort_by_key(|r| r.i("id"));
    active
        .into_iter()
        .filter(|r| r.s("scope") == "forward" && matches!(r.s("field"), "cadence" | "day") && rule_ok(r))
        .cloned()
        .collect()
}

pub fn cadence_in_force(base: Option<&str>, rules: &[Value], t: Day) -> Result<Option<String>, Error> {
    let gens = gen_rules_of(rules);
    let p = probe(&gens, t)?;
    let mut any = false;
    for r in &gens {
        if in_force(r, p)? {
            any = true;
            break;
        }
    }
    if !any {
        return Ok(base.map(str::to_string));
    }
    let pb = match parse_cadence(base.unwrap_or("")) {
        Some(pb) => pb,
        None => {
            let mut cad_rule = false;
            for r in &gens {
                if r.s("field") == "cadence" && in_force(r, p)? {
                    cad_rule = true;
                    break;
                }
            }
            if !cad_rule {
                return Ok(base.map(str::to_string));
            }
            ("monthly".to_string(), CadDays::Ints(vec![]))
        }
    };
    let g = regime(Regime { anchor: t, cad: pb.0, days: pb.1 }, &gens, t)?;
    Ok(Some(cadence_text(&g.cad, &g.days)))
}

/// The date a series counts on from: its next one, or in a short month an earlier one on its own day.
/// A bill due on the 31st is due on Feb 28 and then on Mar 31.
fn anchor(s: &Value) -> Result<Day, Error> {
    let (nxt, day) = (py::day_of(s.at("next"))?, if s.t("due_day") { int_value(s.at("due_day"))? } else { 0 });
    if let Some(n) = step_months(s.s("cadence"))
        && day > nxt.ymd().2 as i64 && nxt == on_day(nxt, 31)? {
            for k in 1..5 {
                let earlier = on_day(add_months(replace_day(nxt, 1)?, -n * k)?, day)?;
                if earlier.ymd().2 as i64 == day {
                    return Ok(earlier);
                }
            }
        }
    Ok(nxt)
}

fn generate(s: &Value, gens: &[Value], as_of: Day, horizon: Day) -> Result<Vec<Day>, Error> {
    let parsed = if s.t("cadence") { parse_cadence(s.s("cadence")) } else { None };
    let Some(parsed) = parsed.filter(|_| s.t("next")) else { return Ok(vec![]) };
    let nxt = py::day_of(s.at("next"))?;
    let base = Regime { anchor: anchor(s)?, cad: parsed.0, days: parsed.1 };
    let mut start = nxt;
    for r in gens {
        let rs = rule_start(r)?;
        if rs < nxt && (rs >= as_of || py::day_of(r.at("from_date"))? >= nxt) {
            start = start.min(rs);
        }
    }
    let mut bset = BTreeSet::new();
    for r in gens {
        bset.insert(rule_start(r)?);
        if r.t("until_date") {
            bset.insert(add_days(py::day_of(r.at("until_date"))?, 1)?);
        }
    }
    let bounds: Vec<Day> = bset.into_iter().collect();
    let stop = if s.t("ends_on") { horizon.min(py::day_of(s.at("ends_on"))?) } else { horizon };
    let mut out = Vec::new();
    let mut t = start;
    for _ in 0..PROJECT_CAP * 3 {
        if out.len() >= PROJECT_CAP || t > stop {
            break;
        }
        let g = regime(base.clone(), gens, t)?;
        if t < nxt && g == base {
            t = nxt;
            continue;
        }
        let Some(c) = first_on_or_after(g.anchor, &g.cad, &g.days, t)? else {
            match bounds.iter().find(|&&b| b > t) {
                Some(&nb) => {
                    t = nb;
                    continue;
                }
                None => break,
            }
        };
        if let Some(&nb) = bounds.iter().find(|&&b| t < b && b <= c) {
            t = nb;
            continue;
        }
        if c > stop {
            break;
        }
        out.push(c);
        t = add_days(c, 1)?;
    }
    Ok(out)
}

/// Due dates gone by that you moved to a later day and that no charge has paid: they count until the new day has passed too.
/// The due date one step before a bill's next one.
fn last_due(s: &Value) -> Result<Option<Day>, Error> {
    let (nxt, cad) = (py::day_of(s.at("next"))?, s.s("cadence"));
    match (step_days(cad), step_months(cad)) {
        (Some(n), _) => Ok(Some(add_days(nxt, -n)?)),
        (_, Some(n)) => first_on_or_after(anchor(s)?, cad, &CadDays::Ints(vec![]), add_months(replace_day(nxt, 1)?, -n)?),
        _ => Ok(None),
    }
}

fn still_owed(s: &Value, gens: &[Value], rest: &[Value], as_of: Day) -> Result<BTreeSet<Day>, Error> {
    let mut out = BTreeSet::new();
    let (cad, tol) = (s.s("cadence"), snap_days(s.s("cadence")));
    let Some(since) = s.at("unpaid_since").as_str().filter(|_| s.t("next") && tol > 0 && cad != "semimonthly") else { return Ok(out) };
    let (nxt, oldest) = (py::day_of(s.at("next"))?, add_days(as_of, -tol)?);
    for r in rest {
        let from = py::head(r.s("from_date"), 10);
        if r.s("field") == "day" && since <= from && from < s.s("next") {
            let due = py::day_of(r.at("from_date"))?;
            let to = newest(rest, "day", due).map_or("", |r| py::head(r.s("value"), 10));
            if rule_ok(r) && to >= oldest.iso().as_str() {
                out.insert(due);
            }
        }
    }
    let base = Regime { anchor: anchor(s)?, cad: cad.to_string(), days: CadDays::Ints(vec![]) };
    let Some(due) = last_due(s)?.filter(|d| since <= d.iso().as_str()) else { return Ok(out) };
    let now = regime(base.clone(), gens, due)?; // moved from then on: the new day after the last due date
    if now.anchor != base.anchor && now.cad == cad
        && let Some(to) = first_on_or_after(now.anchor, cad, &now.days, due)?
        && oldest <= to && to < nxt && to != due {
            out.insert(to);
        }
    Ok(out)
}

fn drop_rolled_collisions(seq: &[Day], gens: &[Value], base: &(String, CadDays)) -> Result<Vec<Day>, Error> {
    let mut out = seq.to_vec();
    for &d in seq {
        let rolled = prior_business_day(d)?;
        if rolled == d {
            continue;
        }
        let g = regime(Regime { anchor: d, cad: base.0.clone(), days: base.1.clone() }, gens, d)?;
        if !ROLL_BACK_CADENCES.contains(&g.cad.as_str()) {
            continue;
        }
        let mut starts = Vec::new();
        for r in gens {
            let rs = rule_start(r)?;
            if rs <= d && until10(r).is_none_or(|u| d.iso().as_str() <= u) {
                starts.push(rs);
            }
        }
        let Some(&start) = starts.iter().max() else { continue };
        out.retain(|x| !(rolled <= *x && *x < start));
    }
    Ok(out)
}

fn snap_one(rules: Vec<Value>, seq: &[Day], cadence: &str) -> Result<Vec<Value>, Error> {
    let have: HashSet<String> = seq.iter().map(|d| d.iso()).collect();
    let tol = snap_days(cadence.split_once(':').map_or(cadence, |(a, _)| a));
    let mut out = Vec::with_capacity(rules.len());
    for r in rules {
        if r.s("scope") != "one" || have.contains(py::head(r.s("from_date"), 10)) || tol == 0 || seq.is_empty() {
            out.push(r);
            continue;
        }
        let Ok(f) = py::day_of(r.at("from_date")) else {
            out.push(r);
            continue;
        };
        let near = *py::min_by(seq, |d| (d.days_since(f).abs(), *d)).expect("seq");
        if near.days_since(f).abs() <= tol {
            let mut nr = r.clone();
            let o = py::obj_mut(&mut nr);
            let snapped = py::head(r.s("from_date"), 10).to_string();
            o.insert("from_date".into(), json!(near.iso()));
            o.insert("snapped_from".into(), json!(snapped));
            out.push(nr);
        } else {
            out.push(r);
        }
    }
    Ok(out)
}

/// A move from then on starts at a due day. An earlier version may have saved it a day or two beside the one we know now.
fn snap_moves(s: &Value, gens: Vec<Value>, as_of: Day) -> Result<Vec<Value>, Error> {
    let cad = if s.t("cadence") { s.s("cadence") } else { "" };
    let tol = if s.t("next") { snap_days(cad.split_once(':').map_or(cad, |(a, _)| a)) } else { 0 };
    let mut out: Vec<Value> = Vec::with_capacity(gens.len());
    for mut r in gens {
        if r.s("field") == "day" && tol > 0 {
            let mut seq = generate(s, &out, as_of, add_days(py::day_of(r.at("from_date"))?, tol)?)?;
            seq.extend(last_due(s)?);
            r["scope"] = json!("one");
            r = snap_one(vec![r], &seq, cad)?.remove(0);
        }
        out.push(r);
    }
    Ok(out)
}

pub fn str_or_empty(v: &Value) -> String {
    if truthy(v) { value_str(v) } else { String::new() }
}

pub fn int_value(v: &Value) -> Result<i64, Error> {
    match v {
        Value::String(s) => py::int_str(s),
        Value::Number(n) => n.as_i64().ok_or(Error::Py("ValueError")),
        Value::Bool(b) => Ok(*b as i64),
        _ => Err(Error::Py("TypeError")),
    }
}

#[derive(Clone, Debug)]
pub struct SeriesSummary {
    pub next: Option<usize>,
    pub forward_cents: Value,
    pub rules: Vec<Value>,
    pub count: i64,
}

#[derive(Clone, Debug, Default)]
pub struct Projection {
    pub occurrences: Vec<Value>,
    pub series: IndexMap<String, SeriesSummary>,
    pub unresolved: Vec<Value>,
    pub as_of: String,
    pub horizon: String,
}

impl Projection {
    pub fn next(&self, key: &str) -> Option<&Value> {
        self.series.get(key).and_then(|s| s.next).map(|i| &self.occurrences[i])
    }

    pub fn into_value(self) -> Value {
        let occ = &self.occurrences;
        let series: Obj = self
            .series
            .into_iter()
            .map(|(k, s)| {
                let mut o = Obj::new();
                o.insert("next".into(), s.next.map_or(Value::Null, |i| occ[i].clone()));
                o.insert("forward_cents".into(), s.forward_cents);
                o.insert("rules".into(), Value::Array(s.rules));
                o.insert("count".into(), Value::from(s.count));
                (k, Value::Object(o))
            })
            .collect();
        let mut o = Obj::new();
        o.insert("occurrences".into(), Value::Array(self.occurrences));
        o.insert("series".into(), Value::Object(series));
        o.insert("unresolved".into(), Value::Array(self.unresolved));
        o.insert("as_of".into(), Value::String(self.as_of));
        o.insert("horizon".into(), Value::String(self.horizon));
        Value::Object(o)
    }
}

pub fn project(series: &[Value], rules: &[Value], as_of: Day, horizon: Day) -> Result<Projection, Error> {
    let mut active: Vec<&Value> = rules.iter().filter(|r| !r.t("undone_at")).collect();
    active.sort_by_key(|r| r.i("id"));
    let mut by_key: IndexMap<&str, Vec<Value>> = IndexMap::new();
    for r in &active {
        by_key.entry(r.s("series_key")).or_default().push((*r).clone());
    }
    let keys: HashSet<&str> = series.iter().map(|s| s.s("key")).collect();
    let unresolved: Vec<Value> = active.iter().filter(|r| !keys.contains(r.s("series_key"))).map(|r| r.at("id").clone()).collect();
    let iso_as_of = as_of.iso();
    let mut occs: Vec<(usize, Value)> = Vec::new();
    let mut summary: IndexMap<String, (Option<usize>, Value, Vec<Value>, i64)> = IndexMap::new();
    let mut seq_no = 0usize;
    for s in series {
        let empty = Vec::new();
        let rs = by_key.get(s.s("key")).unwrap_or(&empty);
        let gens: Vec<Value> =
            rs.iter().filter(|r| r.s("scope") == "forward" && matches!(r.s("field"), "cadence" | "day") && rule_ok(r)).cloned().collect();
        let rest: Vec<Value> = rs
            .iter()
            .filter(|r| matches!(r.s("field"), "amount" | "paycheck" | "category" | "skip") || (r.s("field") == "day" && r.s("scope") == "one"))
            .cloned()
            .collect();
        let gens = snap_moves(s, gens, as_of)?;
        let mut seq = generate(s, &gens, as_of, horizon)?;
        let cad_s = if s.t("cadence") { s.s("cadence") } else { "" };
        let base_cad = parse_cadence(cad_s);
        if s.s("kind") == "pay" && !gens.is_empty() && let Some(bc) = &base_cad {
            seq = drop_rolled_collisions(&seq, &gens, bc)?;
        }
        let rest = snap_one(rest, &seq, cad_s)?;
        let mut mine: Vec<Value> = Vec::new();
        let owed = still_owed(s, &gens, &rest, as_of)?;
        for d in owed.iter().chain(&seq).copied() {
            let late = d < as_of && (owed.contains(&d) || (d == seq[0] && s.t("late")));
            if d < as_of && !late {
                continue;
            }
            let p = probe(&gens, d)?;
            let mut used: Vec<Value> = Vec::new();
            for r in &gens {
                if in_force(r, p)? {
                    used.push(r.at("id").clone());
                }
            }
            if let Some(sk) = newest(&rest, "skip", d) {
                let v = sk.at("value");
                let sv = if truthy(v) { v.clone() } else { json!("1") };
                if sv != json!("0") {
                    continue;
                }
            }
            let g = match &base_cad {
                Some(bc) => Some(regime(Regime { anchor: d, cad: bc.0.clone(), days: bc.1.clone() }, &gens, d)?),
                None => None,
            };
            let (cadence, cadence_value) = match &g {
                Some(g) => (json!(g.cad), json!(cadence_text(&g.cad, &g.days))),
                None => (s.at("cadence").clone(), s.at("cadence").clone()),
            };
            let mut o = json!({"key": s.at("key"), "label": s.at("label"), "kind": s.at("kind"), "orig_date": d.iso(), "date": d.iso(),
                "amount_cents": s.at("amount_cents"), "base_cents": s.at("amount_cents"), "late": late,
                "estimate": s.t("estimate"), "uncertain": if s.t("uncertain") { s.at("uncertain").clone() } else { json!([]) },
                "category": s.at("category"), "checking": s.get("checking").cloned().unwrap_or(json!(true)), "source": s.at("source"),
                "account_id": s.at("account_id"), "bill_id": s.at("bill_id"), "paycheck": null, "paid_early": false, "rules": used,
                "cadence": cadence, "cadence_value": cadence_value});
            let oo = py::obj_mut(&mut o);
            let mv = newest(&rest, "day", d);
            if mv.is_none() && s.s("kind") == "pay" {
                let g = g.as_ref().ok_or(Error::Py("TypeError"))?;
                if ROLL_BACK_CADENCES.contains(&g.cad.as_str()) {
                    oo.insert("date".into(), json!(prior_business_day(d)?.iso()));
                }
            }
            if let Some(mv) = mv && let Ok(nd) = py::day_of(mv.at("value")) {
                let nd = nd.iso();
                let late = oo.t("late") && nd < iso_as_of;
                oo.insert("date".into(), json!(nd));
                oo.insert("late".into(), json!(late));
                oo["rules"].as_array_mut().expect("rules").push(mv.at("id").clone());
            }
            if let Some(am) = newest(&rest, "amount", d) {
                let sv = str_or_empty(am.at("value"));
                if py::str_isdigit(sv.trim_start_matches('-')) {
                    oo.insert("amount_cents".into(), json!(int_value(am.at("value"))?));
                    oo["rules"].as_array_mut().expect("rules").push(am.at("id").clone());
                }
            }
            if let Some(ca) = newest(&rest, "category", d)
                && ca.t("value") {
                    oo.insert("category".into(), ca.at("value").clone());
                    oo["rules"].as_array_mut().expect("rules").push(ca.at("id").clone());
                }
            if let Some(pc) = newest(&rest, "paycheck", d)
                && pc.t("value") {
                    oo.insert("paycheck".into(), pc.at("value").clone());
                    oo.insert("paid_early".into(), json!(pc.at("value").as_str() == Some("paid")));
                    oo["rules"].as_array_mut().expect("rules").push(pc.at("id").clone());
                }
            mine.push(o);
        }
        let order = py::order(&mine.iter().map(|o| (o.s("date"), o.s("orig_date"))).collect::<Vec<_>>());
        let mine = py::permute(mine, order);
        let first = if mine.is_empty() { None } else { Some(seq_no) };
        let probe_day = match mine.first() {
            Some(n) => py::day_of(n.at("orig_date"))?,
            None => as_of,
        };
        let mut fwd = s.at("amount_cents").clone();
        if let Some(fam) = rest.iter().rev().find(|r| r.s("field") == "amount" && r.s("scope") == "forward" && covers(r, probe_day))
            && py::str_isdigit(&str_or_empty(fam.at("value"))) {
                fwd = json!(int_value(fam.at("value"))?);
            }
        let count = mine.len() as i64;
        for o in mine {
            occs.push((seq_no, o));
            seq_no += 1;
        }
        summary.insert(s.s("key").to_string(), (first, fwd, rs.iter().map(|r| r.at("id").clone()).collect(), count));
    }
    let order = py::order(&occs.iter().map(|(_, o)| (o.s("date"), o.s("key"))).collect::<Vec<_>>());
    let occs = py::permute(occs, order);
    let mut pos = vec![0usize; occs.len()];
    for (i, (n, _)) in occs.iter().enumerate() {
        pos[*n] = i;
    }
    Ok(Projection {
        occurrences: occs.into_iter().map(|(_, o)| o).collect(),
        series: summary
            .into_iter()
            .map(|(k, (n, fwd, rules, count))| (k, SeriesSummary { next: n.map(|i| pos[i]), forward_cents: fwd, rules, count }))
            .collect(),
        unresolved,
        as_of: as_of.iso(),
        horizon: horizon.iso(),
    })
}


static NOISE: std::sync::LazyLock<py::Re> = std::sync::LazyLock::new(|| {
    py::Re::new(r"(?i)\b(pos|debit|credit|card|purchase|ach|pmt|autopay|billpay|dir dep|web|tst|sq|dd|ppd|ccd|des|id|online|recurring|xfer|pending|www|com)\b")
});
static STORE_NO: std::sync::LazyLock<py::Re> =
    std::sync::LazyLock::new(|| py::Re::new(r"[#*]\s*\w+|\+?\b\d{3,}\b|\b[A-Z]{2}\s*\d{5}\b"));
static DATES: std::sync::LazyLock<py::Re> = std::sync::LazyLock::new(|| py::Re::new(r"\b\d{1,2}/\d{1,2}(/\d{2,4})?\b"));
static MULTI: std::sync::LazyLock<py::Re> = std::sync::LazyLock::new(|| py::Re::new(r"[\s\-_.,]+"));
static NON_KEY: std::sync::LazyLock<py::Re> = std::sync::LazyLock::new(|| py::Re::new(r"[^a-z0-9 ]"));
pub(crate) const SMALL: [&str; 12] = ["and", "of", "the", "to", "from", "for", "at", "a", "an", "in", "on", "by"];
const STATES: [&str; 51] = ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD",
    "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"];

pub fn sort_words(text: &str) -> Vec<String> {
    let mut s = String::with_capacity(text.len());
    for c in text.to_lowercase().chars() {
        match c {
            '\'' | '\u{2019}' | '&' => {}
            'a'..='z' | '0'..='9' => s.push(c),
            _ => s.push(' '),
        }
    }
    s.split_whitespace().map(str::to_string).collect()
}

struct SortTable {
    phrases: HashMap<String, (usize, String, Option<String>)>,
    longest: usize,
}

static SORT_TABLE: std::sync::LazyLock<SortTable> = std::sync::LazyLock::new(|| {
    let data: Value = serde_json::from_str(include_str!("../../../../moneyhub_oss/builtin_sort.json")).expect("builtin sort list");
    let mut phrases: HashMap<String, (usize, String, Option<String>)> = HashMap::new();
    for g in data.at("groups").as_array().into_iter().flatten() {
        let cat = g.s("category").to_string();
        let named = g.at("merchants").as_object().into_iter().flatten().map(|(n, ps)| (Some(n.clone()), ps));
        for (name, ps) in named.chain([(None, g.at("keywords"))]) {
            for p in ps.as_array().into_iter().flatten().filter_map(Value::as_str) {
                let next = phrases.len();
                phrases.entry(p.to_string()).or_insert_with(|| (next, cat.clone(), name.clone()));
            }
        }
    }
    let longest = phrases.keys().map(|p| p.split(' ').count()).max().unwrap_or(0);
    SortTable { phrases, longest }
});

pub fn builtin_match(text: &str) -> Option<(&'static str, Option<&'static str>)> {
    let table = &*SORT_TABLE;
    let words = sort_words(text);
    for n in (1..=table.longest.min(words.len())).rev() {
        if let Some(e) = words.windows(n).filter_map(|w| table.phrases.get(&w.join(" "))).min_by_key(|e| e.0) {
            return Some((e.1.as_str(), e.2.as_deref()));
        }
    }
    None
}

fn builtin_pick(hit: Option<&str>, inflow: bool, tax: &Taxonomy) -> Option<String> {
    let cat = tax.normalise(Some(hit?));
    (cat != "other" && (!inflow || tax.role(&cat) == "transfer")).then_some(cat)
}

pub fn builtin_category(name: Option<&str>, merchant_name: Option<&str>, inflow: bool, tax: &Taxonomy) -> Option<String> {
    builtin_pick(builtin_match(&format!("{} {}", name.unwrap_or(""), merchant_name.unwrap_or(""))).map(|h| h.0), inflow, tax)
}

pub fn clean_merchant(name: Option<&str>, merchant_name: Option<&str>) -> String {
    if let Some(m) = merchant_name
        && !py::strip(m).is_empty() {
            return py::strip(m).to_string();
        }
    let name = name.unwrap_or("");
    if let Some((_, Some(n))) = builtin_match(name) {
        return n.to_string();
    }
    let mut s = match name.split_once('*') {
        Some((_, tail)) if tail.chars().count() > 3 => tail.to_string(),
        _ => name.to_string(),
    };
    s = DATES.sub_all(&s, " ");
    s = STORE_NO.sub_all(&s, " ");
    s = NOISE.sub_all(&s, " ");
    s = py::strip(&MULTI.sub_all(&s, " ")).to_string();
    if s.is_empty() {
        s = py::strip(name).to_string();
    }
    let mut words: Vec<&str> = s.split(' ').collect();
    if words.len() > 1 && words.last().is_some_and(|w| STATES.contains(w)) {
        words.pop();
    }
    let mut out: Vec<String> = Vec::new();
    for (i, w) in words.into_iter().enumerate() {
        let lw = w.to_lowercase();
        if i > 0 && SMALL.contains(&lw.as_str()) {
            out.push(lw);
        } else {
            let mut cs = w.chars();
            let first: String = cs.next().map(|c| c.to_uppercase().collect()).unwrap_or_default();
            out.push(first + &cs.as_str().to_lowercase());
        }
    }
    py::head(&out.join(" "), 48).to_string()
}

pub fn merchant_key(name: Option<&str>, merchant_name: Option<&str>) -> String {
    let base = match merchant_name {
        Some(m) if !m.is_empty() => m.to_lowercase(),
        _ => clean_merchant(name, None).to_lowercase(),
    };
    let s = MULTI.sub_all(&NON_KEY.sub_all(&base, " "), " ");
    py::head(py::strip(&s), 48).to_string()
}


pub const CONFIDENCE_BAR: f64 = 0.8;

fn is_model(row: Option<&Value>) -> bool {
    row.is_some_and(|r| truthy(r) && r.at("source").as_str() == Some("model") && !r.t("confirmed"))
}

fn conf(row: &Value) -> f64 {
    let c = match row.at("confidence") {
        Value::Number(n) => n.as_f64().unwrap_or(0.0),
        Value::Bool(b) => *b as i64 as f64,
        Value::String(s) => match py::strip(s).replace('_', "").to_lowercase().parse::<f64>() {
            Ok(f) => f,
            Err(_) => return 0.0,
        },
        _ => return 0.0,
    };
    if c.is_nan() { 0.0 } else { c }
}

struct MerchantEdit {
    model: Option<(String, bool)>,
    label: Option<String>,
    category: Option<String>,
}

impl MerchantEdit {
    fn new(row: &Value, tax: &Taxonomy) -> Self {
        let live = truthy(row);
        let model = is_model(Some(row));
        MerchantEdit {
            model: (model && row.t("category")).then(|| (tax.normalise(row.os("category")), conf(row) >= CONFIDENCE_BAR)),
            label: (live && row.t("label")).then(|| value_str(row.at("label"))),
            category: (live && row.t("category") && !model).then(|| tax.normalise(row.os("category"))),
        }
    }
}

pub const OVERLAY_KEYS: [&str; 9] = ["merchant", "merchant_key", "category", "category_source", "note", "confirmed", "role", "tags", "reviewed"];

struct Overlay {
    merchant: Value,
    key: String,
    category: String,
    source: &'static str,
    note: Value,
    tags: Value,
    reviewed: Value,
    confirmed: bool,
    held: Option<(String, &'static str, bool)>,
}

/// An answer about money out doesn't file money in that sorts as income or a transfer under spending, and an
/// answer about income doesn't file a purchase as income. A refund still follows its purchase.
fn other_direction(inflow: bool, sorted: &str, answer: &str, tax: &Taxonomy) -> bool {
    let spends = |c: &str| OUTFLOW_ROLES.contains(&tax.role(c));
    if inflow { !spends(sorted) && spends(answer) } else { spends(sorted) && tax.role(answer) == "income" }
}

pub fn apply_overlays(txns: Vec<Value>, merchants: &py::FastIndexMap<String, Value>, overrides: &py::FastIndexMap<String, Value>, rules: &[Value],
                      tax: &Taxonomy, receipt_cats: &HashMap<String, String>) -> Vec<Value> {
    let posted: HashMap<(String,String),String> = txns.iter().filter(|t|!t.t("pending") && t.t("pending_transaction_id"))
        .map(|t|((t.s("account_id").to_owned(),t.s("pending_transaction_id").to_owned()),t.s("transaction_id").to_owned())).collect();
    let rules = Rules::new(rules);
    let edits: HashMap<&str, MerchantEdit> = merchants.iter().map(|(k, r)| (k.as_str(), MerchantEdit::new(r, tax))).collect();
    type Named<'e> = (String, String, Option<&'e MerchantEdit>, Option<&'e MerchantEdit>, Option<(&'static str, Option<&'static str>)>);
    let mut names: HashMap<(Option<&str>, Option<&str>), Named> = HashMap::new();
    let mut plaid: HashMap<(Option<&str>, Option<&str>), String> = HashMap::new();
    let mut picker = py::Picker::new([
        "name", "merchant_name", "category_primary", "category_detailed", "entry_category", "entry_confirmed", "amount_cents",
        "transaction_id",
    ]);
    let mut decided: Vec<Overlay> = txns
        .iter()
        .map(|t| {
            let f = picker.pick(t).map(|x| x.unwrap_or(&py::NULL));
            let (name, mname) = (f[0].as_str(), f[1].as_str());
            let (key, label, m, m_in, hit) = names.entry((name, mname)).or_insert_with(|| {
                let key = merchant_key(name, mname);
                let (m, m_in) = (edits.get(key.as_str()), edits.get(format!("{key}|in").as_str()));
                let hit = builtin_match(&format!("{} {}", name.unwrap_or(""), mname.unwrap_or("")));
                (key, clean_merchant(name, mname), m, m_in, hit)
            });
            let (key, mut label, m, hit) = (key.clone(), label.clone(), *m, *hit);
            let inflow = Cents(py::int_of(f[6])) > Cents::ZERO;
            let m_in = if inflow { *m_in } else { None };
            let (primary, detailed) = (f[2].as_str(), f[3].as_str());
            let mut cat = plaid.entry((primary, detailed)).or_insert_with(|| tax.normalise(Some(tax.leaf_for_plaid(primary, detailed)))).clone();
            let mut src = "plaid";
            let mut confirmed = false;
            // A named merchant on the built-in list beats Plaid's catch-all codes (GENERAL_SERVICES_OTHER_GENERAL_SERVICES and the like).
            let named = detailed.is_some_and(|d| d.contains("_OTHER_")) && hit.is_some_and(|h| h.1.is_some());
            if (cat == "other" || named)
                && let Some(guess) = builtin_pick(hit.map(|h| h.0), inflow, tax) {
                    cat = guess;
                    src = "builtin";
                }
            if truthy(f[4]) {
                cat = tax.normalise(f[4].as_str());
                src = "entry";
                confirmed = truthy(f[5]);
            }
            let mut held = None;
            for (i, (c, ok)) in [m, m_in].into_iter().enumerate().filter_map(|(i, e)| Some((i, e?.model.as_ref()?))) {
                if i == 0 && other_direction(inflow, &cat, c, tax) {
                    held = Some((c.clone(), "model", *ok));
                    continue;
                }
                cat = c.clone();
                src = "model";
                confirmed = *ok;
                held = None;
            }
            for r in rules.matching(&Targets::new(name.unwrap_or(""), mname.unwrap_or(""))) {
                if r.t("category") {
                    cat = tax.normalise(r.os("category"));
                    src = "rule";
                    confirmed = true;
                    held = None;
                }
                if r.t("label") {
                    label = value_str(r.at("label"));
                }
            }
            for (i, e) in [m, m_in].into_iter().enumerate().filter_map(|(i, e)| Some((i, e?))) {
                if let Some(l) = &e.label {
                    label = l.clone();
                }
                if let Some(c) = &e.category {
                    if i == 0 && other_direction(inflow, &cat, c, tax) {
                        held = Some((c.clone(), "merchant", true));
                        continue;
                    }
                    cat = c.clone();
                    src = "merchant";
                    confirmed = true;
                    held = None;
                }
            }
            let tid = f[7].as_str().unwrap_or("");
            if let Some(rc) = receipt_cats.get(tid).filter(|s| !s.is_empty()) {
                cat = tax.normalise(Some(rc));
                src = "receipt";
                confirmed = true;
                held = None;
            }
            let mut note = Value::Null;
            let mut tags = json!([]);
            let mut reviewed = Value::Null;
            let mut label_v = Value::String(label);
            if let Some(o) = overrides.get(tid).or_else(|| t.os("pending_transaction_id").and_then(|id| overrides.get(id))).filter(|o| truthy(o)) {
                if o.t("category") {
                    cat = tax.normalise(o.os("category"));
                    src = "edit";
                    confirmed = true;
                    held = None;
                }
                if o.t("merchant_label") {
                    label_v = o.at("merchant_label").clone();
                }
                note = o.at("note").clone();
                tags = o.os("tags").and_then(|s| serde_json::from_str(s).ok()).unwrap_or_else(|| json!([]));
                if !o.at("reviewed").is_null() {
                    confirmed = o.t("reviewed");
                    held = held.map(|(c, s, _)| (c, s, confirmed));
                }
                reviewed = o.at("reviewed").clone();
            }
            Overlay { merchant: label_v, key, category: cat, source: src, note, tags, reviewed, confirmed, held }
        })
        .collect();
    // Where money only ever moves one way, the answer can only be about that.
    if decided.iter().any(|d| d.held.is_some()) {
        let sides: HashSet<(String, bool)> = decided.iter().zip(&txns).map(|(d, t)| (d.key.clone(), t.c("amount_cents") > Cents::ZERO)).collect();
        for (d, t) in decided.iter_mut().zip(&txns) {
            if let Some((c, s, ok)) = d.held.take().filter(|_| !sides.contains(&(d.key.clone(), t.c("amount_cents") <= Cents::ZERO))) {
                (d.category, d.source, d.confirmed) = (c, s, ok);
            }
        }
    }
    drop(names);
    drop(plaid);
    txns.into_iter()
        .zip(decided)
        .map(|(mut e, d)| {
            let replacement = e.t("pending").then(||posted.get(&(e.s("account_id").to_owned(),e.s("transaction_id").to_owned()))).flatten();
            let role = if replacement.is_some() { "superseded" } else { tax.role(&d.category) }.to_string();
            let vals = [d.merchant, Value::String(d.key), Value::String(d.category), Value::String(d.source.into()), d.note,
                        Value::Bool(d.confirmed), Value::String(role), d.tags, d.reviewed];
            py::set_tail(py::obj_mut(&mut e), OVERLAY_KEYS, vals);
            if let Some(id) = replacement {
                py::obj_mut(&mut e).insert("superseded_by".into(),json!(id));
            }
            e
        })
        .collect()
}

pub fn value_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True".into() } else { "False".into() },
        Value::Number(n) => n.as_i64().map_or_else(|| n.to_string(), |i| i.to_string()),
        other => other.to_string(),
    }
}

pub fn split_id(tid: &str, part: i64) -> String {
    format!("{tid}~{part}")
}

/// Each hold and the one charge the bank posted for it. What a person did to the hold counts for that charge.
pub fn posted_holds<'a>(posted: impl Iterator<Item = (&'a str, &'a str)>) -> HashMap<&'a str, &'a str> {
    let mut out: HashMap<&str, &str> = HashMap::new();
    for (hold, id) in posted {
        out.entry(hold).and_modify(|cur| if *cur != id { *cur = "" }).or_insert(id);
    }
    out.retain(|_, id| !id.is_empty());
    out
}

/// `overrides`: an answer given on the posted charge itself is newer than a split of its hold, and wins.
pub fn apply_splits(txns: Vec<Value>, splits: &py::FastIndexMap<String, Vec<Value>>, overrides: &py::FastIndexMap<String, Value>, tax: &Taxonomy) -> Result<Vec<Value>, Error> {
    if splits.is_empty() {
        return Ok(txns);
    }
    let live: HashSet<&str> = txns.iter().filter(|t| t.t("pending") && !t.t("superseded_by")).map(|t| t.s("transaction_id")).collect();
    let from_hold: HashMap<String, &Vec<Value>> = posted_holds(txns.iter().filter(|t| !t.t("pending"))
        .filter_map(|t| Some((t.os("pending_transaction_id")?, t.s("transaction_id")))))
        .into_iter()
        .filter(|(hold, id)| !live.contains(hold) && !overrides.get(*id).is_some_and(|o| o.t("category")))
        .filter_map(|(hold, id)| Some((id.to_owned(), splits.get(hold).filter(|ps| ps.iter().all(|p| p.s("source") != "receipt"))?)))
        .collect();
    let mut out = Vec::with_capacity(txns.len());
    for t in txns {
        let tid = t.s("transaction_id");
        let Some(parts) = splits.get(tid).or_else(|| from_hold.get(tid).copied()).filter(|ps| ps.len() >= 2) else {
            out.push(t);
            continue;
        };
        let amt = t.c("amount_cents");
        // Parts are stored as the charge's own direction, so a refund or coupon part is below zero.
        let total = py::sum(parts.iter().map(|p| p.c("amount_cents")))?;
        if total.0.abs() != amt.0.abs() {
            out.push(t);
            continue;
        }
        let mut ps: Vec<&Value> = parts.iter().collect();
        ps.sort_by_key(|p| p.i("part"));
        let sign = if (amt < Cents::ZERO) == (total < Cents::ZERO) { 1 } else { -1 };
        for p in ps {
            let cat = tax.normalise(p.os("category"));
            let mut e = t.clone();
            let tid = t.s("transaction_id").to_string();
            let eo = py::obj_mut(&mut e);
            eo.insert("transaction_id".into(), json!(split_id(&tid, p.i("part"))));
            eo.insert("split_of".into(), json!(tid));
            eo.insert("split_part".into(), p.at("part").clone());
            eo.insert("split_total_cents".into(), json!(amt));
            eo.insert("amount_cents".into(), json!(Cents(sign * p.i("amount_cents"))));
            eo.insert("role".into(), json!(if t.t("superseded_by") { "superseded" } else { tax.role(&cat) }));
            eo.insert("category".into(), json!(cat));
            eo.insert("category_source".into(), json!("split"));
            eo.insert("confirmed".into(), json!(if t.at("reviewed").is_null() { true } else { t.t("reviewed") }));
            eo.insert("receipt_id".into(), p.at("receipt_id").clone());
            out.push(e);
        }
    }
    Ok(out)
}

pub const RECEIPT_NOT_COUNTING: [&str; 2] = ["deleted", "duplicate"];
pub const LIVE_LINKS: [&str; 2] = ["linked", "pending_hint"];

pub fn receipt_counts(r: &Value) -> bool {
    let st = r.at("status").as_str();
    !st.is_some_and(|s| RECEIPT_NOT_COUNTING.contains(&s)) && !(st == Some("asked") && r.t("duplicate_of"))
}


fn cadence_of(intervals: &[i64]) -> Result<Option<(&'static str, i64)>, Error> {
    if intervals.is_empty() {
        return Ok(None);
    }
    let med = py::median(intervals.iter().copied())?.f();
    for (name, nominal, tol) in CADENCES {
        if (med - nominal as f64).abs() <= tol as f64 {
            let hits = intervals.iter().filter(|&&i| (i - nominal).abs() <= tol + 2).count();
            if hits as f64 >= 2f64.max(0.6 * intervals.len() as f64) {
                return Ok(Some((name, nominal)));
            }
        }
    }
    Ok(None)
}

fn bands<'t, 'a>(items: &[&'t Tx<'a>]) -> Vec<Vec<&'t Tx<'a>>> {
    let mut sorted: Vec<&Tx> = items.to_vec();
    sorted.sort_by_key(|x| Cents(x.amount.0.abs()));
    let mut out: Vec<Vec<&Tx>> = Vec::new();
    for t in sorted {
        let a = Cents(t.amount.0.abs());
        if let Some(last) = out.last_mut() {
            let prev = Cents(last.last().expect("band").amount.0.abs());
            if (a.0 as f64) <= prev.0 as f64 * 1.12 + 100.0 {
                last.push(t);
                continue;
            }
        }
        out.push(vec![t]);
    }
    for b in &mut out {
        b.sort_by(|x, y| x.date.cmp(y.date));
    }
    out
}

fn uniq_dates(items: &[&Tx]) -> Result<Vec<Day>, Error> {
    let mut ds = items.iter().map(|x| x.day()).collect::<Result<Vec<_>, _>>()?;
    ds.sort();
    let mut uniq: Vec<Day> = Vec::new();
    for d in ds {
        if uniq.last().is_none_or(|u| d.days_since(*u) > 2) {
            uniq.push(d);
        }
    }
    Ok(uniq)
}

fn price_change(items: &[&Tx]) -> Result<Value, Error> {
    let amts: Vec<Cents> = items.iter().filter(|t| !t.pending).map(|t| Cents(t.amount.0.abs())).collect();
    let n = amts.len();
    if n < 6 {
        return Ok(Value::Null);
    }
    let a = py::median(amts[n - 6..n - 3].iter().map(|c| c.0))?;
    let b = py::median(amts[n - 3..].iter().map(|c| c.0))?;
    if (b.f() - a.f()).abs() >= 200f64.max(0.1 * a.f()) {
        return Ok(json!({"from_cents": Cents(a.trunc()), "to_cents": Cents(b.trunc())}));
    }
    Ok(Value::Null)
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn series(key: &str, inflow: bool, items: &[&Tx], pend: &[Day], as_of: Day, min_occ: usize, band: bool) -> Result<Option<Value>, Error> {
    let mut items: Vec<&Tx> = items.to_vec();
    items.sort_by(|a, b| a.date.cmp(b.date));
    let uniq = uniq_dates(&items)?;
    if items.len() < min_occ || uniq.len() < min_occ {
        return Ok(None);
    }
    let intervals: Vec<i64> = uniq.windows(2).map(|w| w[1].days_since(w[0])).collect();
    let tail = &intervals[intervals.len().saturating_sub(8)..];
    let Some((name, nominal)) = cadence_of(tail)? else { return Ok(None) };
    let tol = CADENCES.iter().find(|c| c.0 == name).expect("cadence").2;
    let last8 = &items[items.len().saturating_sub(8)..];
    let amounts: Vec<Cents> = last8.iter().map(|x| Cents(x.amount.0.abs())).collect();
    let typical = Cents(py::median(amounts.iter().map(|c| c.0))?.trunc());
    let spread = *amounts.iter().max().expect("amounts") - *amounts.iter().min().expect("amounts");
    let variable = spread > Cents(1000) && spread.0 as f64 > 0.2 * typical.0 as f64;
    let lastt = *items.last().expect("items");
    let cat = lastt.v.at("category").clone();
    let role = lastt.role_of().into_owned();
    if variable && spread > Cents(5000) && spread.0 as f64 > 0.6 * typical.0 as f64 && !BILL_ROLES.contains(&role.as_str()) {
        return Ok(None);
    }
    let last = *uniq.last().expect("uniq");
    let active = (as_of.days_since(last) as f64) <= nominal as f64 * 1.5 + 7.0;
    let mut nxt = step(last, name)?;

    let (mut if_paid, mut unpaid_since) = (Obj::new(), Value::Null);
    let late = if inflow {
        while nxt < as_of && active {
            nxt = step(nxt, name)?;
        }
        false
    } else {
        if active {
            let mut payments = payments(&items, typical)?;
            let (edge, paid) = (add_days(as_of, -tol)?, *payments.last().expect("payment"));
            let first;
            (nxt, first) = next_unpaid(&payments, name, edge)?;
            if first < nxt {
                unpaid_since = json!(add_days(first, -tol)?.iso());
            }
            for pd in pend.iter().filter(|pd| pd.days_since(paid) > 2) {
                payments.push(*pd);
                if_paid.insert(pd.iso(), json!(next_unpaid(&payments, name, edge)?.0.iso()));
                payments.pop();
            }
        }
        active && nxt < as_of
    };
    let cat_s = cat.as_str();
    let kind = if inflow {
        if cat_s == Some("transfer.card_payment") {
            return Ok(None);
        }
        "income"
    } else if role == "debt" || cat_s == Some("transfer.card_payment") {
        "debt_payment"
    } else if BILL_ROLES.contains(&role.as_str()) || typical >= Cents(20000) {
        "bill"
    } else if SUBSCRIPTION_ROLES.contains(&role.as_str()) && matches!(name, "monthly" | "yearly") && typical < Cents(10000) && !variable {
        "subscription"
    } else if role == "discretionary" {
        "other"
    } else if matches!(name, "monthly" | "quarterly" | "yearly") {
        "bill"
    } else {
        "other"
    };
    if kind == "other" {
        return Ok(None);
    }
    let merchant = lastt.v.at("merchant");
    let skey = format!("{key}|{}", if inflow { "in" } else { "out" })
        + &if band { format!("@{}", py::round_half_even(typical.0 as f64 / 100.0)) } else { String::new() };
    let mult = match name {
        "weekly" => 52,
        "biweekly" => 26,
        "monthly" => 12,
        "quarterly" => 4,
        _ => 1,
    };
    let due_day = if let Some(day) = usual_day(&uniq, name, false)? {
        json!(day)
    } else if matches!(name, "monthly" | "quarterly" | "yearly") {
        let tail6 = &uniq[uniq.len().saturating_sub(6)..];
        json!(py::median(tail6.iter().map(|d| d.ymd().2 as i64))?.trunc())
    } else {
        Value::Null
    };
    Ok(Some(json!({
        "series_key": skey,
        "merchant": if band { json!(format!("{} ({} plan)", value_str(merchant), py::fmt_dollars(typical))) } else { merchant.clone() },
        "merchant_key": key,
        "category": cat,
        "role": role,
        "kind": kind,
        "cadence": name,
        "typical_cents": typical,
        "variable": variable,
        "first_seen": uniq[0].iso(),
        "last_seen": last.iso(),
        "next_expected": if active { json!(nxt.iso()) } else { Value::Null },
        "late": late,
        "occurrences": uniq.len(),
        "active": active,
        "account_id": lastt.v.at("account_id"),
        "yearly_cents": typical.checked_mul(mult)?,
        "price_change": price_change(&items)?,
        "due_day": due_day,
        "weekday": if matches!(name, "weekly" | "biweekly") { json!(last.weekday()) } else { Value::Null },
        "band": band,
        "unpaid_since": unpaid_since,
        "if_paid": if_paid,
        "member_ids": items.iter().map(|t| t.id).collect::<Vec<_>>(),
    })))
}

pub fn detect_recurring<'a>(txns: impl IntoIterator<Item = &'a Value> + Clone, as_of: Day) -> Result<Vec<Value>, Error> {
    let merged = merge_splits(txns)?;
    detect(&crate::tx::view(merged.iter().map(|t| &**t)), as_of)
}

pub fn detect(merged: &[Tx], as_of: Day) -> Result<Vec<Value>, Error> {
    Ok(detect_with_members(merged, as_of)?.0)
}

pub fn detect_with_members(merged: &[Tx], as_of: Day) -> Result<(Vec<Value>, Value), Error> {
    let min_occ = 3;
    let mut groups: py::FastIndexMap<(&str, bool), Vec<&Tx>> = py::FastIndexMap::default();
    let mut pending: HashMap<(&str, bool), Vec<Day>> = HashMap::new();
    for t in merged {
        let r = t.role_of();
        if r == "fees" || (r == "transfer" && t.v.at("category").as_str() != Some("transfer.card_payment")) {
            continue;
        }
        if t.v.get("merchant_key").is_none() {
            continue;
        }
        let gkey = (t.merchant_key, t.amount > Cents::ZERO);
        if t.pending {
            pending.entry(gkey).or_default().push(t.day()?);
            continue;
        }
        groups.entry(gkey).or_default().push(t);
    }
    let none: Vec<Day> = Vec::new();
    let mut out: Vec<Value> = Vec::new();
    for (&(key, inflow), items) in &groups {
        let pend = pending.get(&(key, inflow)).unwrap_or(&none);
        let whole = series(key, inflow, items, pend, as_of, min_occ, false)?;
        let newest = *py::max_by(items, |x| x.date).expect("items");
        if !inflow && newest.role_of() == "subscription" {
            let mut bs = Vec::new();
            for b in bands(items) {
                if uniq_dates(&b)?.len() >= min_occ {
                    bs.push(b);
                }
            }
            if bs.len() >= 2 || (whole.is_none() && !bs.is_empty()) {
                let mut found = Vec::new();
                for b in &bs {
                    if let Some(s) = series(key, inflow, b, pend, as_of, min_occ, true)? {
                        found.push(s);
                    }
                }
                if found.len() == 1 {
                    let o = py::obj_mut(&mut found[0]);
                    o.insert("series_key".into(), json!(format!("{key}|out")));
                    o.insert("merchant".into(), newest.v.at("merchant").clone());
                    o.insert("band".into(), json!(false));
                }
                if !found.is_empty() {
                    out.extend(found);
                    continue;
                }
            }
        }
        if let Some(w) = whole {
            out.push(w);
        }
    }
    pay_pending(&mut out, &merged.iter().filter(|t| t.pending).collect::<Vec<_>>(), as_of)?;
    out.sort_by(|a, b| {
        let ka = (!a.t("active"), a.at("next_expected").as_str().filter(|s| !s.is_empty()).unwrap_or("9999"), -a.c("typical_cents"));
        let kb = (!b.t("active"), b.at("next_expected").as_str().filter(|s| !s.is_empty()).unwrap_or("9999"), -b.c("typical_cents"));
        ka.cmp(&kb)
    });
    let mut members = Obj::new();
    for row in &mut out {
        let key = row.s("series_key").to_owned();
        members.insert(key, py::obj_mut(row).remove("member_ids").expect("detector membership"));
    }
    Ok((out, Value::Object(members)))
}


type Counter<V = Cents> = py::FastIndexMap<String, V>;

pub trait Tally: Copy {
    fn plus(self, o: Self) -> Result<Self, Error>;
}

impl Tally for Cents {
    fn plus(self, o: Self) -> Result<Self, Error> {
        py::add(self, o)
    }
}

impl Tally for i64 {
    fn plus(self, o: Self) -> Result<Self, Error> {
        Ok(self.checked_add(o).ok_or(money_core::CentsOverflow)?)
    }
}

fn bump<V: Tally>(m: &mut Counter<V>, k: &str, v: V) -> Result<(), Error> {
    match m.get_mut(k) {
        Some(x) => *x = x.plus(v)?,
        None => {
            m.insert(k.to_string(), v);
        }
    }
    Ok(())
}

pub fn rollup<V: Tally>(leaf: &Counter<V>, tax: &Taxonomy) -> Result<Counter<V>, Error> {
    let mut out = Counter::default();
    for (nid, v) in leaf {
        let anc = tax.ancestors(nid);
        if anc.is_empty() {
            bump(&mut out, nid, *v)?;
        } else {
            for a in anc {
                bump(&mut out, a, *v)?;
            }
        }
    }
    Ok(out)
}

/// The months from the first transaction to today, oldest first: at most the newest 120.
pub fn month_range(txns: &[Tx], as_of: Day) -> Result<Vec<String>, Error> {
    let first = txns.iter().map(|t| py::head(t.date, 7)).min();
    let mut m = as_of.month();
    let mut out = vec![m.clone()];
    while out.len() < 120 && first.is_some_and(|f| f < m.as_str()) {
        m = prev_month(&m)?;
        out.push(m.clone());
    }
    out.reverse();
    Ok(out)
}

fn day_of_month(d: &str) -> Result<i64, Error> {
    let b = d.as_bytes();
    if b.len() >= 10 && b[..8].is_ascii() && b[8].is_ascii_digit() && b[9].is_ascii_digit() {
        return Ok(((b[8] - b'0') * 10 + (b[9] - b'0')) as i64);
    }
    py::int_str(py::slice(d, 8, Some(10)))
}

fn counter_json(c: &Counter) -> Value {
    Value::Object(c.iter().map(|(k, v)| (k.clone(), json!(v))).collect())
}

fn med_opt(vals: &[Cents]) -> Result<Value, Error> {
    Ok(if vals.len() >= 2 { json!(Cents(py::median(vals.iter().map(|c| c.0))?.trunc())) } else { Value::Null })
}

pub fn true_spend(txns: &[Tx], tax: &Taxonomy, as_of: Day) -> Result<Value, Error> {
    let typical_months = 6;
    let months = month_range(txns, as_of)?;
    let cur = as_of.month();
    let day = as_of.ymd().2 as i64;
    let days = days_in_month(&cur)?;
    let idx: HashMap<&str, usize> = months.iter().enumerate().map(|(i, m)| (m.as_str(), i)).collect();
    let mut leaf: Vec<Counter> = vec![Counter::default(); months.len()];
    let mut leaf_to_day: Vec<Counter> = vec![Counter::default(); months.len()];
    let mut counts: Vec<Counter<i64>> = vec![Counter::default(); months.len()];
    let (mut income, mut transfers, mut pending) = (Counter::default(), Counter::default(), Counter::default());
    let mut cur_charges: Vec<(&str, Cents)> = Vec::new();
    let mut older = Counter::default(); // spending before the first listed month: only in the all-time totals
    for t in txns {
        let d = t.date;
        let m = month_of(d);
        let role = t.role_with(tax);
        let amt = t.amount;
        let Some(&mi) = idx.get(m) else {
            if m < months[0].as_str() && role != "income" && role != "transfer" && t.spend {
                bump(&mut older, t.category, py::neg(amt)?)?;
            }
            continue;
        };
        if role == "income" {
            bump(&mut income, m, amt)?;
        } else if role == "transfer" {
            bump(&mut transfers, m, amt)?;
        } else if t.spend {
            let cat = t.category;
            bump(&mut leaf[mi], cat, py::neg(amt)?)?;
            bump(&mut counts[mi], cat, 1)?;
            if day_of_month(d)? <= day {
                bump(&mut leaf_to_day[mi], cat, py::neg(amt)?)?;
            }
            if t.pending {
                bump(&mut pending, m, py::neg(amt)?)?;
            }
            if m == cur && amt < Cents::ZERO {
                cur_charges.push((t.category, py::neg(amt)?));
            }
        }
    }
    let by_month: Vec<Counter> = leaf.iter().map(|l| rollup(l, tax)).collect::<Result<_, _>>()?;
    let older = rollup(&older, tax)?;
    let ci = idx[cur.as_str()];
    let count_cur = rollup(&counts[ci], tax)?;
    let full: Vec<usize> = (0..months.len()).filter(|&i| months[i] < cur).collect();
    let last_full = full.last().copied();
    let recent3: Vec<usize> = full[full.len().saturating_sub(3)..].to_vec();
    let mut cand = Vec::new();
    for &i in &full[full.len().saturating_sub(typical_months)..] {
        if py::sum(by_month[i].values().copied())? != Cents::ZERO {
            cand.push(i);
        }
    }
    let n_rows: Vec<i64> = cand.iter().map(|&i| counts[i].values().sum()).collect();
    let floor = if cand.len() >= 3 { 0.35 * py::median(n_rows.iter().copied())?.f() } else { 0.0 };
    let thin: Vec<usize> = cand.iter().zip(&n_rows).filter(|(_, n)| (**n as f64) < floor).map(|(i, _)| *i).collect();
    let typ_src: Vec<usize> = cand.iter().copied().filter(|i| !thin.contains(i)).collect();
    let mut to_day: HashMap<usize, Counter> = HashMap::new();
    for &i in &typ_src {
        to_day.insert(i, rollup(&leaf_to_day[i], tax)?);
    }
    let get = |c: &Counter, k: &str| c.get(k).copied().unwrap_or(Cents::ZERO);
    let mut nodes = Obj::new();
    let mut node_typical: HashMap<String, Option<Cents>> = HashMap::new();
    for nid in tax.walk(None) {
        let vals: Vec<Cents> = typ_src.iter().map(|&i| get(&by_month[i], &nid)).collect();
        let typical = if vals.len() >= 2 { Some(Cents(py::median(vals.iter().map(|c| c.0))?.trunc())) } else { None };
        let this = get(&by_month[ci], &nid);
        let avg3 = if recent3.is_empty() {
            Value::Null
        } else {
            let s = py::sum(recent3.iter().map(|&i| get(&by_month[i], &nid)))?;
            json!(Cents((s.0 as f64 / recent3.len() as f64).trunc() as i64))
        };
        let role = tax.role(&nid);
        let ttd = if vals.len() >= 2 && FLEX_ROLES.contains(&role) {
            json!(Cents(py::median(typ_src.iter().map(|i| get(&to_day[i], &nid).0))?.trunc()))
        } else {
            Value::Null
        };
        node_typical.insert(nid.clone(), typical);
        nodes.insert(nid.clone(), json!({
            "id": nid, "label": tax.label(&nid), "path": tax.path(&nid), "role": role, "depth": tax.depth(&nid),
            "parent_id": tax.nodes[&nid].at("parent_id"),
            "this_month_cents": this, "this_month_count": count_cur.get(&nid).copied().unwrap_or(0),
            "last_full_cents": last_full.map_or(Value::Null, |i| json!(get(&by_month[i], &nid))),
            "avg3_cents": avg3, "typical_cents": typical, "typical_months": vals.len(),
            "typical_to_day_cents": ttd,
            "vs_typical_cents": match typical { Some(t) => json!(py::sub(this, t)?), None => Value::Null },
            "all_time_cents": py::sum(by_month.iter().chain([&older]).map(|b| get(b, &nid)))?,
        }));
    }
    let top = |c: &Counter| -> Result<Cents, Error> {
        py::sum(c.iter().filter(|(n, _)| tax.depth(n) == 0 && OUTFLOW_ROLES.contains(&tax.role(n))).map(|(_, v)| *v))
    };
    let spend_total = top(&by_month[ci])?;
    let typ_total_vals: Vec<Cents> = typ_src.iter().map(|&i| top(&by_month[i])).collect::<Result<_, _>>()?;
    let typ_income: Vec<Cents> = typ_src.iter().map(|&i| get(&income, &months[i])).collect();
    // A single charge this big is a one-off: it counts once instead of being stretched across the month
    // (a $2,000 purchase on day 3 is not $20,000 of spending by month end).
    let is_flex = |b: &str| OUTFLOW_ROLES.contains(&tax.role(b)) && !BILL_LIKE_ROLES.contains(&tax.role(b));
    let typ_flex = py::sum(tax.buckets().iter().filter(|b| is_flex(b)).map(|b| node_typical.get(b).copied().flatten().unwrap_or(Cents::ZERO)))?;
    let one_off_floor = Cents(ONE_OFF_FLOOR_CENTS.max(typ_flex.0.div_euclid(5)));
    let (mut one_leaf, mut one_n): (Counter, Counter<i64>) = (Counter::default(), Counter::default());
    for &(cat, c) in &cur_charges {
        if c >= one_off_floor {
            bump(&mut one_leaf, cat, c)?;
            bump(&mut one_n, cat, 1)?;
        }
    }
    let (one_by, one_count) = (rollup(&one_leaf, tax)?, rollup(&one_n, tax)?);
    let (mut fixed_part, mut flex_part, mut one_off_cents, mut one_off_n) = (Cents::ZERO, Cents::ZERO, Cents::ZERO, 0i64);
    for b in tax.buckets() {
        let role = tax.role(&b);
        if !OUTFLOW_ROLES.contains(&role) {
            continue;
        }
        let this = get(&by_month[ci], &b);
        if BILL_LIKE_ROLES.contains(&role) {
            let typ = node_typical.get(&b).copied().flatten().unwrap_or(Cents::ZERO);
            fixed_part = py::add(fixed_part, this.max(typ))?;
        } else {
            let one = get(&one_by, &b).min(this.max(Cents::ZERO));
            let regular = py::sub(this, one)?;
            flex_part = py::add(flex_part, py::add(Cents(((regular.0 as f64 * days as f64) / day as f64).trunc() as i64), one)?)?;
            one_off_cents = py::add(one_off_cents, one)?;
            one_off_n += one_count.get(&b).copied().unwrap_or(0);
        }
    }
    let one_off_basis = if one_off_n != 0 {
        format!("; {one_off_n} charge{} of {} or more ({}) counted once, not spread over the month",
            if one_off_n > 1 { "s" } else { "" }, py::fmt_dollars(one_off_floor), py::fmt_dollars(one_off_cents))
    } else {
        format!("; any single charge of {} or more counts once", py::fmt_dollars(one_off_floor))
    };
    let names = |v: &[usize]| -> Vec<String> { v.iter().map(|&i| months[i].clone()).collect() };
    let thin_names = names(&thin);
    let n_typ = typ_src.len();
    let typical_basis = if n_typ >= 2 {
        format!("median of the last {n_typ} full months with activity")
            + &if thin_names.is_empty() { String::new() } else { format!(" ({} left out: too little data that month)", thin_names.join(", ")) }
    } else {
        "not enough full months yet".to_string()
    };
    let per = |c: &Counter| Value::Object(months.iter().map(|m| (m.clone(), json!(get(c, m)))).collect());
    let counters = |v: &[Counter]| Value::Object(months.iter().zip(v).map(|(m, b)| (m.clone(), counter_json(b))).collect());
    let moved = [
        ("by_month", counters(&by_month)), ("own_by_month", counters(&leaf)), ("income_by_month", per(&income)),
        ("transfers_by_month", per(&transfers)), ("pending_by_month", per(&pending)), ("nodes", Value::Object(nodes)),
    ];
    let mut out = json!({
        "months": null, "current": cur, "last_full": last_full.map(|i| months[i].clone()), "typical_from": names(&typ_src),
        "thin_months": thin_names, "recent3": names(&recent3),
        "by_month": null, "own_by_month": null, "income_by_month": null, "transfers_by_month": null, "pending_by_month": null,
        "nodes": null,
        "totals": {
            "this_month_cents": spend_total, "day": day, "days": days,
            "projection_cents": py::add(fixed_part, flex_part)?,
            "projection_parts": {"bills_cents": fixed_part, "flexible_cents": flex_part},
            "typical_cents": med_opt(&typ_total_vals)?,
            "typical_income_cents": med_opt(&typ_income)?,
            "last_full_cents": match last_full { Some(i) => json!(top(&by_month[i])?), None => Value::Null },
            "income_this_month_cents": get(&income, &cur),
        },
        "basis": {
            "this_month": format!("posted and pending charges dated {cur}, refunds netted, transfers excluded"),
            "typical": typical_basis,
            "typical_to_day": if n_typ >= 2 { format!("median of what the last {n_typ} full months had spent by day {day}") } else { "not enough full months yet".to_string() },
            "avg3": if recent3.is_empty() { "no full month yet".to_string() } else { format!("average of {} full months", recent3.len()) },
            "projection": format!("fixed bills, subscriptions and debt payments at their typical month (or what is already paid, if more) + flexible spending so far ÷ {day} days × {days} days{one_off_basis}: an estimate"),
        },
    });
    let o = py::obj_mut(&mut out);
    for (k, v) in moved {
        o.insert(k.into(), v);
    }
    o.insert("months".into(), Value::Array(months.into_iter().map(Value::String).collect()));
    Ok(out)
}


pub fn daily_balances(current: Cents, txns: &[&Tx], as_of: Day, days: usize, credit: bool) -> Result<Vec<(Day, Cents)>, Error> {
    let sign = if credit { -1 } else { 1 };
    let mut by_day: HashMap<Day, Cents> = HashMap::new();
    for t in txns {
        if t.pending {
            continue;
        }
        let d = t.day()?;
        let e = by_day.entry(d).or_insert(Cents::ZERO);
        *e = py::add(*e, t.amount)?;
    }
    let mut out = Vec::with_capacity(days);
    let mut bal = current;
    let mut d = as_of;
    for _ in 0..days {
        out.push((d, bal));
        bal = py::sub(bal, Cents(sign * by_day.get(&d).copied().unwrap_or(Cents::ZERO).0))?;
        d = add_days(d, -1)?;
    }
    out.reverse();
    Ok(out)
}

pub fn dollar_account(a: &Value) -> bool {
    !a.t("currency_excluded") && a.get("currency").is_none_or(|c| c == "USD")
}

pub fn has_dollar_balance(a: &Value) -> bool {
    dollar_account(a) && !a.at("current_cents").is_null()
}

fn spendable(a: &Value) -> Cents {
    if !dollar_account(a) { return Cents::ZERO; }
    if a.at("available_cents").is_null() { a.c("current_cents") } else { a.c("available_cents") }
}

pub fn checking_accounts(accounts: &[Value]) -> Vec<&Value> {
    accounts.iter().filter(|a| a.s("type") == "depository" && a.s("subtype") == "checking").collect()
}

fn moved_in(v: &Value, within: impl Fn(Day) -> bool) -> bool {
    match v.as_str() {
        Some("paid") => true,
        Some(s) if !s.is_empty() && !py::str_isdigit(s.trim_start_matches(['+', '-'])) => py::day10(s).is_ok_and(within),
        _ => false,
    }
}

pub fn safe_to_spend(accounts: &[Value], recurring: &[Value], as_of: Day, projection: &Projection, payday_hint: Option<Day>,
                     next_payday: Option<Day>, payday_source: Option<&str>) -> Result<Value, Error> {
    let columns = next_payday.is_some();
    let checking = checking_accounts(accounts);
    let excluded: Vec<_> = checking.iter().filter(|a| !has_dollar_balance(a)).map(|a| a.at("account_id").clone()).collect();
    let account_ids: Vec<_> = checking.iter().filter(|a| has_dollar_balance(a)).map(|a| a.at("account_id")).collect();
    // Without an available balance the bank still counts a pending bill's money as there.
    let bare: HashSet<_> =
        checking.iter().filter(|a| has_dollar_balance(a) && a.at("available_cents").is_null()).map(|a| a.s("account_id")).collect();
    let pending = recurring
        .iter()
        .filter(|r| r.s("kind") != "income" && counts_as_due(r) && r.t("pending_charge"))
        .map(|r| r.at("pending_charge"))
        .filter(|p| bare.contains(p.s("account_id")));
    let available = py::sub(
        py::sum(checking.iter().filter(|a| has_dollar_balance(a)).map(|a| spendable(a)))?,
        py::sum(pending.map(|p| p.c("amount_cents")))?,
    )?;
    let mut incomes: Vec<&Value> =
        recurring.iter().filter(|r| r.s("kind") == "income" && r.t("active") && r.t("next_expected")).collect();
    incomes.sort_by_key(|r| -r.c("typical_cents"));
    let mut payday = match incomes.first() {
        Some(r) => Some(py::day_of(r.at("next_expected"))?),
        None => payday_hint,
    };
    if next_payday.is_some() {
        payday = next_payday;
    }
    let horizon = match payday {
        Some(p) => p.max(as_of),
        None => add_days(as_of, 14)?,
    };
    let source = payday_source.or(if !incomes.is_empty() { Some("deposits") } else if payday_hint.is_some() { Some("calendar") } else { None });
    let checking_ids: HashSet<&str> = checking.iter().map(|a| a.s("account_id")).collect();
    let mut by_id: IndexMap<&str, &Value> = IndexMap::new();
    for a in accounts {
        by_id.insert(a.s("account_id"), a);
    }
    let mut left: HashMap<&str, Cents> = HashMap::new();
    for (aid, a) in &by_id {
        if a.s("type") == "depository" && !checking_ids.contains(aid) && dollar_account(a) {
            left.insert(aid, spendable(a).max(Cents::ZERO));
        }
    }
    let mut items: Vec<Value> = Vec::new();
    let mut estimates = 0;
    let within = |x: Day| match payday {
        Some(p) if p > as_of => x < p,
        _ => x <= horizon,
    };
    for o in &projection.occurrences {
        let kind_ok = matches!(o.at("kind").as_str(), Some("bill" | "subscription" | "debt_payment"));
        let checking_ok = o.get("checking").is_none_or(truthy);
        if !kind_ok || !checking_ok {
            continue;
        }
        let d = py::day_of(o.at("date"))?;
        if o.has("column") {
            if o.at("column").as_str() != Some("current") {
                continue;
            }
            if !columns && !(o.t("late") || within(d) || moved_in(o.at("paycheck"), within)) {
                continue;
            }
        } else if !(o.t("late") || (as_of <= d && within(d))) {
            continue;
        }
        let full = o.c("amount_cents");
        let mut basis = if o.t("basis") { o.s("basis").to_string() } else { "projected".to_string() };
        let mut covered = Cents::ZERO;
        let aid = o.s("account_id");
        if let Some(l) = o.at("account_id").as_str().and_then(|_| left.get_mut(aid)) {
            covered = full.min(*l);
            *l = py::sub(*l, covered)?;
            let other = by_id[aid].at("subtype");
            let other = if truthy(other) { value_str(other) } else { "other account".to_string() };
            basis += &format!("; paid from {other}");
            basis += &if covered != Cents::ZERO { format!(", which already holds {} of it", py::fmt_dollars(covered)) } else { ", so checking has to fund it".into() };
        }
        let mut it = json!({"merchant": o.at("label"), "date": o.at("date"), "amount_cents": if o.at("amount_cents").is_null() { Value::Null } else { json!(py::sub(full, covered)?) }, "bill_cents": o.at("amount_cents"),
            "covered_cents": covered, "late": o.t("late"), "estimate": o.t("estimate"), "basis": basis, "orig_date": o.at("orig_date"),
            "rules": if o.t("rules") { o.at("rules").clone() } else { json!([]) }});
        let io = py::obj_mut(&mut it);
        if o.at("source").as_str() == Some("detected") {
            io.insert("series_key".into(), o.at("key").clone());
        } else {
            io.insert("bill_id".into(), o.at("bill_id").clone());
            io.insert("keyed".into(), json!(o.at("source").as_str() == Some("keyed")));
        }
        if it.t("estimate") {
            estimates += 1;
        }
        items.push(it);
    }
    items.sort_by(|a, b| a.s("date").cmp(b.s("date")));
    let bills = py::sum(items.iter().map(|x| x.c("amount_cents")))?;
    let unknown = items.iter().filter(|x| x.at("amount_cents").is_null()).count();
    let known_safe = py::sub(available, bills)?;
    let complete = !account_ids.is_empty() && excluded.is_empty() && unknown == 0;
    let basis = if checking.is_empty() {
        "no checking account".to_string()
    } else {
        format!("available balance on checking, minus every bill expected before the next payday{}",
                if estimates > 0 { " (incl. estimates from your list)" } else { "" })
    };
    Ok(json!({
        "complete":complete, "unknown_bills_count":unknown, "account_ids":account_ids, "excluded_account_ids":excluded,
        "known_safe_cents":known_safe, "safe_cents":complete.then_some(known_safe), "available_cents":available,
        "bills_cents":bills, "bills_count":items.len(), "estimates":estimates, "until":horizon.iso(),
        "payday_known":payday.is_some(), "payday_source":source, "bills":items, "basis":basis,
    }))
}

#[test]
fn safe_to_spend_requires_checking_and_identifies_contributors() {
    let savings = json!({"account_id":"s","type":"depository","subtype":"savings","current_cents":200000});
    let checking = json!({"account_id":"c","type":"depository","subtype":"checking","current_cents":3000});
    let safe = |a: &[Value]| safe_to_spend(a, &[], Day::parse_iso("2030-06-15").unwrap(),
        &Projection::default(), None, None, None).unwrap();
    for accounts in [vec![savings.clone()], vec![]] {
        let s = safe(&accounts);
        assert_eq!(s["safe_cents"], Value::Null);
        assert_eq!(s["complete"], false);
        assert_eq!(s["account_ids"], json!([]));
        assert!(s.s("basis").contains("checking"));
    }
    let missing = json!({"account_id":"m","type":"depository","subtype":"checking","current_cents":null,"currency":"USD"});
    let euro = json!({"account_id":"e","type":"depository","subtype":"checking","current_cents":2000,"currency":"EUR"});
    let partial = safe(&[checking.clone(), missing, euro]);
    assert_eq!(partial["account_ids"], json!(["c"]));
    assert_eq!(partial["excluded_account_ids"], json!(["m", "e"]));
    assert_eq!(partial["known_safe_cents"], 3000);
    assert_eq!(partial["safe_cents"], Value::Null);
    assert_eq!(partial["complete"], false);
    let s = safe(&[savings, checking]);
    assert_eq!(s["safe_cents"], 3000);
    assert_eq!(s["account_ids"], json!(["c"]));
    assert_eq!(s["complete"], true);
}
