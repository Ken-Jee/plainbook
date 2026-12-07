use crate::difflib;
use crate::parse::{lp, norm};

const MAX_OVERLAP: usize = 12;

fn same_line(a: &str, b: &str) -> bool {
    let (na, nb) = (norm(a), norm(b));
    if na.is_empty() || nb.is_empty() {
        return na == nb;
    }
    let (pa, pb) = (lp(&na, false).0, lp(&nb, false).0);
    if pa != pb {
        return false;
    }
    difflib::ratio(&na, &nb) >= if pa.is_some() { 0.8 } else { 0.9 }
}

fn kept(lines: &[String]) -> Vec<String> {
    lines
        .iter()
        .filter(|l| !norm(l).is_empty())
        .cloned()
        .collect()
}

fn overlaps(a: &[String], b: &[String]) -> Vec<usize> {
    let (ta, hb) = (kept(a), kept(b));
    let mut out = vec![];
    for k in (1..=ta.len().min(hb.len()).min(MAX_OVERLAP)).rev() {
        let pairs: Vec<(&String, &String)> = ta[ta.len() - k..].iter().zip(&hb[..k]).collect();
        if pairs.iter().all(|(x, y)| same_line(x, y))
            && pairs.iter().any(|(x, _)| lp(&norm(x), false).0.is_some())
        {
            out.push(k);
        }
    }
    out
}

fn join(shots: &[Vec<String>], ks: &[usize]) -> Vec<String> {
    let mut out = kept(&shots[0]);
    for (shot, &k) in shots[1..].iter().zip(ks) {
        out.extend(kept(shot).into_iter().skip(k));
    }
    out
}

pub fn candidates(shots: &[Vec<String>]) -> Vec<Vec<String>> {
    if shots.len() <= 1 {
        return vec![shots.first().map(|s| kept(s)).unwrap_or_default()];
    }
    let per_seam: Vec<Vec<usize>> = shots
        .windows(2)
        .map(|w| overlaps(&w[0], &w[1]).into_iter().chain([0]).collect())
        .collect();
    let base: Vec<usize> = per_seam.iter().map(|o| o[0]).collect();
    let mut trials = vec![base.clone()];
    for (i, opts) in per_seam.iter().enumerate() {
        for &k in &opts[1..] {
            let mut t = base.clone();
            t[i] = k;
            trials.push(t);
        }
    }
    let mut seen: Vec<Vec<usize>> = vec![];
    let mut out = vec![];
    for ks in trials {
        if !seen.contains(&ks) {
            out.push(join(shots, &ks));
            seen.push(ks);
        }
    }
    out
}
