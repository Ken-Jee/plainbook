use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;
use money_core::Cents;
use rusqlite::Connection;
use serde_json::{Value, json};

use crate::pyv::{
    Fail, Obj, R, cents, dumps_obj, i, letters, loads_obj, py_eq, py_int, rows, s, truthy,
};
use crate::tax::Tax;
use crate::{grammar, parse};

pub const STATUSES: [&str; 5] = ["decoded", "linked", "pending_hint", "asked", "unmatched"];
pub const PROVEN: [&str; 6] = [
    "decoded",
    "linked",
    "pending_hint",
    "asked",
    "unmatched",
    "duplicate",
];
const FS_CONFIRM: usize = 2;
const SEEDS: [(&str, &str, &[&str]); 3] = [
    (
        "groceries",
        "essential",
        &[
            "MILK",
            "EGGS",
            "EGG",
            "BANANAS",
            "BANANA",
            "BREAD",
            "CHEESE",
            "YOGURT",
            "BUTTER",
            "APPLES",
            "AVOCADOS",
            "SPINACH",
            "RICE",
            "PASTA",
            "TORTILLA",
            "STRAWBERRIES",
            "ONIONS",
            "TOMATO",
            "GRAPES",
            "LIMES",
            "BEEF",
            "CHKN",
            "CHICKEN",
            "CEREAL",
        ],
    ),
    (
        "household",
        "essential",
        &[
            "TIDE",
            "BOUNTY",
            "TOWL",
            "TOWEL",
            "CHARMIN",
            "DAWN",
            "FEBREZE",
            "GLAD",
            "TRASH",
            "DETERGENT",
            "BLEACH",
            "CLOROX",
            "LYSOL",
            "SPONGE",
        ],
    ),
    ("shopping", "discretionary", &["HDMI", "CABLE", "CBL"]),
];
pub const FOOD: (&str, &str) = ("groceries", "essential");
pub const NONFOOD: (&str, &str) = ("household", "essential");

pub type Defaults = IndexMap<String, (Option<String>, i64)>;

#[derive(Debug, Clone, PartialEq)]
pub struct Change {
    pub line: i64,
    pub category: Option<String>,
    pub source: Option<String>,
    pub confidence: String,
}

pub type Changes = IndexMap<i64, Vec<Change>>;

fn q(n: usize) -> String {
    vec!["?"; n].join(",")
}

pub fn spread(amount: Cents, weights: &[Cents]) -> Vec<Cents> {
    let n = weights.len();
    if n == 0 || amount.0 == 0 {
        return vec![Cents(0); n];
    }
    let mut ws: Vec<i128> = weights.iter().map(|w| w.0.max(0) as i128).collect();
    if ws.iter().all(|w| *w == 0) {
        ws = vec![1; n];
    }
    let total: i128 = ws.iter().sum();
    let sign: i128 = if amount.0 > 0 { 1 } else { -1 };
    let a = (amount.0 as i128).abs();
    let mut base: Vec<i128> = ws.iter().map(|w| a * w / total).collect();
    let rem: Vec<i128> = ws.iter().map(|w| a * w % total).collect();
    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by_key(|&i| (-rem[i], i));
    let extra = (a - base.iter().sum::<i128>()) as usize;
    for &i in order.iter().take(extra) {
        base[i] += 1;
    }
    base.into_iter().map(|b| Cents((sign * b) as i64)).collect()
}

pub fn allocate(
    lines: &[(Cents, Cents)],
    coupon: Cents,
    taxes: &[(Cents, Vec<usize>)],
) -> R<Vec<(Cents, Cents)>> {
    let net: Vec<Cents> = lines
        .iter()
        .map(|(c, d)| c.checked_sub(*d))
        .collect::<Result<_, _>>()?;
    let shares = spread(coupon, &net);
    let after: Vec<Cents> = net
        .iter()
        .zip(&shares)
        .map(|(n, s)| n.checked_sub(*s))
        .collect::<Result<_, _>>()?;
    let mut tax = vec![Cents(0); lines.len()];
    for (amount, idx) in taxes {
        let mut idx: Vec<usize> = idx
            .iter()
            .copied()
            .collect::<std::collections::BTreeSet<_>>()
            .into_iter()
            .collect();
        if idx.is_empty() {
            idx = (0..lines.len()).collect();
        }
        let w: Vec<Cents> = idx.iter().map(|&i| after[i]).collect();
        for (&i, part) in idx.iter().zip(spread(*amount, &w)) {
            tax[i] = tax[i].checked_add(part)?;
        }
    }
    lines
        .iter()
        .zip(shares)
        .zip(tax)
        .map(|(((_, d), s), t)| Ok((d.checked_add(s)?, t)))
        .collect()
}

pub fn agreeing_set(candidates: &[String], known: &HashMap<String, Value>) -> Option<Vec<String>> {
    let mut agree = vec![];
    for c in candidates {
        let letters: Vec<String> = if c == "(none)" {
            vec![]
        } else {
            c.split('+').map(String::from).collect()
        };
        if !letters.is_empty()
            && letters
                .iter()
                .all(|f| known.get(f).is_some_and(|v| py_eq(v, &json!(1))))
        {
            agree.push(letters);
        }
    }
    if agree.len() == 1 { agree.pop() } else { None }
}

fn cents_of(v: &Value) -> R<Cents> {
    match v {
        Value::Null => Ok(Cents::ZERO),
        Value::Number(n) => n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f.trunc() as i64))
            .map(Cents)
            .ok_or(Fail::Py("OverflowError")),
        Value::Bool(b) => Ok(Cents(*b as i64)),
        _ => Err(Fail::Py("TypeError")),
    }
}

pub fn tax_groups(
    chk: &Obj,
    items: &[Obj],
    tax_total: Cents,
    known: &HashMap<String, Value>,
) -> R<(Vec<(Cents, Vec<usize>)>, String)> {
    let flags: Vec<&str> = items.iter().map(|it| s(it, "flag").unwrap_or("")).collect();
    let taxed: Vec<usize> = (0..items.len())
        .filter(|&k| items[k].get("taxed").is_some_and(|v| py_eq(v, &json!(1))))
        .collect();
    let (mut groups, mut pool, mut by_store) = (vec![], Cents(0), false);
    let rows_v = chk.get("taxes").and_then(Value::as_array);
    let learned = chk.get("learned").and_then(Value::as_object);
    let n_learned = learned.map_or(0, |l| l.len());
    let fits: Vec<Option<&Value>> = match rows_v {
        Some(rv) if n_learned == rv.len() => {
            learned.map_or(vec![], |l| l.values().map(Some).collect())
        }
        _ => vec![None; rows_v.map_or(0, Vec::len)],
    };
    let mut sum = Cents(0);
    if let Some(rv) = rows_v {
        for t in rv {
            let t1 = t
                .as_array()
                .and_then(|a| a.get(1))
                .ok_or(Fail::Py("TypeError"))?;
            sum = sum.checked_add(cents_of(t1)?)?;
        }
    }
    match rows_v {
        Some(rv) if sum == tax_total => {
            for (t, cands) in rv.iter().zip(fits) {
                let [_, cents, fset] = t.as_array().map(Vec::as_slice).unwrap_or(&[]) else {
                    return Err(Fail::Py("ValueError"));
                };
                if !truthy(Some(cents)) {
                    continue;
                }
                let mut set: Option<Vec<Value>> =
                    fset.as_array().filter(|a| !a.is_empty()).cloned();
                if set.is_none()
                    && let Some(Value::Array(c)) = cands
                {
                    let strs: Vec<String> = c
                        .iter()
                        .filter_map(|x| x.as_str().map(String::from))
                        .collect();
                    let got = agreeing_set(&strs, known);
                    by_store = by_store || got.is_some();
                    set = got.map(|g| g.into_iter().map(Value::String).collect());
                }
                if let Some(fs) = set.filter(|f| !f.is_empty()) {
                    let idx: Vec<usize> = (0..flags.len())
                        .filter(|&k| fs.iter().any(|x| x.as_str() == Some(flags[k])))
                        .collect();
                    if !idx.is_empty() {
                        groups.push((cents_of(cents)?, idx));
                        continue;
                    }
                }
                pool = pool.checked_add(cents_of(cents)?)?;
            }
        }
        _ => pool = tax_total,
    }
    let mut basis = String::from("each tax rate on the lines its checksum proved taxed");
    if by_store {
        basis.push_str(
            "; where several letter sets fit, the one this store's learned tax letters agree with",
        );
    }
    if pool != Cents::ZERO {
        if !taxed.is_empty() {
            groups.push((pool, taxed));
            basis = "tax on the lines this receipt proved taxed".into();
        } else {
            groups.push((pool, (0..items.len()).collect()));
            basis = "tax over every line (which lines are taxed is not known)".into();
        }
    }
    Ok((groups, basis))
}

pub fn allocate_receipt(conn: &Connection, rid: i64) -> R<bool> {
    let Some(r) = rows(
        conn,
        "SELECT status, store, store_number, subtotal_cents, tax_cents, total_cents, checks FROM receipts WHERE id=?",
        [rid],
    )?
    .pop() else {
        return Ok(false);
    };
    let status = s(&r, "status").unwrap_or("");
    let Some(total) = cents(&r, "total_cents") else {
        return Ok(false);
    };
    if !PROVEN.contains(&status) {
        return Ok(false);
    }
    let mut chk = loads_obj(s(&r, "checks"));
    let items = rows(
        conn,
        "SELECT line, line_cents, discount_cents, flag, taxed FROM receipt_items WHERE receipt_id=? ORDER BY line",
        [rid],
    )?;
    if items.is_empty()
        || items
            .iter()
            .any(|it| it.get("line_cents").is_none_or(Value::is_null))
    {
        return Ok(false);
    }
    let own: Vec<Cents> = match chk
        .get("alloc")
        .and_then(Value::as_object)
        .and_then(|a| a.get("item_disc"))
    {
        Some(Value::Array(a)) if a.len() == items.len() => {
            a.iter().map(cents_of).collect::<R<_>>()?
        }
        _ => items
            .iter()
            .map(|it| cents_of(it.get("discount_cents").unwrap_or(&Value::Null)))
            .collect::<R<_>>()?,
    };
    let lines: Vec<(Cents, Cents)> = items
        .iter()
        .zip(&own)
        .map(|(it, d)| (cents(it, "line_cents").unwrap_or(Cents::ZERO), *d))
        .collect();
    let net = Cents::try_sum(lines.iter().map(|(c, d)| *c - *d))?;
    let tax_total = cents(&r, "tax_cents").unwrap_or(Cents::ZERO);
    let subtotal = match cents(&r, "subtotal_cents") {
        Some(v) => v,
        None => total.checked_sub(tax_total)?,
    };
    let coupon = net.checked_sub(subtotal)?;
    if coupon < Cents::ZERO
        || coupon > net.max(Cents::ZERO)
        || subtotal.checked_add(tax_total)? != total
    {
        return Ok(false);
    }
    let known: HashMap<String, Value> = rows(
        conn,
        "SELECT flag, taxed FROM store_flags WHERE store_key=?",
        [flags_key(s(&r, "store"), s(&r, "store_number"))],
    )?
    .into_iter()
    .map(|f| {
        (
            s(&f, "flag").unwrap_or("").to_string(),
            f.get("taxed").cloned().unwrap_or(Value::Null),
        )
    })
    .collect();
    let (groups, basis) = tax_groups(&chk, &items, tax_total, &known)?;
    let out = allocate(&lines, coupon, &groups)?;
    let sum = Cents::try_sum(lines.iter().zip(&out).map(|((c, _), (d, t))| *c - *d + *t))?;
    if sum != total {
        return Ok(false);
    }
    for (it, (d, t)) in items.iter().zip(&out) {
        conn.execute(
            "UPDATE receipt_items SET discount_cents=?, tax_cents=? WHERE receipt_id=? AND line=?",
            rusqlite::params![d.0, t.0, rid, i(it, "line")],
        )?;
    }
    chk.insert(
        "alloc".into(),
        json!({"item_disc": lines.iter().map(|(_, d)| d.0).collect::<Vec<_>>(), "coupon_cents": coupon.0, "basis": basis}),
    );
    conn.execute(
        "UPDATE receipts SET checks=? WHERE id=?",
        rusqlite::params![dumps_obj(&chk), rid],
    )?;
    Ok(true)
}

pub fn line_key(item: &Obj) -> String {
    let d = [s(item, "description"), s(item, "raw_text")]
        .into_iter()
        .flatten()
        .find(|x| !x.is_empty())
        .unwrap_or("");
    parse::normalize_desc(d)
}

pub fn legacy_key(item: &Obj) -> String {
    grammar::legacy_desc(s(item, "raw_text"))
}

pub fn single_engine(chk: &Obj) -> bool {
    chk.get("single_engine") == Some(&Value::Bool(true))
}

pub fn upc_confirmed(chk: &Obj, line: i64) -> bool {
    let once = chk.get("upc_read_once").and_then(Value::as_array);
    !single_engine(chk) && !once.is_some_and(|o| o.iter().any(|x| py_eq(x, &json!(line))))
}

pub fn flags_key(store: Option<&str>, number: Option<&str>) -> String {
    let store = store.filter(|s| !s.is_empty()).unwrap_or("generic");
    match number.filter(|n| !n.is_empty()) {
        Some(n) => format!("{store}:{n}"),
        None => store.to_string(),
    }
}

pub fn resolve(tax: &Tax, node: &str, role: &str) -> Option<String> {
    if tax.has(node) {
        return Some(tax.normalise(Some(node)));
    }
    tax.buckets().into_iter().find(|b| tax.role(b) == role)
}

pub fn defaults_from_txns(txns: &[Value]) -> Defaults {
    let mut out: IndexMap<String, (Option<String>, i64, String)> = IndexMap::new();
    for t in txns.iter().filter_map(Value::as_object) {
        let amount = cents(t, "amount_cents").unwrap_or(Cents::ZERO);
        let src = s(t, "category_source");
        if amount >= Cents::ZERO
            || matches!(src, Some("edit" | "split" | "receipt"))
            || truthy(t.get("split_of"))
        {
            continue;
        }
        let Some(k) = s(t, "merchant_key") else {
            continue;
        };
        let date = s(t, "date").unwrap_or("");
        let e = out.entry(k.to_string()).or_insert((None, 0, String::new()));
        if date >= e.2.as_str() {
            e.0 = s(t, "category").map(String::from);
            e.2 = date.to_string();
        }
        e.1 += 1;
    }
    out.into_iter().map(|(k, (c, n, _))| (k, (c, n))).collect()
}

pub fn merchant_defaults(conn: &Connection, tax: &Tax) -> R<Defaults> {
    let mut out = Defaults::new();
    for r in rows(conn, "SELECT * FROM merchants", [])? {
        let k = s(&r, "merchant_key").unwrap_or("").to_string();
        out.shift_remove(&k);
        if truthy(r.get("category")) && !k.contains('|') {
            out.insert(k, (Some(tax.normalise(s(&r, "category"))), 0));
        }
    }
    Ok(out)
}

pub fn store_default(store: Option<&str>, defaults: &Defaults) -> Option<String> {
    let st = letters(store);
    if st.chars().count() < 3 || st == "generic" {
        return None;
    }
    let exact: Vec<&String> = defaults.keys().filter(|k| letters(Some(k)) == st).collect();
    let pick = if exact.is_empty() {
        defaults
            .keys()
            .filter(|k| letters(Some(k)).starts_with(&st))
            .collect()
    } else {
        exact
    };
    let k = pick
        .into_iter()
        .min_by(|a, b| (-defaults[*a].1, *a).cmp(&(-defaults[*b].1, *b)))?;
    defaults[k].0.clone()
}

fn fs_lines(chk: &Obj) -> Vec<i64> {
    match chk.get("fs_lines") {
        Some(Value::Array(a)) => a
            .iter()
            .filter(|x| x.is_i64() || x.is_boolean())
            .filter_map(py_int)
            .collect(),
        _ => vec![],
    }
}

struct Head {
    store: Option<String>,
    number: Option<String>,
    chk: Obj,
}

pub struct Context<'a> {
    tax: &'a Tax,
    defaults: &'a Defaults,
    rules: HashMap<(String, String, String), String>,
    taxed: HashMap<(String, String), Value>,
    receipts: IndexMap<i64, Head>,
    items: IndexMap<i64, Vec<Obj>>,
    food: HashSet<String>,
    food_target: Option<String>,
    nonfood_target: Option<String>,
    seed_targets: Vec<(Option<String>, HashSet<&'static str>)>,
    fs_confirmed: HashSet<String>,
}

type Line = (Option<String>, Option<String>, String);

impl<'a> Context<'a> {
    pub fn new(conn: &Connection, tax: &'a Tax, defaults: &'a Defaults) -> R<Context<'a>> {
        let rules = rows(
            conn,
            "SELECT scope, store, key, category FROM item_rules",
            [],
        )?
        .into_iter()
        .map(|r| {
            let k = (
                s(&r, "scope").unwrap_or("").to_string(),
                s(&r, "store").unwrap_or("").to_string(),
                s(&r, "key").unwrap_or("").to_string(),
            );
            (k, s(&r, "category").unwrap_or("").to_string())
        })
        .collect();
        let taxed = rows(conn, "SELECT store_key, flag, taxed FROM store_flags", [])?
            .into_iter()
            .map(|r| {
                let k = (
                    s(&r, "store_key").unwrap_or("").to_string(),
                    s(&r, "flag").unwrap_or("").to_string(),
                );
                (k, r.get("taxed").cloned().unwrap_or(Value::Null))
            })
            .collect();
        let st = rusqlite::params_from_iter(STATUSES);
        let receipts = rows(
            conn,
            &format!("SELECT id, store, store_number, status, checks FROM receipts WHERE status IN ({}) ORDER BY id", q(5)),
            st,
        )?
        .into_iter()
        .map(|r| {
            let h = Head {
                store: s(&r, "store").map(String::from),
                number: s(&r, "store_number").map(String::from),
                chk: loads_obj(s(&r, "checks")),
            };
            (i(&r, "id").unwrap_or(0), h)
        })
        .collect();
        let mut items: IndexMap<i64, Vec<Obj>> = IndexMap::new();
        for it in rows(
            conn,
            &format!(
                "SELECT r.id AS rid, i.* FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id WHERE r.status IN ({}) ORDER BY i.receipt_id, i.line",
                q(5)
            ),
            rusqlite::params_from_iter(STATUSES),
        )? {
            items
                .entry(i(&it, "rid").unwrap_or(0))
                .or_default()
                .push(it);
        }
        let food_target = resolve(tax, FOOD.0, FOOD.1);
        let food = food_target
            .as_deref()
            .map_or(HashSet::new(), |f| tax.descendants(f).into_iter().collect());
        let nonfood_target = resolve(tax, NONFOOD.0, NONFOOD.1);
        let seed_targets = SEEDS
            .iter()
            .map(|(n, r, w)| (resolve(tax, n, r), w.iter().copied().collect()))
            .collect();
        let mut ctx = Context {
            tax,
            defaults,
            rules,
            taxed,
            receipts,
            items,
            food,
            food_target,
            nonfood_target,
            seed_targets,
            fs_confirmed: HashSet::new(),
        };
        let mut votes: IndexMap<String, (HashSet<String>, HashSet<String>)> = IndexMap::new();
        for (rid, its) in &ctx.items {
            let r = &ctx.receipts[rid];
            if single_engine(&r.chk) {
                continue;
            }
            let fs: HashSet<i64> = fs_lines(&r.chk).into_iter().collect();
            for it in its {
                let line = i(it, "line").unwrap_or(0);
                if !fs.contains(&line) {
                    continue;
                }
                if let Some((cat, _)) = ctx.user(it, r)? {
                    let v = votes
                        .entry(flags_key(r.store.as_deref(), r.number.as_deref()))
                        .or_default();
                    let key = Some(line_key(it))
                        .filter(|k| !k.is_empty())
                        .unwrap_or_else(|| format!("{rid}:{line}"));
                    if ctx.food.contains(&cat) {
                        v.0.insert(key)
                    } else {
                        v.1.insert(key)
                    };
                }
            }
        }
        ctx.fs_confirmed = votes
            .into_iter()
            .filter(|(_, (f, o))| f.len() >= FS_CONFIRM && o.is_empty())
            .map(|(k, _)| k)
            .collect();
        Ok(ctx)
    }

    fn user(&self, it: &Obj, r: &Head) -> R<Option<(String, &'static str)>> {
        let tax = self.tax;
        if s(it, "cat_source") == Some("line") && truthy(it.get("category")) {
            return Ok(Some((tax.normalise(s(it, "category")), "line")));
        }
        let store = r
            .store
            .as_deref()
            .filter(|x| !x.is_empty())
            .unwrap_or("generic");
        let upc = s(it, "upc");
        let line = i(it, "line").unwrap_or(0);
        if parse::upc_ok(upc)? && upc_confirmed(&r.chk, line) {
            let u = upc.unwrap_or("").to_string();
            let cat = [store, ""]
                .iter()
                .filter_map(|st| self.rules.get(&("upc".into(), st.to_string(), u.clone())))
                .find(|c| !c.is_empty());
            if let Some(cat) = cat {
                return Ok(Some((tax.normalise(Some(cat)), "upc")));
            }
        }
        let mut keys = vec![line_key(it)];
        if r.chk.get("grammar").and_then(Value::as_str) == Some("v2") {
            keys.push(legacy_key(it));
        }
        let mut seen = HashSet::new();
        for key in keys.into_iter().filter(|k| !k.is_empty()) {
            if !seen.insert(key.clone()) {
                continue;
            }
            for (scope, st) in [("store_name", store), ("name", "")] {
                if let Some(cat) = self
                    .rules
                    .get(&(scope.into(), st.into(), key.clone()))
                    .filter(|c| !c.is_empty())
                {
                    return Ok(Some((tax.normalise(Some(cat)), scope)));
                }
            }
        }
        Ok(None)
    }

    fn seed(&self, it: &Obj) -> Option<String> {
        let key = line_key(it);
        let words: HashSet<&str> = key.split(' ').filter(|w| !w.is_empty()).collect();
        let hits: HashSet<&String> = self
            .seed_targets
            .iter()
            .filter_map(|(t, sw)| t.as_ref().filter(|_| words.iter().any(|w| sw.contains(w))))
            .collect();
        if hits.len() == 1 {
            hits.into_iter().next().cloned()
        } else {
            None
        }
    }

    fn line(&self, it: &Obj, r: &Head) -> R<Line> {
        if let Some((cat, src)) = self.user(it, r)? {
            return Ok((Some(cat), Some(src.into()), "rule".into()));
        }
        if let Some(cat) = self.seed(it) {
            let conf = if single_engine(&r.chk) {
                "unconfirmed"
            } else {
                "plain"
            };
            return Ok((Some(cat), Some("seed".into()), conf.into()));
        }
        let default = store_default(r.store.as_deref(), self.defaults)
            .filter(|d| !d.is_empty())
            .map(|d| self.tax.normalise(Some(&d)));
        let fkey = flags_key(r.store.as_deref(), r.number.as_deref());
        if let Some(flag) = s(it, "flag").filter(|f| !f.is_empty())
            && self
                .taxed
                .get(&(fkey.clone(), flag.to_string()))
                .is_some_and(|v| py_eq(v, &json!(1)))
        {
            let lean = match &default {
                Some(d) if !self.food.contains(d) => Some(d.clone()),
                _ => self.nonfood_target.clone(),
            };
            if let Some(lean) = lean.filter(|l| !l.is_empty()) {
                return Ok((Some(lean), Some("flag".into()), "unconfirmed".into()));
            }
        }
        let line = i(it, "line").unwrap_or(0);
        if self.fs_confirmed.contains(&fkey)
            && fs_lines(&r.chk).contains(&line)
            && let Some(f) = self.food_target.as_ref().filter(|f| !f.is_empty())
        {
            return Ok((Some(f.clone()), Some("flag".into()), "unconfirmed".into()));
        }
        if let Some(d) = default {
            return Ok((Some(d), Some("store_default".into()), "unconfirmed".into()));
        }
        Ok((None, None, "unconfirmed".into()))
    }
}

fn opt_str(v: Option<&Value>) -> Value {
    v.cloned().unwrap_or(Value::Null)
}

fn same(new: &Line, it: &Obj) -> bool {
    let as_v = |x: &Option<String>| x.clone().map_or(Value::Null, Value::String);
    py_eq(&as_v(&new.0), &opt_str(it.get("category")))
        && py_eq(&as_v(&new.1), &opt_str(it.get("cat_source")))
        && py_eq(
            &Value::String(new.2.clone()),
            &opt_str(it.get("confidence")),
        )
}

pub fn plan(
    conn: &Connection,
    tax: &Tax,
    defaults: &Defaults,
    receipt_ids: Option<&[i64]>,
    exclude: &[i64],
) -> R<Changes> {
    let ctx = Context::new(conn, tax, defaults)?;
    let want: std::collections::BTreeSet<i64> = match receipt_ids {
        Some(ids) => ids.iter().copied().collect(),
        None => ctx.receipts.keys().copied().collect(),
    };
    let mut out = Changes::new();
    for rid in want.into_iter().filter(|r| !exclude.contains(r)) {
        let Some(r) = ctx.receipts.get(&rid) else {
            continue;
        };
        for it in ctx.items.get(&rid).map_or(&[][..], Vec::as_slice) {
            let new = ctx.line(it, r)?;
            if !same(&new, it) {
                out.entry(rid).or_default().push(Change {
                    line: i(it, "line").unwrap_or(0),
                    category: new.0,
                    source: new.1,
                    confidence: new.2,
                });
            }
        }
    }
    Ok(out)
}

pub fn rule_matches(rule: &Obj, it: &Obj, store: Option<&str>, v2: bool) -> bool {
    let store = store.filter(|x| !x.is_empty()).unwrap_or("generic");
    let scope = s(rule, "scope");
    let rstore = s(rule, "store");
    let key = rule.get("key").cloned().unwrap_or(Value::Null);
    if scope == Some("upc") {
        return py_eq(&key, &opt_str(it.get("upc")))
            && matches!(rstore.unwrap_or(""), x if x.is_empty() || x == store);
    }
    let mut keys = vec![line_key(it)];
    if v2 {
        keys.push(legacy_key(it));
    }
    let hit = key.as_str().is_some_and(|k| keys.iter().any(|x| x == k));
    if scope == Some("store_name") {
        return rstore == Some(store) && hit;
    }
    scope == Some("name") && hit
}

pub fn filed_by(conn: &Connection, changes: &Changes, rules: &[Obj]) -> R<Changes> {
    let mut out = Changes::new();
    for (rid, cs) in changes {
        let head = rows(conn, "SELECT store, checks FROM receipts WHERE id=?", [rid])?
            .pop()
            .ok_or(Fail::Py("TypeError"))?;
        let v2 = loads_obj(s(&head, "checks"))
            .get("grammar")
            .and_then(Value::as_str)
            == Some("v2");
        let cur: HashMap<i64, Obj> = rows(
            conn,
            "SELECT * FROM receipt_items WHERE receipt_id=?",
            [rid],
        )?
        .into_iter()
        .map(|it| (i(&it, "line").unwrap_or(0), it))
        .collect();
        let mine: Vec<Change> = cs
            .iter()
            .filter(|c| {
                cur.get(&c.line).is_some_and(|it| {
                    rules.iter().any(|r| {
                        py_eq(&opt_str(it.get("cat_source")), &opt_str(r.get("scope")))
                            && rule_matches(r, it, s(&head, "store"), v2)
                    })
                })
            })
            .cloned()
            .collect();
        if !mine.is_empty() {
            out.insert(*rid, mine);
        }
    }
    Ok(out)
}

pub fn write(conn: &Connection, changes: &Changes) -> R<i64> {
    let mut n = 0;
    for (rid, lines) in changes {
        for c in lines {
            conn.execute(
                "UPDATE receipt_items SET category=?, cat_source=?, confidence=? WHERE receipt_id=? AND line=?",
                rusqlite::params![c.category, c.source, c.confidence, rid, c.line],
            )?;
            n += 1;
        }
    }
    Ok(n)
}

pub fn recategorize(
    conn: &Connection,
    tax: &Tax,
    defaults: &Defaults,
    receipt_ids: Option<&[i64]>,
    exclude: &[i64],
) -> R<(i64, usize)> {
    let changes = plan(conn, tax, defaults, receipt_ids, exclude)?;
    Ok((write(conn, &changes)?, changes.len()))
}

pub fn after_decode(conn: &Connection, rid: i64, tax: &Tax, defaults: &Defaults) -> R<()> {
    allocate_receipt(conn, rid)?;
    let status: String = conn.query_row("SELECT status FROM receipts WHERE id=?", [rid], |r| {
        r.get(0)
    })?;
    if STATUSES.contains(&status.as_str()) {
        recategorize(conn, tax, defaults, Some(&[rid]), &[])?;
    }
    Ok(())
}

pub fn in_tx<T>(conn: &Connection, f: impl FnOnce() -> R<T>) -> R<T> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match f() {
        Ok(v) => {
            conn.execute_batch("COMMIT")?;
            Ok(v)
        }
        Err(e) => {
            conn.execute_batch("ROLLBACK")?;
            Err(e)
        }
    }
}

pub fn run_all(conn: &Connection, tax: &Tax, bank: Option<&[Value]>) -> R<Value> {
    in_tx(conn, || {
        let ids: Vec<i64> = rows(
            conn,
            &format!(
                "SELECT id FROM receipts WHERE status IN ({}) ORDER BY id",
                q(6)
            ),
            rusqlite::params_from_iter(PROVEN),
        )?
        .iter()
        .filter_map(|r| i(r, "id"))
        .collect();
        let mut allocated = 0;
        for rid in &ids {
            allocated += allocate_receipt(conn, *rid)? as i64;
        }
        let defaults = match bank {
            Some(txns) => defaults_from_txns(txns),
            None => merchant_defaults(conn, tax)?,
        };
        let (lines, receipts) = recategorize(conn, tax, &defaults, None, &[])?;
        let unconfirmed: i64 = conn.query_row(
            &format!(
                "SELECT count(DISTINCT i.receipt_id) FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id WHERE r.status IN ({}) AND i.confidence='unconfirmed'",
                q(5)
            ),
            rusqlite::params_from_iter(STATUSES),
            |r| r.get(0),
        )?;
        Ok(
            json!({"proven": ids.len(), "allocated": allocated, "lines_changed": lines, "receipts_changed": receipts,
                  "receipts_unconfirmed": unconfirmed}),
        )
    })
}
