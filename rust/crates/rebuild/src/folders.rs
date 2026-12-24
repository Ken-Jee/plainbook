use crate::Error;
use crate::engine::value_str;
use crate::py::{self, Obj, Py, date, month_end, truthy};
use crate::taxonomy::Taxonomy;
use crate::tx::{Rule, Tx};
use indexmap::IndexMap;
use money_core::{Cents, Day};
use serde_json::{Value, json};
use foldhash::{HashMap, HashMapExt, HashSet, HashSetExt};
use unicode_normalization::UnicodeNormalization;
use unicode_normalization::char::canonical_combining_class;

pub const KINDS: [&str; 6] = ["category", "merchant", "series", "bill", "rule", "txn"];

pub fn fold(s: &str) -> String {
    let mut low = String::new();
    for c in s.nfkd().filter(|c| canonical_combining_class(*c) == 0) {
        if c == 'ß' || c == 'ẞ' {
            low.push_str("ss");
        } else {
            low.extend(c.to_lowercase());
        }
    }
    let mut out = String::new();
    let mut gap = false;
    for c in low.chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() {
            out.push(c);
            gap = false;
        } else if !gap {
            out.push(' ');
            gap = true;
        }
    }
    out.trim_matches(' ').to_string()
}

pub fn slugify(name: &str) -> String {
    let s = fold(name).replace(' ', "-");
    let s = py::head(&s, 32).trim_matches('-');
    if s.is_empty() { "folder".into() } else { s.to_string() }
}

pub fn resolve_category(tax: &Taxonomy, r: &Value) -> Option<String> {
    let mut seen = HashSet::new();
    let mut cur = r.as_str().map(str::to_string);
    while let Some(c) = cur {
        let Some(n) = tax.nodes.get(&c) else { break };
        if !seen.insert(c.clone()) {
            break;
        }
        if !n.t("archived") {
            return Some(c);
        }
        cur = n.at("merged_into").as_str().map(str::to_string);
    }
    None
}

fn category_nodes(tax: &Taxonomy, node: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    tax.descendants(node).into_iter().filter(|n| seen.insert(n.clone())).collect()
}

type Spec = (String, bool, Option<Cents>);

fn series_spec(key: &str, series: Option<&Value>) -> Result<Spec, Error> {
    let (mk, rest) = key.rsplit_once('|').unwrap_or(("", key));
    let (direction, band) = rest.split_once('@').unwrap_or((rest, ""));
    let mut typ = None;
    if !band.is_empty() {
        if let Some(s) = series.filter(|s| truthy(s) && s.t("band")) {
            typ = Some(s.c("typical_cents"));
        } else if py::str_isdigit(band) {
            typ = Some(Cents(py::int_str(band)?).checked_mul(100)?);
        }
    }
    Ok((mk.to_string(), direction == "in", typ))
}

fn in_band(t: &Tx, typ: Option<Cents>) -> bool {
    typ.is_none_or(|typ| ((t.whole_cents().0.abs() - typ.0).abs() as f64) <= 0.12 * typ.0 as f64 + 100.0)
}

fn context(recurring: &[Value], bills: &[Value], rules: &[Value]) -> Value {
    let series: Obj = recurring.iter().map(|s| (s.s("series_key").to_string(), s.clone())).collect();
    let bills: Obj = bills
        .iter()
        .map(|b| (value_str(b.at("id")), if b.t("matched") { b.at("series_key").clone() } else { Value::Null }))
        .collect();
    let rules: Obj = rules.iter().map(|r| (value_str(r.at("id")), r.clone())).collect();
    Value::Object([("series", series), ("bills", bills), ("rules", rules)].into_iter().map(|(k, v)| (k.to_string(), Value::Object(v))).collect())
}

fn series_for<'a>(m: &'a Value, ctx: &'a Value) -> Option<&'a str> {
    let key = if m.s("kind") == "series" { m.at("ref") } else { ctx["bills"].at(&value_str(m.at("ref"))) };
    if truthy(key) { key.as_str() } else { None }
}

type Index = (Vec<Vec<String>>, Vec<py::FastIndexMap<usize, i64>>);

fn build_index(folders: &[Value], members: &IndexMap<String, Vec<Value>>, txns: &[Tx], tax: &Taxonomy, ctx: &Value) -> Result<Index, Error> {
    let mut by_cat: HashMap<String, Vec<(usize, usize)>> = HashMap::new();
    let mut by_merchant: HashMap<&str, Vec<(usize, usize)>> = HashMap::new();
    let mut by_series: HashMap<String, Vec<(usize, usize, bool, Option<Cents>)>> = HashMap::new();
    let mut by_rule: Vec<(usize, usize, Rule)> = Vec::new();
    let mut txn_in: HashMap<&str, Vec<(usize, usize)>> = HashMap::new();
    let mut txn_out: HashMap<&str, Vec<(usize, usize)>> = HashMap::new();
    for (fi, f) in folders.iter().enumerate() {
        let Some(ms) = members.get(&value_str(f.at("id"))) else { continue };
        for (i, m) in ms.iter().enumerate() {
            match m.s("kind") {
                "category" => {
                    if let Some(node) = resolve_category(tax, m.at("ref")) {
                        for n in category_nodes(tax, &node) {
                            by_cat.entry(n).or_default().push((fi, i));
                        }
                    }
                }
                "merchant" => {
                    if let Some(r) = m.at("ref").as_str() {
                        by_merchant.entry(r).or_default().push((fi, i));
                    }
                }
                "series" | "bill" => {
                    if let Some(key) = series_for(m, ctx) {
                        let (mk, inflow, typ) = series_spec(key, ctx["series"].get(key))?;
                        by_series.entry(mk).or_default().push((fi, i, inflow, typ));
                    }
                }
                "rule" => {
                    let r = ctx["rules"].at(&value_str(m.at("ref")));
                    if truthy(r) {
                        by_rule.push((fi, i, Rule::new(r)));
                    }
                }
                "txn" => {
                    if let Some(r) = m.at("ref").as_str() {
                        let side = if m.s("mode") == "out" { &mut txn_out } else { &mut txn_in };
                        side.entry(r).or_default().push((fi, i));
                    }
                }
                _ => {}
            }
        }
    }
    let mut membership: Vec<Vec<String>> = vec![Vec::new(); folders.len()];
    let mut counts: Vec<py::FastIndexMap<usize, i64>> = vec![py::FastIndexMap::default(); folders.len()];
    for t in txns {
        let (tid, bid) = (t.id, t.bank_id());
        let refs: &[&str] = if tid == bid { &[tid] } else { &[tid, bid] };
        let mut hits: py::FastIndexMap<usize, Vec<usize>> = py::FastIndexMap::default();
        for &(fi, i) in by_cat.get(t.category).map_or(&[][..], Vec::as_slice) {
            hits.entry(fi).or_default().push(i);
        }
        for &(fi, i) in by_merchant.get(t.merchant_key).map_or(&[][..], Vec::as_slice) {
            hits.entry(fi).or_default().push(i);
        }
        if let Some(ss) = by_series.get(t.merchant_key) {
            for &(fi, i, inflow, typ) in ss {
                if (t.whole_cents() > Cents::ZERO) == inflow && in_band(t, typ) {
                    hits.entry(fi).or_default().push(i);
                }
            }
        }
        for (fi, i, r) in &by_rule {
            if r.matches(&t.targets) {
                hits.entry(*fi).or_default().push(*i);
            }
        }
        for r in refs {
            for &(fi, i) in txn_in.get(r).map_or(&[][..], Vec::as_slice) {
                hits.entry(fi).or_default().push(i);
            }
        }
        let mut outs: py::FastIndexMap<usize, Vec<usize>> = py::FastIndexMap::default();
        for r in refs {
            for &(fi, i) in txn_out.get(r).map_or(&[][..], Vec::as_slice) {
                outs.entry(fi).or_default().push(i);
            }
        }
        for (fi, idx) in &outs {
            for &i in idx {
                *counts[*fi].entry(i).or_insert(0) += 1;
            }
        }
        for (fi, idx) in &hits {
            for &i in idx {
                *counts[*fi].entry(i).or_insert(0) += 1;
            }
            if !outs.contains_key(fi) {
                membership[*fi].push(tid.to_string());
            }
        }
    }
    Ok((membership, counts))
}

/// A folder member's transaction, from a rebuild that copies the rows or from one that shares them with `txns`.
pub fn row<'d>(d: &'d Value, id: &str) -> Option<&'d Value> {
    let folders = d.at("folders");
    match folders.get("row_index") {
        Some(index) => d.at("txns").get(index.get(id)?.as_u64()? as usize),
        None => folders.at("rows").get(id),
    }
}

pub fn evaluate(
    folder_rows: &[Value],
    member_rows: &[Value],
    txns: &[Tx],
    tax: &Taxonomy,
    recurring: &[Value],
    bills: &[Value],
    rules: &[Value],
) -> Result<Value, Error> {
    let kind_ix = |m: &Value| KINDS.iter().position(|k| *k == m.s("kind")).unwrap_or(99);
    let mut sorted: Vec<&Value> = member_rows.iter().collect();
    sorted.sort_by(|a, b| (kind_ix(a), a.s("created_at"), a.s("ref")).cmp(&(kind_ix(b), b.s("created_at"), b.s("ref"))));
    // A charge put in a folder while it was pending stays there once it posts, unless the posted one has its own place.
    let holds = crate::engine::posted_holds(txns.iter().filter(|t| !t.pending).filter_map(|t| Some((t.pending_transaction_id?, t.bank_id()))));
    let own: HashSet<(i64, &str)> = member_rows.iter().filter(|m| m.s("kind") == "txn").map(|m| (m.i("folder_id"), m.s("ref"))).collect();
    let mut members: IndexMap<String, Vec<Value>> = IndexMap::new();
    for m in sorted {
        let mut m = m.clone();
        if m.s("kind") == "txn" {
            let (hold, part) = m.s("ref").split_at(m.s("ref").find('~').unwrap_or(m.s("ref").len()));
            if let Some(id) = holds.get(hold) {
                let posted = format!("{id}{part}");
                if own.contains(&(m.i("folder_id"), posted.as_str())) {
                    continue;
                }
                m["ref"] = posted.into();
            }
        }
        members.entry(value_str(m.at("folder_id"))).or_default().push(m);
    }
    let mut folders: Vec<Value> = folder_rows.to_vec();
    folders.sort_by_key(|a| (a.i("sort"), a.i("id")));
    let ctx = context(recurring, bills, rules);
    let mut rows: py::FastIndexMap<&str, usize> = py::FastIndexMap::with_capacity_and_hasher(txns.len(), Default::default());
    for (i, t) in txns.iter().enumerate() {
        rows.insert(t.id, i);
    }
    let (membership, counts) = build_index(&folders, &members, txns, tax, &ctx)?;
    let mut mem_out = Obj::new();
    let mut counts_out = Obj::new();
    let mut figures = Obj::new();
    let ints = |m: IndexMap<String, i64>| Value::Object(m.into_iter().map(|(k, v)| (k, Value::from(v))).collect());
    for ((f, ids), c) in folders.iter().zip(membership).zip(&counts) {
        let fid = value_str(f.at("id"));
        let mut by_month: IndexMap<String, Cents> = IndexMap::new();
        let mut n: IndexMap<String, i64> = IndexMap::new();
        let mut seen = HashSet::new();
        for tid in &ids {
            if !seen.insert(tid.as_str()) {
                continue;
            }
            let t = &txns[rows[tid.as_str()]];
            if t.spend {
                let m = py::head(t.date, 7).to_string();
                let cur = by_month.get(&m).copied().unwrap_or(Cents::ZERO);
                by_month.insert(m.clone(), py::sub(cur, t.amount)?);
                *n.entry(m).or_insert(0) += 1;
            }
        }
        figures.insert(fid.clone(), Value::Object([("by_month", ints(by_month.into_iter().map(|(k, v)| (k, v.0)).collect())), ("count_by_month", ints(n))].into_iter().map(|(k, v)| (k.to_string(), v)).collect()));
        mem_out.insert(fid.clone(), Value::Array(ids.into_iter().map(Value::String).collect()));
        counts_out.insert(fid, Value::Object(c.iter().map(|(i, v)| (i.to_string(), json!(v))).collect()));
    }
    let members_out: Obj = members.into_iter().map(|(k, v)| (k, Value::Array(v))).collect();
    let rows_out: Obj = rows.into_iter().map(|(k, i)| (k.to_string(), Value::from(i))).collect();
    let fields: [(&str, Value); 7] = [
        ("folders", Value::Array(folders)), ("members", Value::Object(members_out)), ("membership", Value::Object(mem_out)),
        ("member_counts", Value::Object(counts_out)), ("figures", Value::Object(figures)), ("rows", Value::Object(rows_out)), ("ctx", ctx),
    ];
    Ok(Value::Object(fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect()))
}

fn live(fdata: &Value) -> impl Iterator<Item = &Value> {
    py::arr(&fdata["folders"]).iter().filter(|f| !f.t("archived_at"))
}

fn members_of<'a>(fdata: &'a Value, f: &Value) -> &'a [Value] {
    py::arr(fdata["members"].at(&value_str(f.at("id"))))
}

pub fn live_category_refs(fdata: &Value) -> Vec<String> {
    live(fdata).flat_map(|f| members_of(fdata, f).iter().filter(|m| m.s("kind") == "category").map(|m| value_str(m.at("ref")))).collect()
}

enum Matcher<'a> {
    Category(usize, &'a Value),
    Merchant(Option<&'a str>),
    Series(Option<Result<Spec, (&'a str, Option<&'a Value>)>>),
    Rule(Option<Rule<'a>>),
    Txn(Option<&'a str>),
    Never,
}

struct Matchers<'a> {
    tax: &'a Taxonomy,
    nodes: Vec<std::cell::OnceCell<HashSet<String>>>,
}

impl<'a> Matchers<'a> {
    fn compile(&mut self, m: &'a Value, ctx: &'a Value, slots: &mut HashMap<String, usize>) -> Matcher<'a> {
        match m.s("kind") {
            "category" => {
                let next = self.nodes.len();
                let slot = *slots.entry(value_str(m.at("ref"))).or_insert(next);
                if slot == next {
                    self.nodes.push(Default::default());
                }
                Matcher::Category(slot, m.at("ref"))
            }
            "merchant" => Matcher::Merchant(m.at("ref").as_str()),
            "series" | "bill" => Matcher::Series(series_for(m, ctx).map(|key| {
                let s = ctx["series"].get(key);
                series_spec(key, s).map_err(|_| (key, s))
            })),
            "rule" => {
                let r = ctx["rules"].at(&value_str(m.at("ref")));
                Matcher::Rule(truthy(r).then(|| Rule::new(r)))
            }
            "txn" => Matcher::Txn(m.at("ref").as_str()),
            _ => Matcher::Never,
        }
    }

    fn hit(&self, m: &Matcher, t: &Tx) -> Result<bool, Error> {
        Ok(match m {
            Matcher::Category(slot, r) => self.nodes[*slot]
                .get_or_init(|| resolve_category(self.tax, r).map(|n| category_nodes(self.tax, &n).into_iter().collect()).unwrap_or_default())
                .contains(t.category),
            Matcher::Merchant(r) => *r == Some(t.merchant_key),
            Matcher::Series(None) => false,
            Matcher::Series(Some(Ok((mk, inflow, typ)))) => t.merchant_key == mk && (t.whole_cents() > Cents::ZERO) == *inflow && in_band(t, *typ),
            Matcher::Series(Some(Err((key, s)))) => {
                series_spec(key, *s)?;
                false
            }
            Matcher::Rule(r) => r.as_ref().is_some_and(|r| r.matches(&t.targets)),
            Matcher::Txn(r) => r.is_some_and(|r| r == t.id || r == t.bank_id()),
            Matcher::Never => false,
        })
    }
}

fn second_way(members: &[Value], txns: &[Tx], tax: &Taxonomy, ctx: &Value) -> Result<py::FastIndexMap<String, Cents>, Error> {
    let mut ms = Matchers { tax, nodes: Vec::new() };
    let mut slots = HashMap::new();
    let compiled: Vec<(bool, Matcher)> = members.iter().map(|m| (m.s("mode") == "out", ms.compile(m, ctx, &mut slots))).collect();
    let ins: Vec<&Matcher> = compiled.iter().filter(|(out, _)| !out).map(|(_, m)| m).collect();
    let outs: Vec<&Matcher> = compiled.iter().filter(|(out, _)| *out).map(|(_, m)| m).collect();
    let mut picked: py::FastIndexMap<&str, &Tx> = py::FastIndexMap::default();
    for t in txns {
        let mut any_in = false;
        for m in &ins {
            if ms.hit(m, t)? {
                any_in = true;
                break;
            }
        }
        if !any_in {
            continue;
        }
        let mut any_out = false;
        for m in &outs {
            if ms.hit(m, t)? {
                any_out = true;
                break;
            }
        }
        if !any_out {
            picked.insert(t.id, t);
        }
    }
    let mut by_month: py::FastIndexMap<String, Cents> = py::FastIndexMap::default();
    for t in picked.values() {
        if t.spend {
            let m = py::head(t.date, 7).to_string();
            let cur = by_month.get(&m).copied().unwrap_or(Cents::ZERO);
            by_month.insert(m, py::sub(cur, t.amount)?);
        }
    }
    Ok(by_month)
}

pub fn checks(fdata: &Value, txns: &[Tx], tax: &Taxonomy, ts: &Value) -> Result<Vec<Value>, Error> {
    let live: Vec<&Value> = live(fdata).collect();
    let ctx = &fdata["ctx"];
    let cats: Vec<&Value> = live.iter().flat_map(|f| members_of(fdata, f).iter().filter(|m| m.s("kind") == "category")).collect();
    let bad_refs = cats.iter().filter(|m| resolve_category(tax, m.at("ref")).is_none()).count();
    let mut out = vec![json!({"id": "folder_categories", "label": "Folder categories resolve", "ok": bad_refs == 0,
        "detail": format!("{} category members in {} folders, {bad_refs} on a missing or retired category", cats.len(), live.len()),
        "basis": "every category a folder holds is a live node (a merged one follows its target; an archived one is an error, never a silent switch to its parent)"})];
    let mut off = 0;
    for f in &live {
        let fid = value_str(f.at("id"));
        let fig: HashMap<&str, Cents> =
            py::obj(&fdata["figures"][&fid]["by_month"]).iter().map(|(m, v)| (m.as_str(), Cents(py::int_of(v)))).filter(|(_, v)| *v != Cents::ZERO).collect();
        let again_all = second_way(members_of(fdata, f), txns, tax, ctx)?;
        let again: HashMap<&str, Cents> = again_all.iter().map(|(m, v)| (m.as_str(), *v)).filter(|(_, v)| *v != Cents::ZERO).collect();
        let months: HashSet<&str> = fig.keys().chain(again.keys()).copied().collect();
        off += months.into_iter().filter(|m| fig.get(m).copied().unwrap_or(Cents::ZERO) != again.get(m).copied().unwrap_or(Cents::ZERO)).count();
    }
    out.push(json!({"id": "folder_totals", "label": "Folder totals add up", "ok": off == 0,
        "detail": format!("{} folders, {off} folder-months not equal to their member rows' spend", live.len()),
        "basis": "a folder's figure equals the spend of its distinct member rows, found again row by row without the index"}));
    let (mut single, mut bad_months) = (0, 0);
    for f in &live {
        let ms = members_of(fdata, f);
        if ms.len() != 1 || ms[0].s("kind") != "category" || ms[0].s("mode") == "out" {
            continue;
        }
        let Some(node) = resolve_category(tax, ms[0].at("ref")) else { continue };
        single += 1;
        let fig = &fdata["figures"][&value_str(f.at("id"))]["by_month"];
        bad_months += py::arr(&ts["months"]).iter().filter(|m| fig.c(m.as_str().unwrap_or("")) != ts["by_month"][m.as_str().unwrap_or("")].c(&node)).count();
    }
    out.push(json!({"id": "folder_category_match", "label": "One-category folders equal their category", "ok": bad_months == 0,
        "detail": format!("{single} one-category folders, {bad_months} months not equal to the category's roll-up"),
        "basis": "a folder made of one category is that category's spend, every month, to the cent"}));
    let membership = py::obj(&fdata["membership"]);
    let twice: usize = membership
        .values()
        .map(|ids| {
            let ids = py::arr(ids);
            ids.len() - ids.iter().map(|v| v.as_str().unwrap_or("")).collect::<HashSet<_>>().len()
        })
        .sum();
    out.push(json!({"id": "folder_once", "label": "Each charge once per folder", "ok": twice == 0,
        "detail": format!("{} folders, {twice} rows listed twice", membership.len()),
        "basis": "a folder's rows are a set: a charge several members match is still one row"}));
    Ok(out)
}

fn full(r: &fancy_regex::Regex, s: &str) -> Option<Vec<String>> {
    let c = r.captures(s).ok().flatten()?;
    Some((1..c.len()).map(|i| c.get(i).map_or(String::new(), |m| m.as_str().to_string())).collect())
}

pub fn parse_period(p: &str, today: Day) -> Result<(Day, Day), Error> {
    use std::sync::LazyLock;
    static LAST_N: LazyLock<fancy_regex::Regex> = LazyLock::new(|| py::re(r"^(?:last-(\d{1,4})d)$"));
    static MONTH: LazyLock<fancy_regex::Regex> = LazyLock::new(|| py::re(r"^(?:(\d{4})-(\d{2}))$"));
    static QUARTER: LazyLock<fancy_regex::Regex> = LazyLock::new(|| py::re(r"^(?:(\d{4})-q([1-4]))$"));
    static RANGE: LazyLock<fancy_regex::Regex> = LazyLock::new(|| py::re(r"^(?:(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2}))$"));
    let p = py::strip(p).to_lowercase();
    let (ty, tm, _) = today.ymd();
    let (ty, tm) = (ty as i64, tm as i64);
    let q0 = 3 * ((tm - 1) / 3) + 1;
    let first = date(ty, tm, 1)?;
    match p.as_str() {
        "this-month" => return Ok((first, today)),
        "last-month" => {
            let last = py::add_days(first, -1)?;
            let (y, m, _) = last.ymd();
            return Ok((date(y as i64, m as i64, 1)?, last));
        }
        "this-quarter" => return Ok((date(ty, q0, 1)?, today)),
        "last-quarter" => {
            let end = py::add_days(date(ty, q0, 1)?, -1)?;
            let (y, m, _) = end.ymd();
            return Ok((date(y as i64, m as i64 - 2, 1)?, end));
        }
        "ytd" => return Ok((date(ty, 1, 1)?, today)),
        "last-year" => return Ok((date(ty - 1, 1, 1)?, date(ty - 1, 12, 31)?)),
        _ => {}
    }
    if let Some(g) = full(&LAST_N, &p) {
        let n = py::int_str(&g[0])?;
        if (1..=3660).contains(&n) {
            return Ok((py::add_days(today, -(n - 1))?, today));
        }
    }
    if let Some(g) = full(&MONTH, &p) {
        let mo = py::int_str(&g[1])?;
        if (1..=12).contains(&mo) {
            let y = py::int_str(&g[0])?;
            return Ok((date(y, mo, 1)?, month_end(y, mo)?));
        }
    }
    if let Some(g) = full(&QUARTER, &p) {
        let (y, q) = (py::int_str(&g[0])?, py::int_str(&g[1])?);
        return Ok((date(y, 3 * q - 2, 1)?, month_end(y, 3 * q)?));
    }
    if let Some(g) = full(&RANGE, &p) {
        let a = Day::parse_iso(&g[0]).map_err(|_| Error::Py("ValueError"))?;
        let b = Day::parse_iso(&g[1]).map_err(|_| Error::Py("ValueError"))?;
        if a <= b {
            return Ok((a, b));
        }
    }
    Err(Error::Py("ValueError"))
}
