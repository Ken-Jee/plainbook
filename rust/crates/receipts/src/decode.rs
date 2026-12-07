use std::collections::BTreeSet;

use money_core::Cents;
use serde_json::Value;

use crate::parse::{self, Ordered, Reading};
use crate::py::Err;
use crate::solve::{self, Infer, Solved};
use crate::{grammar, seam, taxrate};

pub type Shot = Vec<(String, Vec<String>)>;

fn most_common(calls: Vec<&'static str>) -> &'static str {
    let named: Vec<&str> = calls.into_iter().filter(|c| *c != "generic").collect();
    let mut best: Option<(&str, usize)> = None;
    for c in &named {
        let n = named.iter().filter(|x| *x == c).count();
        if best.is_none_or(|(_, b)| n > b) {
            best = Some((c, n));
        }
    }
    best.map_or("generic", |b| b.0)
}

fn engines(shots: &[Shot]) -> Vec<(String, Vec<Vec<String>>)> {
    let names: BTreeSet<&String> = shots
        .iter()
        .flat_map(|s| s.iter().map(|(e, _)| e))
        .collect();
    names
        .into_iter()
        .map(|e| {
            let per_shot: Vec<Vec<String>> = shots
                .iter()
                .map(|s| {
                    s.iter()
                        .find(|(x, _)| x == e)
                        .map(|(_, l)| l.clone())
                        .unwrap_or_default()
                })
                .collect();
            (e.clone(), seam::candidates(&per_shot))
        })
        .collect()
}

fn pick(results: Vec<Solved>) -> Solved {
    let proven: Vec<&Solved> = results.iter().filter(|r| r.proven()).collect();
    if proven.is_empty() {
        return results.into_iter().next().unwrap();
    }
    let first = solve::answer(proven[0]);
    if proven.iter().any(|r| solve::answer(r) != first) {
        let mut out = results.into_iter().next().unwrap();
        out.status = "needs_look".into();
        out.reason = "the photos join in more than one way".into();
        return out;
    }
    let best = proven
        .iter()
        .min_by_key(|r| (r.status != "decoded", r.upc_unread))
        .unwrap();
    (*best).clone()
}

fn trials(per_engine: &[(String, Vec<Vec<String>>)]) -> Result<usize, Err> {
    per_engine
        .iter()
        .map(|(_, c)| c.len())
        .max()
        .ok_or(Err::ValueError)
}

pub fn decode(
    shots: &[Shot],
    grammar_name: Option<&str>,
    rate_memory: Option<&Value>,
) -> Result<Solved, Err> {
    match grammar_name {
        None | Some("v1") => {}
        Some("v2") => return decode_v2(shots, rate_memory),
        Some(_) => return Err(Err::ValueError),
    }
    let Some(head) = shots.first() else {
        let mut r = Solved::new("needs_look");
        r.reason = "nothing read".into();
        return Ok(r);
    };
    let template = most_common(
        head.iter()
            .map(|(_, l)| parse::detect_template(l))
            .collect(),
    );
    let per_engine = engines(shots);
    let mut results = vec![];
    for t in 0..trials(&per_engine)? {
        let readings: Vec<Reading> = per_engine
            .iter()
            .map(|(e, c)| parse::parse(e, &c[t.min(c.len() - 1)], Some(template)))
            .collect();
        results.push(solve::solve_multi(&readings, None));
    }
    Ok(pick(results))
}

fn solve_v2(readings: &[Reading], template: &str, rate_memory: Option<&Value>) -> Solved {
    let res = solve::solve_multi(readings, None);
    if res.proven() {
        return res;
    }
    let rateless = readings
        .iter()
        .any(|r| r.taxes.iter().any(|(_, t)| t.0.is_none() && t.1.is_some()));
    if !rateless {
        return res;
    }
    let mut ident: Ordered<String> = Ordered::default();
    for r in readings {
        for (k, v) in &r.ident.0 {
            ident.setdefault(k, v.clone());
        }
    }
    let store_key = match ident.get("store_number").filter(|s| !s.is_empty()) {
        Some(n) => format!("{template}:{n}"),
        None => template.to_string(),
    };
    let taxable = taxrate::taxable_letters(template);
    let mut tiers: Vec<(Vec<String>, String)> = vec![];
    let mem = taxrate::memory_rates(rate_memory, &store_key);
    if !mem.is_empty() {
        tiers.push((mem, "memory".into()));
    }
    if let Some(tab) = taxrate::table_rates(template, &ident) {
        tiers.push(tab);
    }
    if tiers.is_empty() {
        tiers.push((vec![], "none".into()));
    }
    for (rates, place) in tiers {
        let mut got = solve::solve_multi(
            readings,
            Some(&Infer {
                rates,
                taxable: taxable.clone(),
            }),
        );
        if got.proven() || got.solutions > 1 || got.reason == "engines disagree" {
            got.rate_source = Some(place);
            return got;
        }
    }
    res
}

pub fn decode_v2(shots: &[Shot], rate_memory: Option<&Value>) -> Result<Solved, Err> {
    let Some(head) = shots.first() else {
        let mut r = Solved::new("needs_look");
        r.reason = "nothing read".into();
        r.grammar = "v2".into();
        return Ok(r);
    };
    let template = most_common(head.iter().map(|(_, l)| grammar::template_of(l)).collect());
    let per_engine = engines(shots);
    let mut results = vec![];
    for t in 0..trials(&per_engine)? {
        let readings: Vec<Reading> = per_engine
            .iter()
            .map(|(e, c)| grammar::parse_v2(e, &c[t.min(c.len() - 1)], Some(template)))
            .collect();
        let mut r = solve_v2(&readings, template, rate_memory);
        if r.proven() {
            let fails: BTreeSet<String> = readings
                .iter()
                .filter(|rd| rd.template == r.template)
                .flat_map(|rd| grammar::pack_checks(rd, &r.template))
                .collect();
            if !fails.is_empty() {
                r.status = "needs_look".into();
                r.reason = format!(
                    "pack check failed: {}",
                    fails.into_iter().collect::<Vec<_>>().join(", ")
                );
            }
        }
        r.grammar = "v2".into();
        r.pack_version = readings[0].pack_version;
        r.line_types = readings[0].types.clone();
        if !r.proven() {
            r.rdisc = readings.iter().map(|rd| rd.rdisc).max().unwrap_or(Cents(0));
        }
        results.push(r);
    }
    Ok(pick(results))
}
