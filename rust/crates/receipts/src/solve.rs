use std::collections::{BTreeSet, HashSet};

use money_core::Cents;

use crate::difflib;
use crate::parse::{Item, Ordered, Reading, Tax, upc_fine};
use crate::py::Err;

pub type Taxes = Vec<Tax>;
pub type Fits = Vec<Vec<Vec<String>>>;

pub fn tax_cents(net: Cents, rate: &str) -> Result<Cents, Err> {
    let (w, f) = rate.split_once('.').unwrap_or((rate, ""));
    let mut num: i128 = 0;
    for c in w.chars().chain(f.chars()) {
        let d = crate::py::decimal(c).ok_or(Err::InvalidOperation)?;
        num = num
            .checked_mul(10)
            .and_then(|n| n.checked_add(d as i128))
            .ok_or(Err::InvalidOperation)?;
    }
    if w.is_empty() && f.is_empty() {
        return Err(Err::InvalidOperation);
    }
    let den: i128 = 100 * 10i128.pow(f.chars().count() as u32);
    let p = net.0 as i128 * num;
    let (q, r) = (p.abs() / den, p.abs() % den);
    let q = q + i128::from(r * 2 >= den);
    Ok(Cents(
        i64::try_from(if p < 0 { -q } else { q }).map_err(|_| Err::InvalidOperation)?,
    ))
}

fn tc(net: Cents, rate: &str) -> Cents {
    tax_cents(net, rate).expect("tax rate")
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct Solved {
    pub status: String,
    pub template: String,
    pub reason: String,
    pub items: Vec<Item>,
    pub subtotal: Option<Cents>,
    pub taxes: Taxes,
    pub total: Option<Cents>,
    pub tenders: Vec<(String, Cents)>,
    pub cash_back: Option<Cents>,
    pub change: Option<Cents>,
    pub sold: Option<i64>,
    pub learned: Fits,
    pub taxed_flags: Vec<(String, bool)>,
    pub tax_exact: bool,
    pub solutions: i64,
    pub ident: Ordered<String>,
    pub upc_unread: i64,
    pub rdisc: Cents,
    pub grammar: String,
    pub rate_source: Option<String>,
    pub line_types: Option<Vec<String>>,
    pub pack_version: Option<i64>,
    pub engines: Vec<String>,
    pub readings: i64,
}

impl Solved {
    pub fn new(status: &str) -> Solved {
        Solved {
            status: status.into(),
            template: "generic".into(),
            grammar: "v1".into(),
            ..Solved::default()
        }
    }

    pub fn proven(&self) -> bool {
        self.status == "decoded" || self.status == "amounts_ok"
    }
}

fn item_sim(a: &Item, b: &Item, template: &str) -> f64 {
    fn pair<'a>(x: &'a Option<String>, y: &'a Option<String>) -> Option<(Vec<char>, Vec<char>)> {
        let (x, y): (Vec<char>, Vec<char>) = (
            x.as_deref()?.chars().collect(),
            y.as_deref()?.chars().collect(),
        );
        (!x.is_empty() && x.len() == y.len()).then_some((x, y))
    }
    let same = |(x, y): (Vec<char>, Vec<char>)| {
        2.0 * x.iter().zip(&y).filter(|(p, q)| p == q).count() as f64 / x.len() as f64
    };
    let mut s = match (template == "walmart")
        .then(|| pair(&a.upc, &b.upc))
        .flatten()
        .or_else(|| pair(&a.code, &b.code))
    {
        Some(p) => same(p),
        None => 2.0 * difflib::ratio(&a.desc, &b.desc),
    };
    if a.price.is_some() && a.price == b.price {
        s += 1.0;
    }
    s
}

type Slot = Vec<Option<Item>>;

fn align(slots: &[Slot], items: &[Item], template: &str, merged: usize) -> Vec<Slot> {
    let (n, m) = (slots.len(), items.len());
    let th = 1.4;
    let mut score = vec![vec![0.0f64; m + 1]; n + 1];
    let mut back = vec![vec![0u8; m + 1]; n + 1];
    for row in back.iter_mut().skip(1) {
        row[0] = 1;
    }
    for j in 1..=m {
        back[0][j] = 2;
    }
    for i in 1..=n {
        for j in 1..=m {
            let sim = slots[i - 1]
                .iter()
                .flatten()
                .map(|c| item_sim(c, &items[j - 1], template))
                .fold(None, |acc: Option<f64>, v| {
                    Some(acc.map_or(v, |a| if v > a { v } else { a }))
                })
                .unwrap_or(0.0);
            let mut best = (score[i - 1][j], 1u8);
            for cand in [(score[i][j - 1], 2u8)]
                .into_iter()
                .chain((sim >= th).then_some((score[i - 1][j - 1] + sim, 0u8)))
            {
                if cand.0 > best.0 || (cand.0 == best.0 && cand.1 > best.1) {
                    best = cand;
                }
            }
            score[i][j] = best.0;
            back[i][j] = best.1;
        }
    }
    let mut out = vec![];
    let (mut i, mut j) = (n, m);
    while i > 0 || j > 0 {
        if i > 0 && j > 0 && back[i][j] == 0 {
            let mut s = slots[i - 1].clone();
            s.push(Some(items[j - 1].clone()));
            out.push(s);
            i -= 1;
            j -= 1;
        } else if i > 0 && (j == 0 || back[i][j] == 1) {
            let mut s = slots[i - 1].clone();
            s.push(None);
            out.push(s);
            i -= 1;
        } else {
            let mut s: Slot = vec![None; merged];
            s.push(Some(items[j - 1].clone()));
            out.push(s);
            j -= 1;
        }
    }
    out.reverse();
    out
}

fn flag_of(it: &Item) -> String {
    it.flag.clone().unwrap_or_default()
}

fn combinations(flags: &[String], k: usize) -> Vec<Vec<String>> {
    fn go(
        flags: &[String],
        k: usize,
        start: usize,
        acc: &mut Vec<String>,
        out: &mut Vec<Vec<String>>,
    ) {
        if acc.len() == k {
            out.push(acc.clone());
            return;
        }
        for i in start..flags.len() {
            acc.push(flags[i].clone());
            go(flags, k, i + 1, acc, out);
            acc.pop();
        }
    }
    let mut out = vec![];
    go(flags, k, 0, &mut vec![], &mut out);
    out
}

fn sorted_flags(items: &[Item]) -> Vec<String> {
    items
        .iter()
        .map(flag_of)
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect()
}

fn net_by_flag(items: &[Item], f: &str) -> Cents {
    items
        .iter()
        .filter(|it| flag_of(it) == f)
        .map(|it| it.price.unwrap() - it.disc)
        .sum()
}

pub fn learn_flags(items: &[Item], taxes: &[Tax]) -> Fits {
    let flags = sorted_flags(items);
    let net: Vec<Cents> = flags.iter().map(|f| net_by_flag(items, f)).collect();
    let mut out = vec![];
    for (rate, amount, base) in taxes {
        let mut fits = vec![];
        if let (Some(rate), Some(amount)) = (rate, amount) {
            for k in 0..3 {
                for combo in combinations(&flags, k) {
                    let s: Cents = combo
                        .iter()
                        .map(|f| net[flags.iter().position(|x| x == f).unwrap()])
                        .sum();
                    if (tc(s, rate) - *amount).0.abs() <= 1 && base.is_none_or(|b| s == b) {
                        fits.push(combo);
                    }
                }
            }
        }
        out.push(fits);
    }
    out
}

fn exact_fit(items: &[Item], taxes: &[Tax], fits: &Fits) -> bool {
    let net = |f: &str| net_by_flag(items, f);
    taxes
        .iter()
        .zip(fits)
        .all(|((rate, amount, _), fit)| match rate {
            None => *amount == Some(Cents(0)),
            Some(rate) => fit
                .iter()
                .any(|combo| Some(tc(combo.iter().map(|f| net(f)).sum(), rate)) == *amount),
        })
}

fn taxed_flags(items: &[Item], fits: &Fits) -> Vec<(String, bool)> {
    let flags: BTreeSet<String> = items
        .iter()
        .filter_map(|it| it.flag.clone())
        .filter(|f| !f.is_empty())
        .collect();
    let mut out = vec![];
    for f in flags {
        let answers: HashSet<bool> = if fits.is_empty() {
            [false].into()
        } else {
            let mut seen = HashSet::new();
            product(fits, &mut vec![], &mut |pick: &[&Vec<String>]| {
                seen.insert(pick.iter().any(|combo| combo.contains(&f)));
            });
            seen
        };
        if answers.len() == 1 {
            out.push((f, *answers.iter().next().unwrap()));
        }
    }
    out
}

fn product<'a, T>(lists: &'a [Vec<T>], acc: &mut Vec<&'a T>, f: &mut dyn FnMut(&[&'a T])) {
    if acc.len() == lists.len() {
        f(acc);
        return;
    }
    for x in &lists[acc.len()] {
        acc.push(x);
        product(lists, acc, f);
        acc.pop();
    }
}

fn infer_fits(items: &[Item], taxes: &[Tax], inferred: &[bool], taxable: &[String]) -> Fits {
    let printed = learn_flags(items, taxes);
    let flags = sorted_flags(items);
    let taxed: Vec<String> = flags
        .iter()
        .filter(|f| !f.is_empty() && taxable.iter().any(|t| f.contains(t.as_str())))
        .cloned()
        .collect();
    let net: Cents = items
        .iter()
        .filter(|it| taxed.contains(&flag_of(it)))
        .map(|it| it.price.unwrap() - it.disc)
        .sum();
    let mut out = vec![];
    for (((rate, amount, base), inf), fit) in taxes.iter().zip(inferred).zip(printed) {
        if !inf {
            out.push(fit);
        } else if rate.is_none() {
            let clear = if !taxable.is_empty() {
                taxed.is_empty()
            } else {
                !flags.iter().any(|f| !f.is_empty())
            };
            out.push(if *amount == Some(Cents(0)) && clear {
                vec![vec![]]
            } else {
                vec![]
            });
        } else if taxable.is_empty() {
            out.push(learn_flags(items, &[(rate.clone(), *amount, *base)]).remove(0));
        } else {
            let r = rate.as_deref().unwrap();
            let ok = !taxed.is_empty()
                && amount.is_some_and(|a| (tc(net, r) - a).0.abs() <= 1)
                && base.is_none_or(|b| b == net);
            out.push(if ok { vec![taxed.clone()] } else { vec![] });
        }
    }
    out
}

fn first(slot: &Slot) -> &Item {
    slot.iter().flatten().next().unwrap()
}

fn options<T: Ord + Clone>(values: impl IntoIterator<Item = Option<T>>) -> Vec<T> {
    values
        .into_iter()
        .flatten()
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect()
}

fn tax_key(t: &Tax) -> (i8, String, i64, i64) {
    let o = |c: Option<Cents>| c.map_or(-1, |c| c.0);
    (0, t.0.clone().unwrap_or_default(), o(t.1), o(t.2))
}

fn tax_options(values: Vec<Tax>) -> Vec<Tax> {
    let mut v: Vec<Tax> = vec![];
    for t in values {
        if !v.contains(&t) {
            v.push(t);
        }
    }
    v.sort_by_key(tax_key);
    v
}

pub struct Infer {
    pub rates: Vec<String>,
    pub taxable: Vec<String>,
}

type Choice = (bool, Cents, Cents);
type Combo = Vec<Choice>;

#[derive(Clone)]
struct Sol {
    items: Vec<Item>,
    sub: Cents,
    taxes: Taxes,
    total: Cents,
    fits: Fits,
    tender: (Vec<(String, Cents)>, Cents, Cents),
    cb_sure: bool,
    rdisc: Cents,
}

const MAX_STATES: usize = 2_000_000;
const MAX_FLAG_COMBOS: usize = 4096;
const MAX_DISPUTED: usize = 1;

fn popular_template(readings: &[Reading]) -> String {
    let mut best: Option<(&str, usize)> = None;
    for r in readings {
        let n = readings.iter().filter(|x| x.template == r.template).count();
        if best.is_none_or(|(_, b)| n > b) {
            best = Some((&r.template, n));
        }
    }
    best.unwrap().0.to_string()
}

fn upc_count(r: &Reading) -> usize {
    r.items
        .iter()
        .filter(|i| upc_fine(i.upc.as_deref()))
        .count()
}

pub fn solve(readings: &[Reading], infer: Option<&Infer>) -> Solved {
    let template = popular_template(readings);
    let rs: Vec<&Reading> = readings.iter().filter(|r| r.template == template).collect();
    let mut by_upc = rs.clone();
    by_upc.sort_by_key(|r| std::cmp::Reverse(upc_count(r)));
    let mut slots: Vec<Slot> = vec![];
    for (k, r) in by_upc.iter().enumerate() {
        slots = if k == 0 {
            r.items.iter().map(|it| vec![Some(it.clone())]).collect()
        } else {
            align(&slots, &r.items, &template, k)
        };
    }
    let nread = rs.len();

    let (mut val_choices, mut slot_upcs, mut slot_flags, mut slot_alts) =
        (vec![], vec![], vec![], vec![]);
    for slot in &slots {
        let cands: Vec<&Item> = slot.iter().flatten().collect();
        let mut prices: Vec<Cents> = options(cands.iter().map(|c| c.price));
        let mut proven: BTreeSet<Cents> = BTreeSet::new();
        for c in &cands {
            if let Some((w, Some(u))) = &c.weight {
                proven.insert(w.times_cents(*u).expect("weight"));
            }
        }
        for c in &cands {
            if let Some((q, Some(u))) = &c.qty {
                proven.insert(u.checked_mul(*q).expect("qty"));
            }
        }
        if !proven.is_empty() {
            let agreed: Vec<Cents> = prices
                .iter()
                .copied()
                .filter(|p| proven.contains(p))
                .collect();
            prices = if agreed.is_empty() {
                prices
                    .into_iter()
                    .chain(proven.iter().copied())
                    .collect::<BTreeSet<_>>()
                    .into_iter()
                    .collect()
            } else {
                agreed
            };
        }
        let discs: Vec<Cents> = options(cands.iter().map(|c| Some(c.disc)));
        let mut ch: Vec<Choice> = prices
            .iter()
            .flat_map(|&p| discs.iter().map(move |&d| (true, p, d)))
            .collect();
        if cands.len() < nread || ch.is_empty() {
            ch.push((false, Cents(0), Cents(0)));
        }
        val_choices.push(ch);
        slot_upcs.push(options(
            cands
                .iter()
                .map(|c| c.upc.clone().filter(|u| upc_fine(Some(u)))),
        ));
        slot_alts.push(options(
            cands
                .iter()
                .map(|c| c.upc_alt.clone().filter(|u| upc_fine(Some(u)))),
        ));
        let fl: Vec<String> = options(cands.iter().map(|c| c.flag.clone()));
        slot_flags.push(if fl.is_empty() {
            vec![String::new()]
        } else {
            fl
        });
    }
    let clean_upcs: HashSet<String> = slot_upcs.iter().flatten().cloned().collect();
    for (i, alts) in slot_alts.iter().enumerate() {
        if slot_upcs[i].is_empty() {
            slot_upcs[i] = alts
                .iter()
                .filter(|u| clean_upcs.contains(*u))
                .cloned()
                .collect();
        }
    }
    let subs = options(rs.iter().map(|r| r.subtotal));
    let tot = options(rs.iter().map(|r| r.total));
    let tax_ns: Vec<i64> = rs
        .iter()
        .flat_map(|r| r.taxes.iter().map(|(n, _)| *n))
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let mut tax_opts: Vec<Taxes> = tax_ns
        .iter()
        .map(|&n| {
            tax_options(
                rs.iter()
                    .filter_map(|r| r.tax(n))
                    .filter(|t| t.0.is_some() && t.1.is_some())
                    .cloned()
                    .collect(),
            )
        })
        .collect();
    let mut inferred = vec![false; tax_ns.len()];
    if let Some(inf) = infer {
        for (i, &n) in tax_ns.iter().enumerate() {
            if !tax_opts[i].is_empty() {
                continue;
            }
            let amounts = options(
                rs.iter()
                    .filter_map(|r| r.tax(n))
                    .filter(|t| t.0.is_none())
                    .map(|t| t.1),
            );
            if !amounts.is_empty() {
                inferred[i] = true;
                let mut v: Vec<Tax> = vec![];
                for a in amounts {
                    if a == Cents(0) {
                        v.push((None, Some(a), None));
                    } else {
                        v.extend(inf.rates.iter().map(|r| (Some(r.clone()), Some(a), None)));
                    }
                }
                let mut d: Vec<Tax> = vec![];
                for t in v {
                    if !d.contains(&t) {
                        d.push(t);
                    }
                }
                d.sort_by(|x, y| {
                    (x.0.is_some(), x.0.clone().unwrap_or_default(), x.1).cmp(&(
                        y.0.is_some(),
                        y.0.clone().unwrap_or_default(),
                        y.1,
                    ))
                });
                tax_opts[i] = d;
            }
        }
    }
    let rdiscs = {
        let o = options(rs.iter().map(|r| Some(r.rdisc)));
        if o.is_empty() { vec![Cents(0)] } else { o }
    };
    let solds = options(rs.iter().map(|r| r.sold));
    let mut tend_opts: Vec<Vec<(String, Cents)>> = rs
        .iter()
        .filter(|r| !r.tenders.is_empty())
        .map(|r| r.tenders.clone())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    tend_opts.dedup();
    let cb_opts = {
        let o = options(rs.iter().map(|r| Some(r.cash_back.unwrap_or(Cents(0)))));
        if o.is_empty() { vec![Cents(0)] } else { o }
    };
    let ch_opts = options(rs.iter().map(|r| Some(r.change.unwrap_or(Cents(0)))));
    let mut ident: Ordered<String> = Ordered::default();
    for r in &by_upc {
        for (k, v) in &r.ident.0 {
            ident.setdefault(k, v.clone());
        }
    }

    let mut res = Solved::new("needs_look");
    res.template = template.clone();
    res.ident = ident;
    res.engines = rs.iter().map(|r| r.engine.clone()).collect();
    res.items = slots.iter().map(|s| first(s).clone()).collect();
    res.sold = if solds.len() == 1 {
        Some(solds[0])
    } else {
        None
    };
    res.subtotal = subs.first().copied();
    res.total = tot.first().copied();
    res.taxes = tax_opts.iter().filter_map(|o| o.first().cloned()).collect();
    res.tenders = tend_opts.first().cloned().unwrap_or_default();
    let mut missing: Vec<&str> = [
        ("items", slots.is_empty()),
        ("subtotal", subs.is_empty()),
        ("total", tot.is_empty()),
        ("tender", tend_opts.is_empty()),
    ]
    .into_iter()
    .filter(|(_, empty)| *empty)
    .map(|(k, _)| k)
    .collect();
    if tax_ns.is_empty() || tax_opts.iter().any(|o| o.is_empty()) {
        missing.push("tax");
    }
    if !missing.is_empty() {
        res.reason = format!("missing {}", missing.join(","));
        return res;
    }
    let disputed = val_choices.iter().filter(|c| c.len() > 1).count();
    if disputed > MAX_DISPUTED {
        res.reason = format!("{disputed} disputed lines > {MAX_DISPUTED}");
        return res;
    }

    let n = slots.len();
    let mut reach: Vec<HashSet<(Cents, i64)>> = vec![HashSet::new(); n + 1];
    reach[n].insert((Cents(0), 0));
    for i in (0..n).rev() {
        let mut next = HashSet::new();
        for &(s, c) in &reach[i + 1] {
            for &(pr, p, d) in &val_choices[i] {
                next.insert((s + if pr { p - d } else { Cents(0) }, c + i64::from(pr)));
            }
        }
        if next.len() > MAX_STATES {
            res.reason = format!("too ambiguous (>{MAX_STATES} states)");
            return res;
        }
        reach[i] = next;
    }

    let combos = |target_sum: Cents, target_count: i64| -> Vec<Combo> {
        let cap = 64;
        let mut out = vec![];
        let mut stack: Vec<(usize, Cents, i64, Combo)> =
            vec![(0, target_sum, target_count, vec![])];
        while let Some((i, s, c, acc)) = stack.pop() {
            if out.len() >= cap {
                break;
            }
            if i == n {
                out.push(acc);
                continue;
            }
            for &(pr, p, d) in &val_choices[i] {
                let v = if pr { p - d } else { Cents(0) };
                if reach[i + 1].contains(&(s - v, c - i64::from(pr))) {
                    let mut a = acc.clone();
                    a.push((pr, p, d));
                    stack.push((i + 1, s - v, c - i64::from(pr), a));
                }
            }
        }
        out
    };

    let any_inferred = inferred.iter().any(|&x| x);
    let taxable: Vec<String> = infer.map(|i| i.taxable.clone()).unwrap_or_default();
    let mut sols: Vec<(SolKey, Option<Sol>)> = vec![];
    let put = |key: SolKey, v: Option<Sol>, sols: &mut Vec<(SolKey, Option<Sol>)>| match sols
        .iter_mut()
        .find(|(k, _)| *k == key)
    {
        Some(slot) => slot.1 = v,
        None => sols.push((key, v)),
    };
    let mut tax_combo_list: Vec<Taxes> = vec![];
    product(&tax_opts, &mut vec![], &mut |pick: &[&Tax]| {
        tax_combo_list.push(pick.iter().map(|t| (*t).clone()).collect())
    });
    for &sub in &subs {
        for &total in &tot {
            for &rdisc in &rdiscs {
                for taxes in &tax_combo_list {
                    if sub + taxes.iter().map(|t| t.1.unwrap()).sum::<Cents>() != total {
                        continue;
                    }
                    let mut tender_fits = vec![];
                    for tend in &tend_opts {
                        for &cb in &cb_opts {
                            for &chg in &ch_opts {
                                if tend.iter().map(|t| t.1).sum::<Cents>() == total + cb + chg {
                                    tender_fits.push((tend.clone(), cb, chg));
                                }
                            }
                        }
                    }
                    if tender_fits.is_empty() {
                        continue;
                    }
                    let net_target = sub + rdisc;
                    let counts: Vec<i64> = if !solds.is_empty() {
                        solds.clone()
                    } else {
                        reach[0]
                            .iter()
                            .filter(|(s, _)| *s == net_target)
                            .map(|(_, c)| *c)
                            .collect::<BTreeSet<_>>()
                            .into_iter()
                            .collect()
                    };
                    for count in counts {
                        for combo in combos(net_target, count) {
                            let present: Vec<usize> = (0..n).filter(|&i| combo[i].0).collect();
                            if template == "walmart"
                                && present.iter().any(|&i| slot_upcs[i].len() > 1)
                            {
                                put(
                                    SolKey::Marker("upc-ambiguous", combo.clone()),
                                    None,
                                    &mut sols,
                                );
                                continue;
                            }
                            let multi: Vec<usize> = present
                                .iter()
                                .copied()
                                .filter(|&i| slot_flags[i].len() > 1)
                                .collect();
                            let combos_n = multi
                                .iter()
                                .map(|&i| slot_flags[i].len())
                                .try_fold(1usize, |a, b| a.checked_mul(b))
                                .unwrap_or(usize::MAX);
                            if combos_n > MAX_FLAG_COMBOS {
                                put(
                                    SolKey::Marker("flag-ambiguous", combo.clone()),
                                    None,
                                    &mut sols,
                                );
                                continue;
                            }
                            let mut fit_seen: Option<(Vec<Item>, Fits)> = None;
                            let lists: Vec<Vec<String>> =
                                multi.iter().map(|&i| slot_flags[i].clone()).collect();
                            product(&lists, &mut vec![], &mut |pick: &[&String]| {
                                let fl = |i: usize| {
                                    multi
                                        .iter()
                                        .position(|&m| m == i)
                                        .map_or(slot_flags[i][0].clone(), |k| pick[k].clone())
                                };
                                let items: Vec<Item> = present
                                    .iter()
                                    .map(|&i| {
                                        let src = first(&slots[i]);
                                        let seen: Vec<&Item> = slots[i].iter().flatten().collect();
                                        let upc = if template == "walmart" {
                                            slot_upcs[i].first().cloned()
                                        } else {
                                            None
                                        };
                                        let f = fl(i);
                                        Item {
                                            price: Some(combo[i].1),
                                            disc: combo[i].2,
                                            flag: Some(f.clone()),
                                            desc: src.desc.clone(),
                                            raw: src.raw.clone(),
                                            upc: upc.clone(),
                                            code: src.code.clone(),
                                            fs: src.fs,
                                            weight: src.weight.clone(),
                                            qty: src.qty,
                                            upc_votes: upc.as_ref().map_or(0, |u| {
                                                seen.iter()
                                                    .filter(|c| {
                                                        c.upc.as_ref() == Some(u)
                                                            || c.upc_alt.as_ref() == Some(u)
                                                    })
                                                    .count()
                                                    as i64
                                            }),
                                            flag_votes: seen
                                                .iter()
                                                .filter(|c| c.flag.as_deref() == Some(f.as_str()))
                                                .count()
                                                as i64,
                                            flag_seen: seen.len() as i64,
                                            upc_alt: None,
                                        }
                                    })
                                    .collect();
                                let fits = if !any_inferred {
                                    learn_flags(&items, taxes)
                                } else {
                                    infer_fits(&items, taxes, &inferred, &taxable)
                                };
                                if fits.iter().all(|f| !f.is_empty()) {
                                    fit_seen = Some((items, fits));
                                }
                            });
                            if let Some((items, fits)) = fit_seen {
                                let extra = (any_inferred || rdisc != Cents(0)).then(|| {
                                    (
                                        taxes
                                            .iter()
                                            .zip(&inferred)
                                            .filter(|(_, inf)| **inf)
                                            .map(|(t, _)| t.0.clone())
                                            .collect(),
                                        rdisc,
                                    )
                                });
                                let key = SolKey::Answer(
                                    items
                                        .iter()
                                        .map(|it| (it.upc.clone(), it.price, it.disc))
                                        .collect(),
                                    sub,
                                    taxes.iter().map(|t| t.1).collect(),
                                    total,
                                    extra,
                                );
                                let cbs: HashSet<Cents> = tender_fits.iter().map(|t| t.1).collect();
                                let sol = Sol {
                                    items,
                                    sub,
                                    taxes: taxes.clone(),
                                    total,
                                    fits,
                                    tender: tender_fits[0].clone(),
                                    cb_sure: cbs.len() == 1,
                                    rdisc,
                                };
                                put(key, Some(sol), &mut sols);
                            }
                        }
                    }
                }
            }
        }
    }
    res.solutions = sols.len() as i64;
    if sols.len() == 1
        && let Some(sol) = sols[0].1.clone()
    {
        res.rdisc = sol.rdisc;
        res.upc_unread = if template == "walmart" {
            sol.items.iter().filter(|it| it.upc.is_none()).count() as i64
        } else {
            0
        };
        res.status = if res.upc_unread == 0 {
            "decoded"
        } else {
            "amounts_ok"
        }
        .into();
        res.taxed_flags = taxed_flags(&sol.items, &sol.fits);
        res.tax_exact = exact_fit(&sol.items, &sol.taxes, &sol.fits);
        res.sold = if solds.is_empty() {
            None
        } else {
            Some(sol.items.len() as i64)
        };
        res.items = sol.items;
        res.subtotal = Some(sol.sub);
        res.taxes = sol.taxes;
        res.total = Some(sol.total);
        let (tend, cb, chg) = sol.tender;
        res.tenders = tend;
        res.cash_back = sol.cb_sure.then_some(cb);
        res.change = Some(chg);
        res.learned = sol.fits;
        res.reason = String::new();
        return res;
    }
    res.reason = if sols.is_empty() {
        "no combination closes the checksums".into()
    } else {
        format!("{} combinations close them", sols.len())
    };
    res
}

#[derive(PartialEq, Clone)]
enum SolKey {
    Marker(&'static str, Combo),
    Answer(
        Vec<(Option<String>, Option<Cents>, Cents)>,
        Cents,
        Vec<Option<Cents>>,
        Cents,
        Option<(Vec<Option<String>>, Cents)>,
    ),
}

type Answer = (
    Option<Cents>,
    Vec<Option<Cents>>,
    Option<Cents>,
    Vec<(Option<Cents>, Cents)>,
    Option<Cents>,
);

pub fn answer(r: &Solved) -> Answer {
    (
        r.subtotal,
        r.taxes.iter().map(|t| t.1).collect(),
        r.total,
        r.items.iter().map(|i| (i.price, i.disc)).collect(),
        (r.rdisc != Cents(0)).then_some(r.rdisc),
    )
}

fn agree(a: &Solved, b: &Solved) -> bool {
    answer(a) == answer(b)
        && a.items
            .iter()
            .zip(&b.items)
            .all(|(x, y)| x.upc.is_none() || y.upc.is_none() || x.upc == y.upc)
}

pub fn solve_multi(readings: &[Reading], infer: Option<&Infer>) -> Solved {
    let mut cands: Vec<Solved> = if readings.len() > 1 {
        readings
            .iter()
            .map(|r| solve(std::slice::from_ref(r), infer))
            .collect()
    } else {
        vec![]
    };
    cands.push(solve(readings, infer));
    let last = cands.len() - 1;
    let good: Vec<usize> = (0..cands.len()).filter(|&i| cands[i].proven()).collect();
    if good.is_empty() {
        return cands.pop().unwrap();
    }
    for (x, &a) in good.iter().enumerate() {
        for &b in &good[x + 1..] {
            if !agree(&cands[a], &cands[b]) {
                let mut out = cands.pop().unwrap();
                out.status = "needs_look".into();
                out.reason = "engines disagree".into();
                return out;
            }
        }
    }
    let best_i = *good
        .iter()
        .min_by_key(|&&i| (cands[i].status != "decoded", cands[i].upc_unread, i != last))
        .unwrap();
    let fills: Vec<Vec<(Option<String>, i64)>> = good
        .iter()
        .map(|&i| {
            cands[i]
                .items
                .iter()
                .map(|y| (y.upc.clone(), y.upc_votes))
                .collect()
        })
        .collect();
    let engines: BTreeSet<String> = good
        .iter()
        .flat_map(|&i| cands[i].engines.clone())
        .collect();
    let mut best = cands.swap_remove(best_i);
    for f in &fills {
        for (x, (upc, votes)) in best.items.iter_mut().zip(f) {
            if x.upc.is_none() && upc.is_some() {
                x.upc = upc.clone();
                x.upc_votes = *votes;
            }
        }
    }
    best.upc_unread = if best.template == "walmart" {
        best.items.iter().filter(|i| i.upc.is_none()).count() as i64
    } else {
        0
    };
    if best.status == "amounts_ok" && best.upc_unread == 0 {
        best.status = "decoded".into();
    }
    best.engines = engines.into_iter().collect();
    let rs: Vec<&Reading> = readings
        .iter()
        .filter(|r| r.template == best.template && !r.items.is_empty())
        .collect();
    best.readings = rs.len() as i64;
    for it in &mut best.items {
        if let Some(u) = it.upc.clone() {
            it.upc_votes = rs
                .iter()
                .filter(|r| {
                    r.items
                        .iter()
                        .any(|c| c.upc.as_ref() == Some(&u) || c.upc_alt.as_ref() == Some(&u))
                })
                .count() as i64;
        }
    }
    best
}
