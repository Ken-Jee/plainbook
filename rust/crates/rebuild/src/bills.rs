use crate::Error;
use crate::engine;
use crate::py::{self, Obj, Py, truthy};
use crate::tx::Tx;
use money_core::{Cents, Day};
use serde_json::{Value, json};
use foldhash::{HashMap, HashMapExt, HashSet, HashSetExt};

const STOP: [&str; 18] = [
    "the", "and", "of", "card", "bill", "inc", "llc", "co", "com", "payment", "pmt", "insurance", "internet", "water", "electricity",
    "electric", "car", "auto",
];
pub const KEYED_CADENCES: [&str; 5] = ["weekly", "biweekly", "monthly", "quarterly", "yearly"];
pub const KEYED_KINDS: [&str; 2] = ["subscription", "bill"];
pub const BILL_KINDS: [&str; 3] = ["bill", "subscription", "debt_payment"];

pub fn yearly_factor(c: &str) -> Option<i64> {
    match c {
        "weekly" => Some(52),
        "biweekly" => Some(26),
        "monthly" => Some(12),
        "quarterly" => Some(4),
        "yearly" => Some(1),
        _ => None,
    }
}

pub(crate) fn pay_tol(c: &str) -> i64 {
    match c {
        "weekly" => 2,
        "biweekly" => 3,
        "monthly" => 5,
        "quarterly" => 10,
        _ => 20,
    }
}

pub fn pystr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => match n.as_i64() {
            Some(i) => i.to_string(),
            None => {
                let f = n.as_f64().unwrap_or(0.0);
                if f.fract() == 0.0 && f.abs() < 1e16 { format!("{f:.1}") } else { format!("{f}") }
            }
        },
        other => other.to_string(),
    }
}

pub fn pyint(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Number(n) => match n.as_i64() {
            Some(i) => Ok(i),
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.is_nan() {
                    Err(Error::Py("ValueError"))
                } else if f.is_infinite() {
                    Err(Error::Py("OverflowError"))
                } else {
                    Ok(f.trunc() as i64)
                }
            }
        },
        Value::Bool(b) => Ok(*b as i64),
        Value::String(s) => py::int_str(s),
        _ => Err(Error::Py("TypeError")),
    }
}

pub fn on_or_absent(b: &Value, k: &str) -> bool {
    b.get(k).is_none_or(truthy)
}

fn splitlines(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut it = text.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        if matches!(c, '\n' | '\r' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}') {
            out.push(&text[start..i]);
            let mut end = i + c.len_utf8();
            if c == '\r' && let Some(&(j, '\n')) = it.peek() {
                it.next();
                end = j + 1;
            }
            start = end;
        }
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

fn first_amount(a: &str) -> Option<String> {
    let cs: Vec<char> = a.chars().collect();
    let dec = |c: char| py::decimal(c).is_some();
    let i = cs.iter().position(|&c| dec(c))?;
    let mut j = i;
    while j < cs.len() && dec(cs[j]) {
        j += 1;
    }
    if j + 1 < cs.len() && cs[j] == '.' && dec(cs[j + 1]) {
        j += 1;
        while j < cs.len() && dec(cs[j]) {
            j += 1;
        }
    }
    Some(cs[i..j].iter().map(|&c| py::decimal(c).map_or(c, |d| char::from(b'0' + d as u8))).collect())
}

pub fn parse_list(text: &str) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for raw in splitlines(text) {
        let line = py::strip(raw);
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let parts: Vec<&str> = line.split('|').map(py::strip).collect();
        if parts.len() < 2 {
            continue;
        }
        let day = if py::str_isdigit(parts[0]) { json!(py::int_str(parts[0])?) } else { Value::Null };
        let mut amt = Value::Null;
        let mut approx = false;
        if parts.len() > 2 && !parts[2].is_empty() {
            let a = parts[2].replace(['$', ','], "");
            approx = a.contains('~') || a.to_lowercase().contains("about");
            if let Some(m) = first_amount(&a) {
                let f: f64 = m.parse().map_err(|_| Error::Py("ValueError"))?;
                let x = f * 100.0;
                if x.is_infinite() {
                    return Err(Error::Py("OverflowError"));
                }
                amt = json!(Cents(py::round_half_even(x)));
            }
        }
        out.push(json!({"due_day": day, "label": parts[1], "amount_cents": amt, "variable": approx,
            "note": if parts.len() > 3 { json!(parts[3]) } else { Value::Null }}));
    }
    Ok(out)
}

pub fn tokens(s: &str) -> HashSet<String> {
    let low = s.to_lowercase();
    low.split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit()))
        .filter(|w| w.len() >= 3 && !STOP.contains(w))
        .map(str::to_string)
        .collect()
}

pub(crate) fn bill_kind(s: &Value) -> bool {
    s.at("kind").as_str().is_some_and(|k| BILL_KINDS.contains(&k))
}

pub fn match_bill(bill: &Value, series: &[Value], merchant_text: &py::FastIndexMap<String, String>) -> (Option<usize>, &'static str) {
    if matches!(bill.s("paid_from"), "card" | "elsewhere") {
        return (None, "none");
    }
    let toks = tokens(bill.s("label"));
    let amt = bill.at("amount_cents");
    let amt_i = if truthy(amt) { Some(Cents(amt.as_i64().unwrap_or(0))) } else { None };
    let mut best: Option<(usize, (i64, i64, Cents))> = None;
    for (i, s) in series.iter().enumerate() {
        if !bill_kind(s) {
            continue;
        }
        let mk = s.s("merchant_key");
        let text = format!("{} {}", merchant_text.get(mk).map_or("", String::as_str), mk);
        let st = tokens(&text);
        let mut overlap = toks.intersection(&st).count() as i64;
        if overlap == 0 {
            overlap = toks
                .iter()
                .map(|t| {
                    st.iter().filter(|w| (w.starts_with(t.as_str()) || t.starts_with(w.as_str())) && t.len().min(w.len()) >= 4).count()
                })
                .sum::<usize>() as i64;
        }
        if overlap == 0 {
            continue;
        }
        let score = (overlap, s.t("active") as i64, amt_i.map_or(Cents::ZERO, |a| Cents(-(s.c("typical_cents") - a).0.abs())));
        if best.as_ref().is_none_or(|(_, b)| score > *b) {
            best = Some((i, score));
        }
    }
    if let Some((i, _)) = best {
        return (Some(i), "name");
    }
    if bill.t("amount_cents") && bill.t("due_day") {
        let ba = bill.c("amount_cents");
        let bd = bill.i("due_day");
        for (i, s) in series.iter().enumerate() {
            if !bill_kind(s) || s.at("due_day").is_null() || !s.t("active") {
                continue;
            }
            let amt_ok = ((s.c("typical_cents") - ba).0.abs() as f64) <= 200f64.max(0.1 * ba.0 as f64);
            let dd = (s.i("due_day") - bd).abs();
            if amt_ok && dd.min(31 - dd) <= 3 {
                return (Some(i), "amount+day");
            }
        }
    }
    (None, "none")
}

#[derive(Clone, Debug, Default)]
pub struct BillsRecon {
    pub bills: Vec<Value>,
    pub unlisted: Vec<usize>,
    pub unmatched: Vec<usize>,
}

impl BillsRecon {
    pub fn into_value(self, series: &[Value]) -> Value {
        let unlisted = self.unlisted.iter().map(|&i| series[i].clone()).collect();
        let unmatched = self.unmatched.iter().map(|&i| self.bills[i].clone()).collect();
        let fields = [("bills", Value::Array(self.bills)), ("unlisted_series", Value::Array(unlisted)), ("unmatched_bills", Value::Array(unmatched))];
        Value::Object(fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }
}

pub fn is_keyed(b: &Value) -> bool {
    b.t("kind") || b.t("next_date") || b.t("cadence")
}

pub fn cadence_of(b: &Value) -> &str {
    match b.at("cadence").as_str() {
        Some(c) if KEYED_CADENCES.contains(&c) => c,
        _ => "monthly",
    }
}

/// A bill or debt payment the bank shows that counts toward the bills total.
pub fn bank_bill(r: &Value) -> bool {
    matches!(r.s("kind"), "bill" | "debt_payment") && r.t("active") && on_or_absent(r, "counted")
}

/// A bill you added that the bank doesn't show, still running. A bill the bank shows counts once, as the bank's.
pub fn added_bill(b: &Value, today: &str) -> bool {
    let ends = b.s("ends_on").get(..10).unwrap_or(b.s("ends_on"));
    !b.t("matched") && on_or_absent(b, "active") && !b.t("ended") && b.s("kind") != "subscription" && !(!ends.is_empty() && ends < today)
}

/// The one bills total every screen and the agent tool list_bills show: bank bills plus bills you added, a month.
pub fn bills_total(bank: &[&Value], added: &[&Value]) -> Value {
    let yearly: i64 = bank.iter().map(|r| r.i("yearly_cents")).sum::<i64>()
        + added.iter().filter(|b| !b.at("amount_cents").is_null()).map(|b| b.i("amount_cents") * yearly_factor(cadence_of(b)).unwrap_or(12)).sum::<i64>();
    json!({"monthly_cents": yearly.div_euclid(12), "yearly_cents": yearly, "count": bank.len() + added.len(), "added_count": added.len(),
           "unknown_count": added.iter().filter(|b| b.at("amount_cents").is_null()).count()})
}

pub(crate) fn set(o: &mut Obj, k: &str, v: Value) {
    o.insert(k.to_string(), v);
}

pub fn reconcile_bills(bill_rows: &[Value], series: &[Value], merchant_text: &py::FastIndexMap<String, String>) -> Result<BillsRecon, Error> {
    let mut by_key: HashMap<&str, usize> = HashMap::new();
    for (i, s) in series.iter().enumerate() {
        if let Some(k) = s.at("series_key").as_str() {
            by_key.insert(k, i);
        }
    }
    let skey = |s: &Value| s.at("series_key").as_str().map(str::to_string);
    let mut matched_keys: HashSet<String> = HashSet::new();
    for b in bill_rows {
        if let Some(k) = b.at("series_key").as_str()
            && by_key.get(k).is_some_and(|&i| series[i].t("active")) {
                matched_keys.insert(k.to_string());
            }
    }
    let mut keyed_claim: HashMap<usize, usize> = HashMap::new();
    let mut keyed_taken: HashSet<String> = HashSet::new();
    for (bi, b) in bill_rows.iter().enumerate() {
        if b.t("match_key")
            && !b.t("series_key")
            && is_keyed(b)
            && let Some(si) = series_for_key(b.at("match_key"), series, b.at("amount_cents"), |x| {
                !skey(x).is_some_and(|k| keyed_taken.contains(&k))
            })
        {
            keyed_claim.insert(bi, si);
            if let Some(k) = skey(&series[si]) {
                keyed_taken.insert(k);
            }
        }
    }
    let mut out: Vec<Value> = Vec::new();
    for (bi, b) in bill_rows.iter().enumerate() {
        let mut s: Option<usize> = if b.t("series_key") { b.at("series_key").as_str().and_then(|k| by_key.get(k).copied()) } else { None };
        let mut how: &str;
        if s.is_none() && !b.t("series_key") && b.t("match_key") {
            s = if is_keyed(b) {
                keyed_claim.get(&bi).copied()
            } else {
                series_for_key(b.at("match_key"), series, b.at("amount_cents"), |x| !skey(x).is_some_and(|k| matched_keys.contains(&k)))
            };
            how = if s.is_some() { "key" } else { "none" };
        } else if s.is_none() && !b.t("series_key") {
            let (ms, mh) = match_bill(b, series, merchant_text);
            s = ms;
            how = mh;
            if how == "amount+day" && is_keyed(b) {
                s = None;
                how = "none";
            }
        } else {
            how = if s.is_some() { "stored" } else { "stale" };
        }
        if let Some(si) = s
            && !series[si].t("active") {
                if let Some(nxt) = successor(&series[si], series, &matched_keys) {
                    s = Some(nxt);
                    how = "moved";
                } else {
                    let sv = &series[si];
                    let mut row = b.clone();
                    let o = py::obj_mut(&mut row);
                    set(o, "keyed", json!(is_keyed(b)));
                    set(o, "matched", json!(false));
                    set(o, "how", json!("stopped"));
                    set(o, "stale", json!(true));
                    set(o, "estimate", json!(true));
                    set(o, "next_expected", Value::Null);
                    set(o, "merchant", sv.at("merchant").clone());
                    set(o, "merchant_key", sv.at("merchant_key").clone());
                    set(o, "last_seen", sv.at("last_seen").clone());
                    set(o, "category", sv.at("category").clone());
                    set(o, "basis", json!(format!("the bank has not shown it since {}", pystr(sv.at("last_seen")))));
                    out.push(row);
                    continue;
                }
            }
        let mut row = b.clone();
        let o = py::obj_mut(&mut row);
        set(o, "keyed", json!(is_keyed(b)));
        if let Some(si) = s {
            let sv = &series[si];
            if let Some(k) = skey(sv) {
                matched_keys.insert(k);
            }
            set(o, "matched", json!(true));
            set(o, "how", json!(how));
            set(o, "series_key", sv.at("series_key").clone());
            set(o, "merchant", sv.at("merchant").clone());
            set(o, "merchant_key", sv.at("merchant_key").clone());
            set(o, "real_due_day", sv.at("due_day").clone());
            set(o, "real_amount_cents", sv.at("typical_cents").clone());
            set(o, "real_variable", sv.at("variable").clone());
            set(o, "next_expected", sv.at("next_expected").clone());
            set(o, "late", sv.at("late").clone());
            set(o, "occurrences", sv.at("occurrences").clone());
            set(o, "cadence", sv.at("cadence").clone());
            set(o, "category", sv.at("category").clone());
            set(o, "estimate", json!(false));
            set(o, "basis", json!(format!("{} charges; typical amount is their median; due day is the median posting day", pystr(sv.at("occurrences")))));
            if how == "moved" {
                set(o, "note_auto", json!(format!("moved: the old charge stopped; now {} since {}", pystr(sv.at("merchant")), pystr(sv.at("first_seen")))));
            }
            if b.t("due_day") && sv.t("due_day") && (b.i("due_day") - sv.i("due_day")).abs() > 2 {
                set(o, "note_auto", json!(format!("your list says day {}; the bank shows day {}", pystr(b.at("due_day")), pystr(sv.at("due_day")))));
            }
            if b.t("amount_cents") {
                let ba = b.c("amount_cents");
                if ((ba - sv.c("typical_cents")).0.abs() as f64) > 300f64.max(0.15 * ba.0 as f64) {
                    let prev = if o.t("note_auto") { format!("{}; ", pystr(o.at("note_auto"))) } else { String::new() };
                    set(o, "note_auto", json!(format!("{prev}your amount differs from the typical charge")));
                }
            }
        } else {
            set(o, "matched", json!(false));
            set(o, "how", json!(how));
            set(o, "estimate", json!(true));
            set(o, "next_expected", Value::Null);
            let paid = if b.t("paid_from") { format!(" (paid {})", pystr(b.at("paid_from"))) } else { String::new() };
            set(o, "basis", json!(format!("from your list only; no matching charge in the bank data{paid}")));
        }
        out.push(row);
    }
    let unlisted = series
        .iter()
        .enumerate()
        .filter(|(_, s)| bill_kind(s) && s.t("active") && !skey(s).is_some_and(|k| matched_keys.contains(&k)))
        .map(|(i, _)| i)
        .collect();
    let unmatched = out.iter().enumerate().filter(|(_, r)| !r.t("matched") && on_or_absent(r, "active")).map(|(i, _)| i).collect();
    Ok(BillsRecon { bills: out, unlisted, unmatched })
}

pub fn successor(old: &Value, series: &[Value], taken: &HashSet<String>) -> Option<usize> {
    let mut best: Option<usize> = None;
    let ot = old.c("typical_cents");
    for (i, s) in series.iter().enumerate() {
        if !s.t("active")
            || s.at("series_key").as_str().is_some_and(|k| taken.contains(k))
            || s.at("category") != old.at("category")
            || !bill_kind(s)
        {
            continue;
        }
        if ((s.c("typical_cents") - ot).0.abs() as f64) > 0.2 * ot.0 as f64 {
            continue;
        }
        if s.s("last_seen") <= old.s("last_seen") {
            continue;
        }
        if best.is_none_or(|b| s.i("occurrences") > series[b].i("occurrences")) {
            best = Some(i);
        }
    }
    best
}

pub fn series_for_key(key: &Value, series: &[Value], amount: &Value, keep: impl Fn(&Value) -> bool) -> Option<usize> {
    if !truthy(key) {
        return None;
    }
    let k = key.as_str()?;
    let mut best: Option<(usize, Cents)> = None;
    for (i, s) in series.iter().enumerate() {
        if !keep(s) || s.s("merchant_key") != k || !s.t("active") || !bill_kind(s) {
            continue;
        }
        let typ = s.c("typical_cents");
        let target = if truthy(amount) { Cents(amount.as_i64().unwrap_or(0)) } else { typ };
        let d = Cents((typ - target).0.abs());
        if best.is_none_or(|(_, b)| d < b) {
            best = Some((i, d));
        }
    }
    best.map(|(i, _)| i)
}

fn iso_full(v: &Value) -> Result<Day, Error> {
    match v.as_str() {
        Some(s) => Day::parse_iso(s).map_err(|_| Error::Py("ValueError")),
        None => Err(Error::Py("TypeError")),
    }
}

pub fn confirm_paydays(recurring: &[Value], hint: &Value, as_of: Day) -> Result<Value, Error> {
    let incomes: Vec<&Value> = recurring.iter().filter(|r| r.s("kind") == "income" && r.t("active")).collect();
    let mut out = json!({"source": null, "cadence": null, "next": null, "confirmed": false, "basis": "no regular deposit found"});
    let o = py::obj_mut(&mut out);
    if let Some(main) = py::max_by(&incomes, |r| r.c("typical_cents")) {
        set(o, "source", json!("deposits"));
        set(o, "cadence", main.at("cadence").clone());
        set(o, "next", main.at("next_expected").clone());
        set(o, "weekday", main.at("weekday").clone());
        set(o, "basis", json!(format!("{} deposits, {}, last {}", pystr(main.at("occurrences")), pystr(main.at("cadence")), pystr(main.at("last_seen")))));
        let cad = main.s("cadence");
        if truthy(hint) && hint.t("anchor") && hint.at("cadence") == main.at("cadence") && matches!(cad, "weekly" | "biweekly") {
            let step = if cad == "weekly" { 7 } else { 14 };
            let a = iso_full(hint.at("anchor"))?;
            let last = iso_full(main.at("last_seen"))?;
            let confirmed = last.days_since(a).abs() % step <= 1;
            set(o, "confirmed", json!(confirmed));
            let basis = format!(
                "{}{}",
                o.s("basis"),
                if confirmed { "; matches your calendar" } else { "; your calendar's paydays differ from the deposits" }
            );
            set(o, "basis", json!(basis));
        }
    } else if truthy(hint) && hint.t("anchor") {
        let mut a = iso_full(hint.at("anchor"))?;
        let step = match hint.at("cadence").as_str() {
            Some("weekly") => 7,
            _ => 14,
        };
        while a < as_of {
            a = py::add_days(a, step)?;
        }
        set(o, "source", json!("calendar"));
        set(o, "cadence", hint.at("cadence").clone());
        set(o, "next", json!(a.iso()));
        set(o, "basis", json!("from your calendar only (estimate)"));
    }
    Ok(out)
}

pub fn nth(anchor: Day, cadence: &str, k: i64) -> Result<Day, Error> {
    match cadence {
        "weekly" => py::add_days(anchor, 7 * k),
        "biweekly" => py::add_days(anchor, 14 * k),
        "monthly" => engine::add_months(anchor, k),
        "quarterly" => engine::add_months(anchor, 3 * k),
        "yearly" => engine::add_months(anchor, 12 * k),
        _ => Err(Error::Py("KeyError")),
    }
}

fn anchor_of(b: &Value, as_of: Day) -> Result<Option<Day>, Error> {
    if b.t("next_date") {
        return Ok(py::day_of(b.at("next_date")).ok());
    }
    if b.t("due_day") {
        return Ok(Some(engine::next_due(pyint(b.at("due_day"))?, as_of)?));
    }
    Ok(None)
}

fn first_k(anchor: Day, cadence: &str, day: Day) -> Result<i64, Error> {
    let span = match cadence {
        "weekly" => 7.0,
        "biweekly" => 14.0,
        "monthly" => 30.44,
        "quarterly" => 91.3,
        "yearly" => 365.25,
        _ => return Err(Error::Py("KeyError")),
    };
    let mut k = (day.days_since(anchor) as f64 / span).floor() as i64 - 1;
    while nth(anchor, cadence, k)? < day {
        k += 1;
    }
    while nth(anchor, cadence, k - 1)? >= day {
        k -= 1;
    }
    Ok(k)
}

pub fn occurrences(b: &Value, start: Day, end: Day, as_of: Day) -> Result<Vec<Day>, Error> {
    let Some(anchor) = anchor_of(b, as_of)? else { return Ok(vec![]) };
    if end < start {
        return Ok(vec![]);
    }
    let cad = cadence_of(b);
    let stop = if b.t("ends_on") { end.min(py::day_of(b.at("ends_on"))?) } else { end };
    let mut out = Vec::new();
    let mut k = first_k(anchor, cad, start)?;
    loop {
        let d = nth(anchor, cad, k)?;
        if d > stop {
            return Ok(out);
        }
        out.push(d);
        k += 1;
    }
}

pub struct MerchantTokens<'m> {
    text: &'m py::FastIndexMap<String, String>,
    toks: std::cell::OnceCell<Vec<HashSet<String>>>,
}

impl<'m> MerchantTokens<'m> {
    pub fn new(text: &'m py::FastIndexMap<String, String>) -> Self {
        MerchantTokens { text, toks: Default::default() }
    }

    fn keys_sharing(&self, toks: &HashSet<String>) -> HashSet<&'m str> {
        let all = self.toks.get_or_init(|| self.text.iter().map(|(k, text)| tokens(&format!("{text} {k}"))).collect());
        self.text.keys().zip(all).filter(|(_, ts)| !toks.is_disjoint(ts)).map(|(k, _)| k.as_str()).collect()
    }
}

fn charges_for<'t, 'a>(b: &Value, txns: &'t [Tx<'a>], merchant_text: &MerchantTokens) -> Vec<&'t Tx<'a>> {
    if b.t("match_key") {
        let key = b.at("match_key");
        return txns.iter().filter(|t| t.amount < Cents::ZERO && t.merchant_key_v == key).collect();
    }
    let toks = tokens(b.s("label"));
    if toks.is_empty() {
        return vec![];
    }
    let keys = merchant_text.keys_sharing(&toks);
    txns.iter().filter(|t| t.amount < Cents::ZERO && keys.contains(t.merchant_key)).collect()
}

pub fn keyed_status(b: &Value, txns: &[Tx], merchant_text: &MerchantTokens, as_of: Day) -> Result<Value, Error> {
    let mut out = json!({"next_expected": null, "late": false, "last_charge": null, "paid_cycles": 0, "ended": false});
    let Some(anchor) = anchor_of(b, as_of)? else { return Ok(out) };
    let o = py::obj_mut(&mut out);
    let cad = cadence_of(b);
    let tol = pay_tol(cad);
    let mut charges = charges_for(b, txns, merchant_text);
    charges.sort_by(|x, y| x.date.cmp(y.date));
    if let Some(last) = charges.last().map(|t| py::head(t.date, 10)) {
        set(o, "last_charge", json!(last));
    }
    let amt = if b.t("amount_cents") { b.c("amount_cents") } else { Cents::ZERO };
    let mut used: HashSet<&str> = HashSet::new();
    let mut k = first_k(anchor, cad, py::add_days(as_of, -tol)?)?;
    if b.t("next_date") && anchor > as_of { k = k.max(0); }
    let ends = if b.t("ends_on") { Some(py::head(b.s("ends_on"), 10).to_string()) } else { None };
    let mut paid = 0i64;
    for _ in 0..60 {
        let d = nth(anchor, cad, k)?;
        let di = d.iso();
        if ends.as_ref().is_some_and(|e| di.as_str() > e.as_str()) {
            set(o, "ended", json!(true));
            return Ok(out);
        }
        let lo = py::add_days(d, -7)?;
        let hi = as_of.min(py::add_days(d, tol)?);
        let mut hit = None;
        for t in &charges {
            if used.contains(t.id) || Cents((-t.amount).0 * 2) < amt {
                continue;
            }
            let td = t.day()?;
            if lo <= td && td <= hi {
                hit = Some(*t);
                break;
            }
        }
        let Some(h) = hit else {
            set(o, "next_expected", json!(di));
            set(o, "late", json!(d < as_of));
            return Ok(out);
        };
        used.insert(h.id);
        paid += 1;
        set(o, "paid_cycles", json!(paid));
        k += 1;
    }
    Ok(out)
}

pub fn apply_keyed(
    recon: &mut BillsRecon,
    series: &mut [Value],
    txns: &[Tx],
    merchant_text: &py::FastIndexMap<String, String>,
    as_of: Day,
) -> Result<(), Error> {
    let merchant_text = &MerchantTokens::new(merchant_text);
    let mut by_key: HashMap<String, usize> = HashMap::new();
    for (i, s) in series.iter().enumerate() {
        if let Some(k) = s.at("series_key").as_str() {
            by_key.insert(k.to_string(), i);
        }
    }
    for ri in 0..recon.bills.len() {
        if !recon.bills[ri].t("keyed") {
            continue;
        }
        let cad = {
            let r = &recon.bills[ri];
            if r.t("cadence") { r.at("cadence").clone() } else { json!(cadence_of(r)) }
        };
        let row = py::obj_mut(&mut recon.bills[ri]);
        set(row, "cadence", cad);
        let amt = row.at("amount_cents").clone();
        let si = if row.t("matched") { row.at("series_key").as_str().and_then(|k| by_key.get(k).copied()) } else { None };
        if let Some(si) = si {
            let s = py::obj_mut(&mut series[si]);
            set(s, "keyed_bill_id", row.at("id").clone());
            if truthy(&amt) {
                if !s.contains_key("detected_typical_cents") {
                    let typ = s.at("typical_cents").clone();
                    set(s, "detected_typical_cents", typ);
                }
                set(s, "typical_cents", amt.clone());
                let f = yearly_factor(s.s("cadence")).ok_or(Error::Py("KeyError"))?;
                set(s, "yearly_cents", json!(Cents(pyint(&amt)?).checked_mul(f)?));
                set(row, "real_amount_cents", amt.clone());
            }
            if row.at("kind").as_str().is_some_and(|k| KEYED_KINDS.contains(&k)) {
                if !s.contains_key("detected_kind") {
                    let k = s.at("kind").clone();
                    set(s, "detected_kind", k);
                }
                set(s, "kind", row.at("kind").clone());
            }
            if row.t("ends_on") {
                let e = py::head(row.s("ends_on"), 10).to_string();
                set(s, "ends_on", json!(e));
                if s.t("next_expected") && s.s("next_expected") > e.as_str() {
                    set(s, "next_expected", Value::Null);
                    set(s, "late", json!(false));
                    set(s, "ended", json!(true));
                }
            }
            set(s, "tags", row.at("tags").clone());
            set(s, "cancel_intent", row.at("cancel_intent").clone());
            let ne = s.at("next_expected").clone();
            let ended = s.t("ended");
            set(row, "next_expected", ne);
            set(row, "ended", json!(ended));
            let ends = if row.t("ends_on") { format!("; ends {}", py::head(row.s("ends_on"), 10)) } else { String::new() };
            set(row, "basis", json!(format!("your amount; the bank's charges set the dates{ends}")));
            continue;
        }
        let st = keyed_status(&recon.bills[ri], txns, merchant_text, as_of)?;
        let row = py::obj_mut(&mut recon.bills[ri]);
        let last = st.at("last_charge").clone();
        set(row, "next_expected", st.at("next_expected").clone());
        set(row, "late", st.at("late").clone());
        set(row, "last_charge", last.clone());
        set(row, "ended", st.at("ended").clone());
        set(row, "paid_cycles", st.at("paid_cycles").clone());
        set(row, "estimate", json!(!truthy(&last)));
        let seen = match last.as_str() {
            Some(l) if !l.is_empty() => format!("; its last charge posted {l}"),
            _ => "; no charge seen in the bank data yet".into(),
        };
        let ends = if row.t("ends_on") { format!("; ends {}", py::head(row.s("ends_on"), 10)) } else { String::new() };
        set(row, "basis", json!(format!("your amount and dates{seen}{ends}")));
        if st.t("ended") && let Some(p) = recon.unmatched.iter().position(|&i| i == ri) {
            recon.unmatched.remove(p);
        }
    }
    Ok(())
}
