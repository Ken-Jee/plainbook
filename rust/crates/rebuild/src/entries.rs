use crate::Error;
use crate::py::{self, Py};
use fancy_regex::{Captures, Regex};
use indexmap::IndexMap;
use money_core::{Cents, Day};
use serde_json::{Value, json};
use std::sync::LazyLock;
use foldhash::{HashSet, HashSetExt};

pub const ENTRY_ACCOUNT: &str = "entry";
pub const ENTRY_PREFIX: &str = "entry:";
pub const MAX_CENTS: Cents = Cents(1_000_000);
pub const MAX_BACK_DAYS: i64 = 120;
pub const MAX_KEEP_DAYS: i64 = 3000;
const WEEKDAYS: [&str; 7] = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const FILLER: &[&str] = &[
    "money", "m", "spent", "spend", "paid", "pay", "bought", "buy", "on", "for", "at", "the", "a", "an", "to", "of", "in", "and", "today",
    "yesterday", "dollars", "dollar", "bucks", "usd", "got", "received", "from", "was", "i", "my", "me", "just", "last",
];
const NOT_A_TWIN: [&str; 5] = ["TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS", "INCOME", "LOAN_DISBURSEMENTS"];
const NUM: &str = r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,6}(?:[.,]\d{1,2})?";

static IN_WORDS: LazyLock<Regex> =
    LazyLock::new(|| py::re(r"\b(?i:got|received|receive|income|paid me|refund|refunded|earned|deposit|deposited|sold)\b"));
static VERBS: LazyLock<Regex> = LazyLock::new(|| py::re(r"^(?i:money|m|spent|spend|paid|pay|bought|buy|cash|got|received)\b"));
pub static AMOUNT: LazyLock<Regex> = LazyLock::new(|| {
    py::re(&format!(
        r"(?<![\w/.])([-+])?\$\s?({NUM})(?!\.?\d|,\d|\w|[/:]\d)|(?<![\w/.$])(?<!\d[,:])([-+])?({NUM})(?!\.?\d|,\d|[\w/%:])"
    ))
});
// "50 cents", "50¢" and "50c" are cents.
static CENT_SIGN: LazyLock<Regex> = LazyLock::new(|| py::re(r"(?<=\d)\s?[¢￠]"));
static JOINED_CENTS: LazyLock<Regex> = LazyLock::new(|| py::re(r"(?<=\d)(?i:c(?:ents?)?)\b"));
static CENTS: LazyLock<Regex> = LazyLock::new(|| py::re(r"^[\s-]?(?i:cents?|pennies)\b"));
// The number alone is not the amount: "$2 grand", "$1 200", "$1 and 50 cents", "one dollar 50 cents", "50 ct", "3 quarters".
static TIMES: LazyLock<Regex> =
    LazyLock::new(|| py::re(r"^[\s-]?(?i:k(?!-)|hundred|thousand|grand|mil|million|bn|billion|lakhs?|crores?)\b"));
static SPLIT_DOLLARS: LazyLock<Regex> = LazyLock::new(|| {
    py::re(r"^[-+]?\$\s?(?i:(?:[1-9]['’ ]\d{3}|10['’ ]000)(?![\w%/:])|[\d,]+(?:\s?(?:dollars?|bucks))?,?\s(?:(?:and|&)\s)?\d{1,2}\s?(?:c|cents)\b)")
});
static DOLLARS_BEFORE: LazyLock<Regex> = LazyLock::new(|| py::re(r"\b(?i:dollars?|bucks?)[\s,]*(?:(?i:and|&)\s)?$"));
static COINS: LazyLock<Regex> =
    LazyLock::new(|| py::re(r"^[\s-]?(?i:c(?![#+-]|\s?(?:batter|cell))|cts?(?!\s?scan)|dimes|nickels|quarters)\b"));
// Money in another currency: a sign or code beside the number, or a currency word after it.
const SIGN: &str = "[¢-¥֏؋৲৳฿៛₠-⃀﷼￠￡￥￦]";
const CODE: &str = "(?:eur|gbp|jpy|cad|aud|nzd|chf|cny|rmb|hkd|sgd|inr|krw|mxn|brl|sek|nok|dkk|pln|czk|huf|ils|zar|thb|idr|myr|twd|vnd|aed|kr)";
const OTHER_DOLLARS: &str = r"(?:canadian|australian|new zealand|hong kong|singapore)\s(?:dollars?|bucks)";
const COIN: &str = r"(?:euros?|pounds?|quid|pence|yen|yuan|won(?!\s?ton)|rupees?|pesos?|francs?|kron[aeo]r?|zloty|forint|rou?bles?|lira|shekels?|baht|ringgit|rupiah|dirhams?|riyals?|rand|reais|centavos?|centimes?|円|元|원)";
static FOREIGN: LazyLock<Regex> = LazyLock::new(|| {
    py::re(&format!(
        r"(?i:{SIGN}\s?\d|\d\s?{SIGN}|\b{CODE}\s?\d|\d\s?(?:{CODE}|{COIN}|{OTHER_DOLLARS})\b|(?<!\w)(?:ca?|cad|au?|aud|nz|hk|s|r|mx|nt)\$\s?\d)"
    ))
});
// After $: "$40 CAD" and "$40 CAD for lunch" are Canadian dollars, "$40 CAD drawing course" is a course.
static FOREIGN_AFTER: LazyLock<Regex> = LazyLock::new(|| {
    py::re(&format!(r"^\s?(?i:{CODE}\b(?!\s+(?!(?:for|on|at|in|to|from|and|today|yesterday)\b)\w)|{OTHER_DOLLARS}\b)"))
});
const LETTER: &str = "A-Za-zÀ-ÖØ-öø-\u{1fff}\u{2c00}-\u{2dff}\u{3040}-\u{d7ff}\u{f900}-\u{fdff}";
static MD: LazyLock<Regex> = LazyLock::new(|| py::re(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?\b"));
static YESTERDAY: LazyLock<Regex> = LazyLock::new(|| py::re(r"\byesterday\b"));
static WEEKDAY_RES: LazyLock<Vec<Regex>> =
    LazyLock::new(|| WEEKDAYS.iter().map(|w| py::re(&format!(r"\b(last )?(?:on )?{w}\b"))).collect());
static THOUSANDS: LazyLock<Regex> = LazyLock::new(|| py::re(r"^(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?)$"));
static WORDS: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!("[{LETTER}][{LETTER}'’&.-]*")).expect("pattern"));
static ALNUM: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-z0-9]+").expect("pattern"));

/// `parse` found an amount that its number alone does not say, like "$2 grand".
pub const UNCLEAR: &str = "UnclearAmount";

fn not_entry() -> Error {
    Error::Py("NotAnEntry")
}

fn captures<'t>(r: &Regex, s: &'t str) -> Option<Captures<'t, str>> {
    r.captures(s).ok().flatten()
}

fn found(r: &Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

fn group<'t>(c: &Captures<'t, str>, i: usize) -> Option<&'t str> {
    c.get(i).map(|m| m.as_str()).filter(|s| !s.is_empty())
}

/// `body` with its cents as a word: "50¢ gum" and "50c gum" become "50 cents gum".
fn cents_in_words(body: &str) -> String {
    let body = CENT_SIGN.replace_all(body, " cents ");
    if found(&AMOUNT, &body) { body.into_owned() } else { JOINED_CENTS.replace_all(&body, " cents").into_owned() }
}

/// The amount is in another currency; `body` is the line without its verb and date.
pub fn foreign_money(body: &str) -> bool {
    let body: &str = &cents_in_words(body);
    let dollars = AMOUNT.captures_iter(body).filter_map(Result::ok).find(|h| group(h, 2).is_some());
    match dollars {
        Some(d) => found(&FOREIGN_AFTER, &body[d.get(0).expect("match").end()..]),
        None => found(&FOREIGN, body),
    }
}

pub fn parse(text: &str, today: Day) -> Result<Value, Error> {
    let raw = text.split(py::isspace).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ");
    if raw.is_empty() || raw.chars().count() > 300 {
        return Err(not_entry());
    }
    let verb = captures(&VERBS, &raw).map(|c| c.get(0).expect("match").end());
    let mut body = match verb {
        Some(end) => py::strip(&raw[end..]).to_string(),
        None => raw.clone(),
    };
    let mut day = today;
    if let Some(md) = captures(&MD, &body) {
        let m = py::int_str(md.get(1).expect("month").as_str())?;
        let dd = py::int_str(md.get(2).expect("day").as_str())?;
        let y = md.get(3).map(|g| g.as_str());
        let year = match y {
            Some(y) if y.chars().count() == 2 => 2000 + py::int_str(y)?,
            Some(y) => py::int_str(y)?,
            None => today.ymd().0 as i64,
        };
        day = py::date(year, m, dd).map_err(|_| not_entry())?;
        if day > today && y.is_none() {
            day = py::date(year - 1, m, dd)?;
        }
        let whole = md.get(0).expect("match");
        body = py::strip(&format!("{} {}", &body[..whole.start()], &body[whole.end()..])).to_string();
    }
    let low = body.to_lowercase();
    if found(&YESTERDAY, &low) {
        day = py::add_days(today, -1)?;
    } else {
        for (i, r) in WEEKDAY_RES.iter().enumerate() {
            if let Some(m) = captures(r, &low) {
                let mut back = (today.weekday() as i64 - i as i64).rem_euclid(7);
                if back == 0 && m.get(1).is_some() {
                    back = 7;
                }
                day = py::add_days(today, -back)?;
                break;
            }
        }
    }
    if day > today || today.days_since(day) > MAX_BACK_DAYS {
        return Err(not_entry());
    }
    if foreign_money(&body) {
        return Err(not_entry());
    }
    let body = cents_in_words(&body);
    let hits: Vec<Captures<str>> = AMOUNT.captures_iter(body.as_str()).filter_map(Result::ok).collect();
    let dollars: Vec<&Captures<str>> = hits.iter().filter(|h| group(h, 2).is_some()).collect();
    let pick = match (dollars.first(), hits.len()) {
        (Some(d), _) => *d,
        (None, 1) => &hits[0],
        _ => return Err(not_entry()),
    };
    let whole = pick.get(0).expect("match");
    let (before, at, mut after) = (&body[..whole.start()], &body[whole.start()..], &body[whole.end()..]);
    let unit = captures(&CENTS, after).map(|c| c.get(0).expect("match").end());
    if dollars.is_empty() && verb.is_none() && group(pick, 3).is_none() && unit.is_none() {
        return Err(not_entry());
    }
    let (sign, num) = if group(pick, 2).is_some() { (group(pick, 1), group(pick, 2)) } else { (group(pick, 3), group(pick, 4)) };
    let mut num = num.unwrap_or("").to_string();
    if found(&THOUSANDS, &num) {
        num = num.replace(',', "");
    }
    let ascii: String = num.replace(',', ".").chars().map(|c| py::decimal(c).map_or(c, |d| char::from(b'0' + d as u8))).collect();
    let f: f64 = ascii.parse().map_err(|_| Error::Py("ValueError"))?;
    let whole_cents = unit.is_some() && f >= 1.0; // "0.50 cents" is half a dollar
    if found(&TIMES, after)
        || (if dollars.is_empty() { found(&COINS, after) } else { found(&SPLIT_DOLLARS, at) })
        || unit.is_some() && found(&DOLLARS_BEFORE, before)
        || whole_cents && (!dollars.is_empty() || f.fract() != 0.0)
    {
        return Err(Error::Py(UNCLEAR));
    }
    after = &after[unit.unwrap_or(0)..];
    let cents = Cents(if whole_cents { f as i64 } else { py::round_half_even(f * 100.0) });
    if !(Cents(1)..=MAX_CENTS).contains(&cents) {
        return Err(not_entry());
    }
    let incoming = sign == Some("+") || (sign != Some("-") && found(&IN_WORDS, &raw));
    let rest = format!("{before} {after}");
    let words: Vec<&str> = WORDS
        .find_iter(&rest)
        .filter_map(Result::ok)
        .map(|m| m.as_str())
        .filter(|w| {
            let l = w.to_lowercase();
            !FILLER.contains(&l.as_str()) && !WEEKDAYS.contains(&l.as_str())
        })
        .collect();
    let joined = words.join(" ");
    let note = match py::head(&joined, 80) {
        "" if incoming => "Money in",
        "" => "Cash",
        n => n,
    };
    Ok(json!({"amount_cents": if incoming { cents } else { -cents }, "date": day.iso(), "note": note}))
}

fn tokens(s: &str, min: usize) -> HashSet<String> {
    ALNUM.find_iter(&s.to_lowercase()).filter_map(Result::ok).map(|m| m.as_str().to_string()).filter(|w| w.len() >= min).collect()
}

fn num_eq(a: &Value, b: &Value) -> bool {
    match (a.as_i64(), b.as_i64()) {
        (Some(x), Some(y)) => x == y,
        _ => match (a.as_f64(), b.as_f64()) {
            (Some(x), Some(y)) => x == y,
            _ => a == b,
        },
    }
}

pub struct Bank<'a> {
    pub row: &'a Value,
    pub id: &'a Value,
    pub amount: &'a Value,
    primary: &'a Value,
    date: &'a Value,
}

impl<'a> Bank<'a> {
    pub fn view(rows: &'a [Value]) -> Vec<Self> {
        let mut picker = py::Picker::new(["transaction_id", "amount_cents", "category_primary", "date"]);
        rows.iter()
            .map(|row| {
                let f = picker.pick(row).map(|x| x.unwrap_or(&py::NULL));
                Bank { row, id: f[0], amount: f[1], primary: f[2], date: f[3] }
            })
            .collect()
    }
}

pub fn match_bank(entries: &[Value], bank: &[Bank]) -> Result<IndexMap<i64, String>, Error> {
    let mut out = IndexMap::new();
    let mut taken: HashSet<String> = HashSet::new();
    let mut sorted: Vec<&Value> = entries.iter().collect();
    sorted.sort_by(|a, b| (a.s("date"), a.i("id")).cmp(&(b.s("date"), b.i("id"))));
    for e in sorted {
        if e.s("state") == "dismissed" {
            continue;
        }
        let Ok(d) = py::day_of(e.at("date")) else { continue };
        let amount = e.at("amount_cents");
        let mut cands: Vec<&Value> = Vec::new();
        for b in bank {
            if !num_eq(b.amount, amount) || taken.contains(b.id.as_str().unwrap_or("")) {
                continue;
            }
            if NOT_A_TWIN.contains(&b.primary.as_str().unwrap_or("")) {
                continue;
            }
            let k = py::day_of(b.date)?.days_since(d);
            if (-2..=5).contains(&k) {
                cands.push(b.row);
            }
        }
        if cands.len() > 1 {
            let toks = tokens(e.s("note"), 3);
            cands.retain(|t| {
                let theirs = tokens(&format!("{} {}", t.s("name"), t.s("merchant_name")), 0);
                toks.iter().any(|w| theirs.contains(w))
            });
        }
        if cands.len() == 1 {
            let tid = cands[0].s("transaction_id").to_string();
            out.insert(e.i("id"), tid.clone());
            taken.insert(tid);
        }
    }
    Ok(out)
}

fn usable_day(v: &Value, today: Day) -> bool {
    let s = match v {
        Value::String(s) => s.clone(),
        v if !py::truthy(v) => String::new(),
        v => crate::engine::str_or_empty(v),
    };
    match py::day10(&s) {
        Ok(d) => d <= today && today.days_since(d) <= MAX_KEEP_DAYS,
        Err(_) => false,
    }
}

pub fn raw_rows(entries: &[Value], matched: &IndexMap<i64, String>, today: Day) -> Vec<Value> {
    let mut out = Vec::new();
    for e in entries {
        if e.s("state") == "dismissed" || matched.contains_key(&e.i("id")) || !usable_day(e.at("date"), today) {
            continue;
        }
        out.push(json!({"transaction_id": format!("{ENTRY_PREFIX}{}", e.i("id")), "account_id": ENTRY_ACCOUNT,
            "date": py::head(e.s("date"), 10), "authorized_date": null, "amount_cents": e.at("amount_cents"), "currency": "USD",
            "name": py::or(e.at("note"), &json!("Entry")), "merchant_name": null, "pending": 0, "pending_transaction_id": null,
            "category_primary": null, "category_detailed": null, "payment_channel": "entry", "updated_at": e.at("updated_at"),
            "entry_id": e.at("id"), "entry_category": e.at("category"), "entry_confirmed": e.s("cat_state") == "user"}));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(text: &str) -> Option<(i64, String)> {
        parse(text, Day::parse_iso("2030-06-15").unwrap()).ok().map(|e| (e.i("amount_cents"), e.s("note").to_string()))
    }

    #[test]
    fn other_money_is_refused_not_stored_as_dollars() {
        for text in ["spent 3000 yen on ramen", "paid €20 for lunch", "paid 20€ lunch", "lunch €20", "paid 20 EUR", "$20 CAD", "$20 CAD for lunch", "C$20 lunch",
                     "paid ¥3,000", "spent 50 centavos", "paid 5 canadian dollars tea", "paid 20円", "paid 20 pounds"] {
            assert!(foreign_money(text) && p(text).is_none(), "{text}");
        }
        for (text, cents, note) in [("€20 ($22) lunch", -2200, "lunch"), ("$12 pound cake", -1200, "pound cake"), ("2 pounds beef $12", -1200, "pounds beef"),
                                    ("paid 20 dollars for euro adapter", -2000, "euro adapter"), ("paid 20 won ton soup", -2000, "won ton soup"),
                                    ("$40 CAD drawing course", -4000, "CAD drawing course"), ("$20 aud cable", -2000, "aud cable")] {
            assert_eq!(p(text), Some((cents, note.to_string())), "{text}");
        }
    }

    #[test]
    fn cents_and_round_numbers_are_never_saved_as_that_many_dollars() {
        let cases: Value = serde_json::from_str(include_str!("../../../../tests/data/quick-add.json")).unwrap();
        for c in cases["saved"].as_array().unwrap() {
            let text = c[0].as_str().unwrap();
            assert_eq!(p(text), Some((c[1].as_i64().unwrap(), c[2].as_str().unwrap().to_string())), "{text}");
        }
        for text in cases["refused"].as_array().unwrap().iter().filter_map(Value::as_str) {
            assert!(matches!(parse(text, Day::parse_iso("2030-06-15").unwrap()), Err(Error::Py(UNCLEAR))), "{text}");
        }
        assert_eq!(p("spent 12:50 lunch"), None); // it was $50
    }

    #[test]
    fn a_note_keeps_its_letters() {
        for (text, note) in [("spent $4.50 at Café Luna", "Café Luna"), ("$5 Crème brûlée", "Crème brûlée"), ("$5 Joe’s", "Joe’s"), ("$5 Łódź", "Łódź"),
                             ("$5 日本 ramen", "日本 ramen"), ("$5 — tea", "tea"), ("$5 pizza 🍕", "pizza"), ("$5 cafe\u{301}", "cafe\u{301}")] {
            assert_eq!(p(text).unwrap().1, note, "{text}");
        }
    }
}
