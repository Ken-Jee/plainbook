//! What the Activity search box finds. `moneyhub_oss/search.py` is the twin: both run `tests/data/search-cases.json`.
//!
//! Every word must match somewhere in the charge, in any order: its text, its month or year, or its amount.
use crate::{pages::py_float, unicode};

const MONTHS: [&str; 12] =
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"];

struct Word {
    text: String,
    money: Option<(i64, i64)>,
    month: Option<String>,
    year: bool,
}

pub(crate) struct Search {
    phrase: String,
    cents: Option<i64>,
    words: Vec<Word>,
}

/// The cents a typed amount covers: "127" is $127.00 to $127.99, "127.28" is that amount only.
fn money_range(word: &str) -> Option<(i64, i64)> {
    let w = word.strip_prefix(['-', '+']).unwrap_or(word);
    let w = w.strip_prefix('$').unwrap_or(w);
    let w = w.strip_suffix('$').unwrap_or(w);
    let (whole, part) = match w.split_once('.') {
        Some((_, "")) => return None,
        Some((whole, part)) => (whole, part),
        None => (w, ""),
    };
    let digits = whole.replace(',', "");
    let all = |s: &str| s.bytes().all(|b| b.is_ascii_digit());
    if (w.is_empty() || whole.starts_with(',')) || !all(&digits) || !all(part) || part.len() > 2 || digits.len() > 13 {
        return None;
    }
    let low = format!("0{digits}{part:0<2}").parse::<i64>().ok()?;
    Some((low, low + [99, 9, 0][part.len()]))
}

fn month(word: &str) -> Option<String> {
    let i = MONTHS.iter().position(|m| *m == word || m[..3] == *word || (word == "sept" && *m == "september"))?;
    Some(format!("{:02}", i + 1))
}

impl Search {
    /// None when nothing was typed.
    pub(crate) fn new(text: &str) -> Option<Search> {
        let phrase = unicode::strip(text).to_lowercase();
        if phrase.is_empty() {
            return None;
        }
        // The whole search as one number.
        let cents = py_float(&phrase.replace(['$', ','], ""))
            .map(|f| (f * 100.0).round_ties_even())
            .filter(|x| x.abs() < 9.2e18)
            .map(|x| x as i64);
        let spaced = phrase.replace("$ ", "$");
        // A set: one word typed thousands of times is looked for once.
        let words = spaced
            .split(unicode::is_space)
            .map(|w| w.trim_end_matches(['.', ',', ';', ':']))
            .filter(|w| w.chars().any(char::is_alphanumeric))
            .collect::<std::collections::BTreeSet<_>>()
            .into_iter()
            .map(|w| Word {
                text: w.to_string(),
                money: money_range(w),
                month: month(w),
                year: w.len() == 4 && (w.starts_with("19") || w.starts_with("20")) && w.bytes().all(|b| b.is_ascii_digit()),
            })
            .collect();
        Some(Search { phrase, cents, words })
    }

    /// `hay` is the charge's text in lower case.
    pub(crate) fn hit(&self, date: &str, amount_cents: i64, hay: &str) -> bool {
        let cents = amount_cents.checked_abs();
        if (cents.is_some() && cents == self.cents) || hay.contains(&self.phrase) {
            return true;
        }
        !self.words.is_empty()
            && self.words.iter().all(|w| {
                cents.zip(w.money).is_some_and(|(c, (low, high))| low <= c && c <= high)
                    || w.month.as_deref().is_some_and(|m| date.get(5..7) == Some(m))
                    || (w.year && date.get(..4) == Some(&w.text))
                    || hay.contains(&w.text)
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pages::search_text;
    use serde_json::Value;

    #[test]
    fn every_word_matches_somewhere_in_the_charge() {
        let cases: Value = serde_json::from_str(include_str!("../../../../tests/data/search-cases.json")).unwrap();
        for case in cases["searches"].as_array().unwrap() {
            let search = Search::new(case[0].as_str().unwrap()).unwrap();
            let mut found: Vec<&str> = cases["charges"].as_object().unwrap().iter()
                .filter(|(_, c)| {
                    let hay = search_text(c, &c["path"].as_str().unwrap().to_lowercase(), &c["account"].as_str().unwrap().to_lowercase());
                    search.hit(c["date"].as_str().unwrap(), c["amount_cents"].as_i64().unwrap(), &hay)
                })
                .map(|(k, _)| k.as_str())
                .collect();
            let mut want: Vec<&str> = case[1].as_array().unwrap().iter().map(|x| x.as_str().unwrap()).collect();
            found.sort();
            want.sort();
            assert_eq!(found, want, "search {}", case[0]);
        }
    }
}
