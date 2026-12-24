
use crate::Error;
use crate::engine;
use crate::py::{self, NULL, Picker, Py, truthy};
use crate::taxonomy::{OUTFLOW_ROLES, Taxonomy};
use aho_corasick::AhoCorasick;
use money_core::{Cents, Day};
use serde_json::Value;
use std::borrow::Cow;
use std::cell::OnceCell;

#[derive(Clone)]
pub struct Targets<'a> {
    pub name: &'a str,
    pub merchant_name: &'a str,
    low: [OnceCell<String>; 3],
}

impl<'a> Targets<'a> {
    pub fn new(name: &'a str, merchant_name: &'a str) -> Self {
        Targets { name, merchant_name, low: Default::default() }
    }

    fn get(&self, f: Field) -> &str {
        match f {
            Field::Any => self.low[0].get_or_init(|| format!("{} {}", self.name, self.merchant_name).to_lowercase()),
            Field::Name => self.low[1].get_or_init(|| self.name.to_lowercase()),
            Field::Merchant => self.low[2].get_or_init(|| self.merchant_name.to_lowercase()),
        }
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Field {
    Any,
    Name,
    Merchant,
}

pub struct Rule<'a> {
    pub v: &'a Value,
    pat: String,
    field: Field,
}

impl<'a> Rule<'a> {
    pub fn new(r: &'a Value) -> Self {
        let field = match if r.t("field") { r.s("field") } else { "any" } {
            "any" => Field::Any,
            "name" => Field::Name,
            _ => Field::Merchant,
        };
        Rule { v: r, pat: r.s("pattern").to_lowercase(), field }
    }

    pub fn matches(&self, t: &Targets) -> bool {
        !self.pat.is_empty() && t.get(self.field).contains(&self.pat)
    }
}

/// Your rules as one search per field: a transaction's text is read once however many rules there are.
pub struct Rules<'a> {
    rules: Vec<Rule<'a>>,
    search: Vec<(Field, AhoCorasick, Vec<usize>)>,
}

impl<'a> Rules<'a> {
    pub fn new(rows: &'a [Value]) -> Self {
        let rules: Vec<Rule> = rows.iter().map(Rule::new).collect();
        let search = [Field::Any, Field::Name, Field::Merchant]
            .into_iter()
            .filter_map(|f| {
                let ids: Vec<usize> = (0..rules.len()).filter(|&i| rules[i].field == f && !rules[i].pat.is_empty()).collect();
                (!ids.is_empty()).then(|| (f, AhoCorasick::new(ids.iter().map(|&i| &rules[i].pat)).expect("rule patterns"), ids))
            })
            .collect();
        Rules { rules, search }
    }

    /// The rules that match, in their own order.
    pub fn matching(&self, t: &Targets) -> impl Iterator<Item = &'a Value> {
        let mut hits: Vec<usize> = Vec::new();
        for (field, find, ids) in &self.search {
            hits.extend(find.find_overlapping_iter(t.get(*field)).map(|m| ids[m.pattern().as_usize()]));
        }
        hits.sort_unstable();
        hits.dedup();
        hits.into_iter().map(|i| self.rules[i].v)
    }
}

#[derive(Clone)]
pub struct Tx<'a> {
    pub v: &'a Value,
    pub id: &'a str,
    pub id_v: &'a Value,
    pub date: &'a str,
    day: Result<Day, &'static str>,
    pub amount: Cents,
    pub pending: bool,
    pub split_of: Option<&'a str>,
    pub split_total: Option<&'a Value>,
    pub category: &'a str,
    pub merchant_key: &'a str,
    pub merchant_key_v: &'a Value,
    pub account_id: &'a str,
    pub pending_transaction_id: Option<&'a str>,
    pub confirmed: bool,
    pub updated_at: &'a Value,
    role: Option<&'a str>,
    pub spend: bool,
    pub targets: Targets<'a>,
}

impl<'a> Tx<'a> {
    pub fn new(v: &'a Value) -> Self {
        Self::picked(v, &mut Picker::new(FIELDS))
    }

    fn picked(v: &'a Value, picker: &mut Picker<'a, 15>) -> Self {
        let got = picker.pick(v);
        let f = got.map(|x| x.unwrap_or(&NULL));
        let split_total = got[14];
        let s = |i: usize| f[i].as_str().unwrap_or("");
        let role = truthy(f[11]).then(|| s(11));
        let mut t = Tx {
            v,
            id: s(0),
            id_v: f[0],
            date: s(1),
            day: py::day_of(f[1]).map_err(|e| match e {
                Error::Py(n) => n,
                _ => "ValueError",
            }),
            amount: Cents(py::int_of(f[2])),
            pending: truthy(f[3]),
            split_of: truthy(f[4]).then(|| s(4)),
            split_total,
            category: s(5),
            merchant_key: s(6),
            merchant_key_v: f[6],
            account_id: s(7),
            pending_transaction_id: f[8].as_str(),
            confirmed: truthy(f[9]),
            updated_at: f[10],
            role,
            spend: false,
            targets: Targets::new(s(12), s(13)),
        };
        t.spend = OUTFLOW_ROLES.contains(&t.role_of().as_ref());
        t
    }

    pub fn day(&self) -> Result<Day, Error> {
        self.day.map_err(Error::Py)
    }

    pub fn role_of(&self) -> Cow<'a, str> {
        match self.role {
            Some(r) => Cow::Borrowed(r),
            None => engine::role_of(self.v),
        }
    }

    pub fn role_with<'b>(&'b self, tax: &'b Taxonomy) -> &'b str {
        match self.role {
            Some(r) => r,
            None => engine::role_with(self.v, tax),
        }
    }

    pub fn bank_id(&self) -> &'a str {
        self.split_of.unwrap_or(self.id)
    }

    pub fn whole_cents(&self) -> Cents {
        self.split_total.map_or(self.amount, |v| Cents(py::int_of(v)))
    }
}

const FIELDS: [&str; 15] = [
    "transaction_id", "date", "amount_cents", "pending", "split_of", "category", "merchant_key", "account_id",
    "pending_transaction_id", "confirmed", "updated_at", "role", "name", "merchant_name", "split_total_cents",
];

pub fn view<'a>(rows: impl IntoIterator<Item = &'a Value>) -> Vec<Tx<'a>> {
    let mut picker = Picker::new(FIELDS);
    rows.into_iter().map(|t| Tx::picked(t, &mut picker)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn many_rules_find_what_each_rule_finds_alone() {
        let pats = ["coffee", "Coffee Bar", "fee", "", "bar 12", "CAF\u{c9}", "\u{130}", "r c", "12", "coffee", "zzz"];
        let rows: Vec<Value> = pats.iter().enumerate()
            .flat_map(|(i, p)| [json!("any"), json!("name"), json!("merchant_name"), Value::Null].map(|f| json!({"id": i, "pattern": p, "field": f})))
            .collect();
        let rules = Rules::new(&rows);
        for (name, merchant) in [("COFFEE BAR 12", "Coffee Bar"), ("bar", "coffee"), ("caf\u{e9} 1", "2"), ("\u{130}zmir", ""), ("", ""), ("12", "12 12")] {
            let t = Targets::new(name, merchant);
            let got: Vec<&Value> = rules.matching(&t).collect();
            let want: Vec<&Value> = rows.iter().filter(|r| Rule::new(r).matches(&t)).collect();
            assert_eq!(got, want, "{name} / {merchant}");
        }
    }
}
