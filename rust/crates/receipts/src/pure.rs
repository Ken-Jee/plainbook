use serde_json::{Value, json};

use crate::py::{self, Err};
use crate::{decode, grammar, json as js, parse};

fn s(v: &Value) -> &str {
    v.as_str().unwrap()
}

fn lines(v: &Value) -> Vec<String> {
    v.as_array()
        .unwrap()
        .iter()
        .map(|x| s(x).to_string())
        .collect()
}

fn pos(text: &str, p: isize) -> isize {
    if p < 0 {
        p
    } else {
        py::char_at(text, p as usize) as isize
    }
}

pub fn call(name: &str, a: &[Value]) -> Result<Value, Err> {
    Ok(match name {
        "receipts.to_cents" => json!(parse::to_cents(s(&a[0]), s(&a[1]))?),
        "receipts.last_price" => {
            let text = s(&a[0]);
            let (c, st, en) = parse::last_price(text, a[1].as_bool().unwrap())?;
            json!([c, pos(text, st), pos(text, en)])
        }
        "receipts.fuzzy_has" => json!(parse::fuzzy_has(s(&a[0]), s(&a[1]), a[2].as_f64().unwrap())),
        "receipts.parse_rate" => json!(parse::parse_rate(
            s(&a[0]),
            a[1].as_u64().unwrap() as usize
        )?),
        "receipts.normalize_desc" => json!(parse::normalize_desc(s(&a[0]))),
        "receipts.upc_ok" => json!(parse::upc_ok(a[0].as_str())?),
        "receipts.grammar_money" => {
            let text = s(&a[0]);
            let (c, st, en, neg) = grammar::money(text);
            json!([c, pos(text, st), pos(text, en), neg])
        }
        "receipts.grammar_clean" => json!(grammar::clean(s(&a[0]))),
        "receipts.parse" => js::reading(&parse::parse(s(&a[0]), &lines(&a[1]), a[2].as_str())),
        "receipts.parse_v2" => {
            js::reading(&grammar::parse_v2(s(&a[0]), &lines(&a[1]), a[2].as_str()))
        }
        "receipts.decode" | "receipts.decode_v2" => js::solved(&decode::decode(
            &js::shots(&a[0]),
            a[1].as_str(),
            a.get(2).filter(|m| !m.is_null()),
        )?),
        other => panic!("unknown function {other}"),
    })
}
