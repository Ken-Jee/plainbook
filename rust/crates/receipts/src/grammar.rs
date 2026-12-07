use std::sync::LazyLock;

use money_core::Cents;
use serde_json::{Value, json};

use crate::parse::{self, Item, Reading, TENDER_WORDS, lp};
use crate::py::{self, group, named, rx};

static PACK_DATA: LazyLock<std::collections::BTreeMap<String, Value>> = LazyLock::new(|| {
    let mut packs = std::collections::BTreeMap::new();
    if let Ok(dir) = std::env::var("MONEYHUB_RECEIPT_PACKS") {
        if let Ok(entries) = std::fs::read_dir(dir) {
            for path in entries.flatten().map(|e| e.path()).filter(|p| p.extension().is_some_and(|s| s == "json")) {
                if let Some(name) = path.file_stem().and_then(|s| s.to_str()) {
                    if let Ok(raw) = std::fs::read(&path) {
                        if let Ok(value) = serde_json::from_slice::<Value>(&raw) { packs.insert(name.to_string(), value); }
                    }
                }
            }
        }
    }
    packs
});
static GENERIC: LazyLock<Value> = LazyLock::new(|| json!({"pack": "generic", "version": 1}));
static EMPTY: LazyLock<Value> = LazyLock::new(|| json!({}));

const V1_TEMPLATES: [&str; 3] = ["walmart", "target", "costco"];


rx!(
    MONEY,
    concat!(
        r"(?<![0-9.,/:])(?P<lead>[-(]\s?)?\$?\s?(?P<lead2>-\s?)?(?P<w>[0-9]{1,5}|[0-9]{1,3}(?:,[0-9]{3})+|(?<![^\s$*(-])(?=\.))[.,](?P<f>[0-9]{2})",
        r"(?P<f4>[0-9]{2})?(?![0-9%])(?P<trail>\s?-(?![0-9])|\)|\s?CR\b)?"
    )
);
rx!(
    INLINE_QTY,
    at_start,
    r"[A-Z]{3}.*?\s([0-9]{1,3}(?:[.,][0-9]{1,3})?)\s*(?:LB|LBS|KG)?\s*@\s*\$?\s*[0-9]{0,4}[.,][0-9]{2,4}"
);
rx!(
    WEIGHT,
    r"([0-9]+(?:[.,][0-9]+)?)\s*(?:LB|LBS|KG|OZ)\b\s*[@&]\s*\$?\s*([0-9]{1,4}[.,][0-9]{2})"
);
rx!(
    WEIGHT_LOOSE,
    concat!(
        r"[0-9]\s*(?:LB|LBS|KG)\b.*@|@\s*\$?[0-9]+[.,][0-9]{2}\s*/\s*(?:LB|KG)\b|",
        r"\b[0-9]{1,3}[.,][0-9]{3}\s?(?:GAL|G)\b|PRICE\s?/\s?GAL"
    )
);
rx!(
    QTY,
    at_start,
    r"^\s*(?:QTY\s*)?([0-9]{1,3})\s*(?:EA|PC)?\s*(?:@|X\s)\s*\$?\s*([0-9]{0,4}[.,][0-9]{2})"
);
rx!(
    QTY_SPLIT,
    at_start,
    r"^\s*[0-9]{1,3}\s*@\s*[0-9]{1,2}\s*/\s*\$?\s*[0-9]{0,4}[.,][0-9]{2}"
);
rx!(
    LEAD_MONEY,
    at_start,
    r"^\$?\s?([0-9]{0,5})[.,]([0-9]{2})\s+([A-Z][A-Z ]{2,})$"
);
rx!(
    MULTI,
    at_start,
    r"\b([0-9]{1,2})\s*(?:FOR|/)\s*\$?\s*([0-9]{1,4}[.,]?[0-9]{0,2})\b"
);
rx!(
    QTY_MULTI,
    at_start,
    r"^\s*([0-9]{1,3})\s*@\s*([0-9]{1,2})\s*FOR\s*\$?\s*([0-9]{1,4}[.,][0-9]{2})"
);
rx!(RATE, r"(?<![0-9.])([0-9]{1,2}(?:[.,][0-9]{1,5})?)\s*%");
rx!(
    SAVINGS,
    concat!(
        r"\b(YOU SAVED|YOU SAVE|SAVINGS|SAVED|BOGO|REG(?:ULAR)? PRICE|WAS \$?[0-9]|SALE PRICE|PRICE YOU PAY|",
        r"MEMBER SAVINGS|TOTAL SAVINGS|SPECIAL PRICE)\b"
    )
);
rx!(
    DISCOUNT,
    concat!(
        r"\b(PROMOTION|PROMO|COUPON|CPN|DISCOUNT|DISC|MARKDOWN|INSTANT SAV\w*|MFR|STORE CPN|PRICE CUT|",
        r"MEMBER DEAL|OFF)\b|^DC\s|^SC\s"
    )
);
rx!(
    SUBTOTAL,
    r"\b(SUB\s?-?\s?TOTAL|ORDER TOTAL|NET TOTAL|MERCHANDISE TOTAL|ITEM TOTAL|SUBTTL|GAS TOTAL|FUEL TOTAL)\b"
);
rx!(
    FUEL,
    r"\b(UNL\w*|UNLD|REGULAR|REG|PREMIUM|PREM|PLUS|MID ?GRADE|DIESEL|SUPER|E85)\b"
);
rx!(CODE, at_start, r"^[0-9]{8,14}$");
rx!(
    TAX,
    r"\b(SALES TAX|TAX(?:ES)?|VAT|HST|GST|PST|TIP|GRATUITY|SERVICE CHARGE)\b|\bTAX\s?[0-9]"
);
rx!(
    NOT_TAX,
    r"\bTAX(?:ABLE)?\s+(?:ITEMS|TOTAL)\b|\bPRE-?TAX\b|NON-?TAX"
);
rx!(
    TOTAL,
    concat!(
        r"\b(GRAND TOTAL|TOTAL DUE|AMOUNT DUE|BALANCE DUE|TOTAL AMOUNT|TOTAL SALE|SALE TOTAL|TOTAL|BALANCE|",
        r"FUEL SALE)\b"
    )
);
rx!(
    TENDER,
    concat!(
        r"\b(VISA|MASTER\s?CARD|MASTER|MC|AMEX|AMERICAN EXPRESS|DISCOVER|DEBIT|CREDIT|CASH|CHANGE|TEND(?:ER(?:ED)?)?|",
        r"PAYMENT|PYMT|PAID|EBT|GIFT ?CARD|APPROVED|AUTH\w*|CARD|CHARGE|US DEBIT|",
        r"REFUND CREDIT|AMOUNT|AMT)\b"
    )
);
rx!(
    HEADER,
    concat!(
        r"\b(TEL|PHONE|DATE|TIME|STORE\s?#|REG(?:ISTER)?\s?#?|CASHIER|SERVER|TABLE|GUEST|CHECK\s?#|ORDER\s?#|TRANS|",
        r"MANAGER|INVOICE|TERMINAL|OPERATOR|STATION|ACCOUNT|ACCT|REFERENCE|REF\s?#|AUTH|TRACE|SEQ|",
        r"BATCH|APPROVAL)\b"
    )
);
rx!(
    COUNT,
    r"\b(ITEMS?\s*SOLD|ITEM\s*COUNT|ITEMS\s*PURCHASED|NUMBER OF ITEMS|TOTAL ITEMS|# ITEMS)\b\s*:?\s*=?\s*([0-9]{1,3})"
);
rx!(
    REFUND,
    r"^\W*(REFUND ITEMS|RETURN ITEMS|RETURNED ITEMS|RETURNS?|REFUNDS?)\W*$"
);
rx!(CARD, r"X{4,}|\*{2,}[0-9X]|\bUSD\$?");
rx!(
    SAVED_SUFFIX,
    at_start,
    r"^(.*[0-9 ][.,][0-9]{2}[A-Z*]{0,2})\s+(?:YOU\s)?SAVED\s+\$?[0-9]*[.,][0-9]{2}\s*$"
);
rx!(
    FLAG_AFTER,
    at_start,
    r"^\s*(\*?[A-Za-z]{0,2}(?:\s[A-Za-z]{1,2})?|[0-9A-Z]{1,2})\s*$"
);
rx!(TAIL_JUNK, full, r"\s*[-=*]*\s*");
rx!(BEFORE_FLAG, r"\s([A-Za-z]{1,2})$");
rx!(RULE_LINE, full, r"[-=_*. #]+");
rx!(FUEL_UNIT, r"/\s?G\b|[0-9]G\b|\$\s?[0-9]");
rx!(TWO_CAPS, r"[A-Z].*[A-Z]");
rx!(
    DATE_TIME,
    r"\b[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}\b|\b[0-9]{1,2}:[0-9]{2}\b"
);
rx!(THREE, r"[A-Z]{3}");
rx!(FIVE_DIGITS, r"[0-9]{5,}");
rx!(RATE_ONE, full, r"[0-9]{1,2}(?:\.[0-9])?");
rx!(
    RATE_BARE,
    r"(?<![0-9.$])([0-9]{1,2}[.,][0-9]{3,5})(?![0-9])"
);
rx!(TAX_ON, r"\bON\s*\$?\s*([0-9]{1,5}[.,][0-9]{2})");
rx!(STORE_NO, r"STORE\s*#?\s*([0-9]{3,5})\b");
rx!(STORE_AT, r"SHOPPING AT STORE\s*([0-9]{3,5})\b");
rx!(STATE_ZIP, r"\b([A-Z]{2})\s+([0-9]{5})(?:-[0-9]{4})?\b");
rx!(LEAD_COUNT, at_start, r"^[0-9]{1,2}\s+");
rx!(FUEL_CUT, r"\s*(?:@|\$|\b[0-9]+[.,][0-9]{3})");
rx!(CODE_FIRST, at_start, r"^[0-9]{8,}\s");
rx!(GAS, r"\b(GAS|FUEL)\b");
rx!(CHANGE, r"\bCHANGE\b");
rx!(CASH_BACK, r"CASH\s?BACK");
rx!(GENERIC_TENDER, at_start, r"^(TENDER(?:ED)?|PAYMENT|PAID)\b");
rx!(DETAIL, at_start, r"^(AMOUNT|AMT|PURCHASE|TOTAL)\b");
rx!(DETAIL_CARD, r"\*[0-9X]{2,}");

const US_STATES: [&str; 51] = [
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
];
const NOTE_WORDS: [&str; 7] = [
    "F/S TOTAL",
    "FS TOTAL",
    "F/S BALANCE",
    "FS BALANCE",
    "EBT BALANCE",
    "FOOD STAMP",
    "REFUND VALUE",
];

pub fn clean(line: &str) -> String {
    py::ascii_squash(&py::nfkc(line).replace('，', ",").replace('。', "."))
}

pub fn load_pack(name: &str) -> &'static Value {
    PACK_DATA.get(name).unwrap_or(&GENERIC)
}


pub fn load_table(name: &str) -> &'static Value {
    PACK_DATA.get(name).unwrap_or(&EMPTY)
}


fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Object(o)) => !o.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
    }
}

fn strs(v: Option<&Value>) -> Vec<String> {
    v.and_then(|x| x.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default()
}

pub fn pack_flags(pack: &Value, key: &str) -> Vec<String> {
    strs(pack.get("flags").and_then(|f| f.get(key)))
}

fn words(pack: &Value, key: &str) -> Vec<String> {
    strs(pack.get("words").and_then(|w| w.get(key)))
}

fn has_word<S: AsRef<str>>(u: &str, ws: &[S]) -> bool {
    let padded = format!(" {u}");
    ws.iter()
        .any(|w| u.starts_with(w.as_ref()) || padded.contains(&format!(" {}", w.as_ref())))
}

pub fn detect_pack(lines: &[String]) -> &'static str {
    let up: Vec<String> = lines.iter().map(|l| parse::norm(l)).collect();
    let head = up.iter().take(7).cloned().collect::<Vec<_>>().join(" ");
    let every = up.join(" ");
    for name in PACK_DATA.keys().map(String::as_str) {
        let fp = load_pack(name).get("fingerprints").unwrap_or(&EMPTY);
        let header = strs(fp.get("header"));
        if header.iter().any(|w| parse::fuzzy_has(&head, w, 0.8))
            || header.iter().any(|w| every.contains(w.as_str()))
        {
            return name;
        }
        let min_body = fp.get("min_body").and_then(|v| v.as_u64()).unwrap_or(2) as usize;
        if strs(fp.get("body"))
            .iter()
            .filter(|w| every.contains(w.as_str()))
            .count()
            >= min_body
        {
            return name;
        }
    }
    "generic"
}

pub fn template_of(lines: &[String]) -> &'static str {
    let t = parse::detect_template(lines);
    if V1_TEMPLATES.contains(&t) {
        t
    } else {
        detect_pack(lines)
    }
}

#[derive(Debug, Clone)]
struct Line {
    c: String,
    u: String,
    amount: Option<Cents>,
    neg: bool,
    head: String,
    flag: Option<String>,
    kind: &'static str,
}

pub fn money(u: &str) -> (Option<Cents>, isize, isize, bool) {
    for m in MONEY.all(u).iter().rev() {
        let w = m.get(0).unwrap();
        let tail = &u[w.end()..];
        if !py::strip(tail).is_empty() && !FLAG_AFTER.hit(tail) && !TAIL_JUNK.hit(tail) {
            continue;
        }
        let whole = named(m, "w").unwrap_or("").replace(',', "");
        let whole: i64 = if whole.is_empty() {
            0
        } else {
            whole.parse().unwrap()
        };
        let mut cents = whole * 100 + named(m, "f").unwrap().parse::<i64>().unwrap();
        if let Some(f4) = named(m, "f4") {
            cents += i64::from(f4.parse::<i64>().unwrap() >= 50);
        }
        let lead = format!(
            "{}{}",
            named(m, "lead").unwrap_or(""),
            named(m, "lead2").unwrap_or("")
        );
        let neg = lead.contains('-') || lead.contains('(') || named(m, "trail").is_some();
        return (
            Some(Cents(cents)),
            w.start() as isize,
            w.end() as isize,
            neg,
        );
    }
    (None, -1, -1, false)
}

fn trim_dollar_end(s: &str) -> &str {
    s.trim_end_matches(|c: char| c == '$' || py::isspace(c))
}

fn features(raw: &str, pack: &Value) -> Line {
    let c = clean(raw);
    let u = c.to_ascii_uppercase();
    let mut ln = Line {
        head: u.clone(),
        c,
        u,
        amount: None,
        neg: false,
        flag: None,
        kind: "other",
    };
    if let Some(m) = SAVED_SUFFIX.caps(&ln.u.clone()) {
        let g = group(&m, 1).to_string();
        ln.c = ln.c[..g.len()].to_string();
        ln.u = g;
    }
    let (cents, st, en, neg) = money(&ln.u);
    let Some(cents) = cents else {
        if let Some(m) = LEAD_MONEY.caps(&ln.u.clone()) {
            let w = group(&m, 1);
            ln.amount = Some(Cents(
                if w.is_empty() {
                    0
                } else {
                    w.parse::<i64>().unwrap()
                } * 100
                    + group(&m, 2).parse::<i64>().unwrap(),
            ));
            ln.head = group(&m, 3).trim().to_string();
            ln.kind = "lead";
        }
        return ln;
    };
    let (st, en) = (st as usize, en as usize);
    ln.amount = Some(cents);
    ln.neg = neg;
    ln.head = ln.u[..st].trim().to_string();
    let tail_c = ln.c[en..].trim();
    let fl = if tail_c.is_empty() {
        None
    } else {
        FLAG_AFTER.caps(tail_c)
    };
    if let Some(fl) = fl {
        ln.flag = Some(group(&fl, 1).to_string());
    } else {
        let before = pack_flags(pack, "before_price");
        let hc = ln.c[..st].trim_end();
        if let Some(mb) = BEFORE_FLAG.caps(hc) {
            let f = group(&mb, 1);
            if !before.is_empty()
                && before.iter().any(|b| b == f)
                && hc.len() > mb.get(0).unwrap().as_str().len() + 2
            {
                ln.flag = Some(f.to_string());
                let h = ln.u[..st].trim_end();
                ln.head = h[..h.len() - f.len()].trim().to_string();
            }
        }
    }
    ln.head = trim_dollar_end(&ln.head).trim().to_string();
    ln
}

fn weight_shape(u: &str) -> bool {
    WEIGHT.hit(u) || WEIGHT_LOOSE.hit(u) || QTY.hit(u) || QTY_MULTI.hit(u) || QTY_SPLIT.hit(u)
}

fn footer_kind(ln: &Line, pack: &Value) -> Option<&'static str> {
    let h = if ln.amount.is_some() { &ln.head } else { &ln.u };
    if has_word(h, &words(pack, "note")) || has_word(h, &NOTE_WORDS) {
        Some("note")
    } else if has_word(h, &words(pack, "subtotal")) || SUBTOTAL.hit(h) {
        Some("subtotal")
    } else if has_word(h, &words(pack, "tax")) || (TAX.hit(h) && !NOT_TAX.hit(h)) {
        Some("tax")
    } else if COUNT.hit(h) {
        Some("count")
    } else if REFUND.hit(h) && TENDER.hit(h) {
        Some("payment")
    } else if has_word(h, &words(pack, "total")) || TOTAL.hit(h) {
        Some("total")
    } else if TENDER.hit(h) {
        Some("payment")
    } else {
        None
    }
}

fn name_like(ln: &Line) -> bool {
    let h = if ln.amount.is_some() { &ln.head } else { &ln.u };
    if !TWO_CAPS.hit(h) || (ln.amount.is_none() && HEADER.hit(h)) {
        return false;
    }
    if DATE_TIME.hit(h) {
        return false;
    }
    if ln.amount.is_none() {
        return THREE.hit(h) && !FIVE_DIGITS.hit(h) && footer_kind(ln, &EMPTY).is_none();
    }
    true
}

fn classify(lines: &[String], pack: &Value) -> Vec<Line> {
    let mut out: Vec<Line> = lines.iter().map(|raw| features(raw, pack)).collect();
    let mut state = "head";
    let mut refund = false;
    for k in 0..out.len() {
        if out[k].kind == "codeprice" {
            continue;
        }
        let u = out[k].u.clone();
        if u.is_empty() || RULE_LINE.hit(&u) {
            out[k].kind = "other";
            continue;
        }
        if REFUND.hit(&u) && out[k].amount.is_none() {
            refund = true;
        }
        let fk = footer_kind(&out[k], pack);
        let ln = &out[k];
        if ln.amount.is_none() {
            let nxt = out.get(k + 1);
            if fk == Some("note") || (SAVINGS.hit(&u) && !weight_shape(&u)) {
                out[k].kind = "promo";
                continue;
            }
            if matches!(state, "head" | "items")
                && FUEL.hit(&u)
                && FUEL_UNIT.hit(&u)
                && fk.is_none()
            {
                out[k].kind = "fuel";
                state = "items";
                continue;
            }
            if weight_shape(&u) {
                out[k].kind = "weight";
                continue;
            }
            if matches!(state, "head" | "items")
                && nxt.is_some_and(|n| name_like(ln) && weight_shape(&n.u) && n.amount.is_some())
            {
                out[k].kind = "name";
                state = "items";
                continue;
            }
            if matches!(state, "head" | "items")
                && nxt.is_some_and(|n| {
                    THREE.hit(&u)
                        && !HEADER.hit(&u)
                        && n.amount.is_some()
                        && CODE.hit(&n.head)
                        && !n.neg
                })
            {
                out[k].kind = "name";
                out[k + 1].kind = "codeprice";
                state = "items";
                continue;
            }
            out[k].kind = "other";
            continue;
        }
        let head = ln.head.clone();
        let kind: &'static str;
        if ln.kind == "lead" {
            kind = match fk {
                Some(f @ ("subtotal" | "tax" | "total" | "payment")) => f,
                _ if state != "tail" => "promo",
                _ => "other",
            };
        } else if fk == Some("note") {
            kind = "promo";
        } else if head.is_empty() && ln.neg && matches!(state, "items" | "foot") {
            kind = "discount";
        } else if state != "tail" && (weight_shape(&u) || MULTI.hit(&head)) && fk.is_none() {
            kind = if INLINE_QTY.hit(&u) && !QTY.hit(&u) && name_like(ln) {
                "item"
            } else {
                "weight"
            };
            if kind == "item" && state == "head" {
                state = "items";
            }
        } else if SAVINGS.hit(&head)
            && !DISCOUNT.hit(&head)
            && !matches!(fk, Some("subtotal" | "tax" | "total"))
        {
            kind = "promo";
        } else if let Some(f @ ("subtotal" | "tax" | "total" | "count")) = fk {
            if f == "total" && state == "tail" && !has_word(&head, &words(pack, "total")) {
                kind = if TENDER.hit(&head) {
                    "payment"
                } else {
                    "other"
                };
            } else {
                kind = f;
                state = if f == "total" { "tail" } else { "foot" };
            }
        } else if fk == Some("payment") {
            kind = "payment";
            if matches!(state, "foot" | "tail") {
                state = "tail";
            }
        } else if state == "tail" {
            kind = if CARD.hit(&head) { "payment" } else { "other" };
        } else if DISCOUNT.hit(&head)
            || has_word(&head, &words(pack, "item_discount"))
            || has_word(&head, &words(pack, "receipt_discount"))
            || (ln.neg && !refund)
        {
            kind = "discount";
            if state == "head" {
                state = "items";
            }
        } else if name_like(ln) && matches!(state, "head" | "items" | "foot") {
            if state == "head" && HEADER.hit(&head) {
                kind = "other";
            } else {
                kind = "item";
                if state == "head" {
                    state = "items";
                }
            }
        } else {
            kind = "other";
        }
        out[k].kind = kind;
    }
    out
}

fn weight_into(it: &mut Item, u: &str) {
    if let Some(m) = WEIGHT.caps(u) {
        if let Some(w) = crate::dec::Dec::parse(&group(&m, 1).replace(',', ".")) {
            it.weight = Some((w, lp(group(&m, 2), false).0));
        }
        return;
    }
    if QTY_MULTI.hit(u) {
        return;
    }
    if let Some(m) = QTY.caps(u) {
        it.qty = Some((group(&m, 1).parse().unwrap(), lp(group(&m, 2), false).0));
    }
}

fn tax_into(r: &mut Reading, ln: &Line) {
    let h = &ln.head;
    let mut rate = None;
    if let Some(m) = RATE.caps(h) {
        let g = group(&m, 1);
        rate = parse::parse_rate(&g.replace(',', "."), 2).unwrap();
        if rate.is_none() && RATE_ONE.hit(g) {
            rate = Some(match g.split_once('.') {
                Some((w, f)) => format!("{}.{f}", w.parse::<i64>().unwrap()),
                None => format!("{}.0", g.parse::<i64>().unwrap()),
            });
        }
    } else if let Some(m2) = RATE_BARE.caps(h) {
        rate = parse::parse_rate(group(&m2, 1), 3).unwrap();
    }
    let base = TAX_ON.caps(h).and_then(|mb| lp(group(&mb, 1), false).0);
    let n = r.taxes.len() as i64 + 1;
    r.set_tax(n, (rate, signed(ln), base));
}

fn signed(ln: &Line) -> Option<Cents> {
    ln.amount.map(|a| if ln.neg { -a } else { a })
}

fn ident_into(r: &mut Reading, ln: &Line) {
    let s = &ln.u;
    if let Some(m) = STORE_NO.caps(s).or_else(|| STORE_AT.caps(s)) {
        r.ident.setdefault("store_number", group(&m, 1).to_string());
    }
    parse::parse_dt(r, s);
    if let Some(m) = STATE_ZIP.caps(s)
        && US_STATES.contains(&group(&m, 1))
    {
        r.ident.setdefault("state", group(&m, 1).to_string());
        r.ident.setdefault("zip", group(&m, 2).to_string());
    }
}

fn flag_tok(tok: &str, pack: &Value) -> String {
    let t = py::strip(tok)
        .split(py::isspace)
        .filter(|x| !x.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    if !pack_flags(pack, "letters").is_empty() {
        return t;
    }
    if t.replace(' ', "").chars().count() <= 2 {
        t
    } else {
        String::new()
    }
}

fn summary_words(pack: &Value) -> Vec<String> {
    let mut out: Vec<String> = vec![];
    for c in pack
        .get("checksums")
        .and_then(|c| c.as_array())
        .into_iter()
        .flatten()
    {
        for key in ["total", "parts", "printed"] {
            for w in strs(c.get(key)) {
                if !out.contains(&w) {
                    out.push(w);
                }
            }
        }
    }
    out.sort_by_key(|w| std::cmp::Reverse(w.chars().count()));
    out
}

fn generic_tender(u: &str) -> bool {
    GENERIC_TENDER.hit(u)
}

fn detail(u: &str) -> bool {
    DETAIL.hit(u) || DETAIL_CARD.hit(u)
}

fn has_flags(pack: &Value) -> bool {
    truthy(pack.get("flags"))
}

fn fs_of(flag: &str) -> bool {
    flag.to_ascii_uppercase().replace(' ', "").contains('F')
}

pub fn assemble(engine: &str, lines: &[String], pack_name: &str) -> Reading {
    let pack = load_pack(pack_name);
    let mut r = Reading::new(engine, pack_name, lines);
    r.grammar = "v2".into();
    r.pack_version = Some(pack.get("version").and_then(|v| v.as_i64()).unwrap_or(1));
    let mut kinds = classify(lines, pack);
    let mut types: Vec<String> = vec![];
    let mut pending: Option<usize> = None;
    let mut last_item_k: i64 = -10;
    let rdisc_words = words(pack, "receipt_discount");
    let mut prev_tender = String::new();
    let mut fuel: Option<usize> = None;
    let summary = summary_words(pack);
    for k in 0..kinds.len() {
        let ki = k as i64;
        let ln = kinds[k].clone();
        ident_into(&mut r, &ln);
        let mut t = ln.kind;
        match ln.kind {
            "name" => {
                pending = Some(k);
                t = "item";
            }
            "codeprice" => {
                t = "other";
                if let Some(p) = pending.filter(|&p| p + 1 == k) {
                    let nl = &kinds[p];
                    let fl = ln
                        .flag
                        .as_deref()
                        .filter(|f| !f.is_empty())
                        .map_or(String::new(), |f| flag_tok(f, pack));
                    r.items.push(Item {
                        desc: nl.u.clone(),
                        raw: format!("{}\n{}", nl.u, ln.u),
                        price: ln.amount,
                        flag: Some(fl),
                        code: Some(ln.head.clone()),
                        ..Item::default()
                    });
                    last_item_k = ki;
                    pending = None;
                }
            }
            "fuel" => {
                t = "item";
                let lead = match LEAD_COUNT.first_end(&ln.u) {
                    Some((_, e)) => &ln.u[e..],
                    None => &ln.u[..],
                };
                let first = match FUEL_CUT.first_end(lead) {
                    Some((s, _)) => &lead[..s],
                    None => lead,
                };
                let desc = first.trim();
                r.items.push(Item {
                    desc: if desc.is_empty() {
                        ln.u.clone()
                    } else {
                        desc.into()
                    },
                    raw: ln.u.clone(),
                    ..Item::default()
                });
                fuel = Some(r.items.len() - 1);
                last_item_k = ki;
            }
            "weight" => {
                let mut at = None;
                if let Some(p) = pending.filter(|&p| p + 1 == k) {
                    let nl = &kinds[p];
                    let (mut desc, mut nflag) = (nl.u.clone(), None);
                    if let Some(mb) = BEFORE_FLAG.caps(&nl.c) {
                        let f = group(&mb, 1);
                        if pack_flags(pack, "before_price").iter().any(|b| b == f) {
                            desc = nl.u[..mb.get(0).unwrap().start()].trim().to_string();
                            nflag = Some(f.to_string());
                        }
                    }
                    let fs = nflag.as_deref().is_some_and(|f| f.contains('F'));
                    r.items.push(Item {
                        desc,
                        raw: format!("{}\n{}", nl.u, ln.u),
                        flag: Some(nflag.unwrap_or_default()),
                        fs,
                        ..Item::default()
                    });
                    at = Some(r.items.len() - 1);
                    last_item_k = ki;
                    pending = None;
                } else if !r.items.is_empty() && ki - last_item_k <= 2 {
                    let it = r.items.last_mut().unwrap();
                    it.raw = format!("{}\n{}", it.raw, ln.u);
                    at = Some(r.items.len() - 1);
                }
                if let Some(i) = at {
                    let it = &mut r.items[i];
                    weight_into(it, &ln.u);
                    if ln.amount.is_some() && it.price.is_none() {
                        it.price = signed(&ln);
                    }
                    if let Some(f) = ln.flag.as_deref().filter(|f| !f.is_empty())
                        && it.flag.as_deref().is_none_or(str::is_empty)
                    {
                        let fl = flag_tok(f, pack);
                        it.fs = fs_of(&fl);
                        it.flag = Some(fl);
                    }
                    last_item_k = ki;
                }
            }
            "item" => {
                pending = None;
                let fl = ln
                    .flag
                    .as_deref()
                    .filter(|f| !f.is_empty())
                    .map_or(String::new(), |f| flag_tok(f, pack));
                let mut desc = ln.head.trim_matches([' ', '-', ':']).to_string();
                if let Some(nxt) = kinds.get(k + 1)
                    && CODE_FIRST.hit(&ln.head)
                    && nxt.kind == "other"
                    && nxt.amount.is_none()
                    && name_like(nxt)
                    && footer_kind(nxt, pack).is_none()
                {
                    desc = nxt.u.clone();
                    t = "other";
                    kinds[k + 1].kind = "desc";
                }
                let fs = has_flags(pack) && fs_of(&fl);
                r.items.push(Item {
                    desc,
                    raw: ln.u.clone(),
                    price: signed(&ln),
                    flag: Some(fl),
                    fs,
                    ..Item::default()
                });
                last_item_k = ki;
            }
            "discount" => {
                let amount = ln.amount.unwrap();
                let to_receipt = has_word(&ln.head, &rdisc_words)
                    || r.items.is_empty()
                    || ki - last_item_k > 2
                    || r.items
                        .last()
                        .is_some_and(|it| it.price.is_some_and(|p| amount > p - it.disc));
                if to_receipt {
                    r.rdisc += amount;
                } else {
                    let it = r.items.last_mut().unwrap();
                    it.disc += amount;
                    it.raw = format!("{}\n{}", it.raw, ln.u);
                    last_item_k = ki;
                }
            }
            "promo" => {
                if let Some(a) = ln.amount {
                    if let Some(key) = summary.iter().find(|w| ln.u.contains(w.as_str())) {
                        r.summary.set(key, a);
                    } else if ki - last_item_k <= 2 && !r.items.is_empty() {
                        r.notes_cents += a;
                        last_item_k = ki;
                    }
                } else if let Some(nxt) = kinds
                    .get(k + 1)
                    .filter(|n| n.amount.is_some() && n.head.is_empty())
                {
                    let a = nxt.amount.unwrap();
                    if let Some(key) = summary.iter().find(|w| ln.u.contains(w.as_str())) {
                        r.summary.set(key, a);
                    }
                    kinds[k + 1].kind = "promo";
                }
            }
            "desc" => t = "item",
            "subtotal" => {
                r.subtotal = signed(&ln);
                if let Some(f) = fuel.filter(|&f| r.items[f].price.is_none() && GAS.hit(&ln.u)) {
                    r.items[f].price = r.subtotal;
                }
            }
            "tax" => tax_into(&mut r, &ln),
            "total" => {
                r.total = signed(&ln);
                if let Some(f) = fuel.filter(|&f| r.items[f].price.is_none() && r.items.len() == 1)
                {
                    r.items[f].price = r.total;
                }
            }
            "count" => {
                let h = if ln.head.is_empty() { &ln.u } else { &ln.head };
                r.sold = COUNT.caps(h).map(|m| group(&m, 2).parse().unwrap());
                t = "other";
            }
            "payment" => {
                let v = signed(&ln).unwrap();
                if CHANGE.hit(&ln.u) && !ln.u.contains("CHARGE") {
                    r.change = Some(v);
                } else if CASH_BACK.hit(&ln.u) {
                    r.cash_back = Some(v);
                } else if !detail(&ln.u)
                    && !(r.tenders.last().is_some_and(|x| x.1 == v) && generic_tender(&prev_tender))
                {
                    let kind = TENDER_WORDS
                        .iter()
                        .find(|w| ln.u.contains(*w))
                        .copied()
                        .unwrap_or(if ln.u.contains("CASH") {
                            "CASH"
                        } else {
                            "CARD"
                        });
                    r.tenders.push((kind.into(), v));
                    prev_tender = ln.u.clone();
                }
            }
            _ => {}
        }
        types.push(t.to_string());
    }
    r.types = Some(types);
    r.items.retain(|it| it.price.is_some());
    r
}

pub fn pack_checks(r: &Reading, pack_name: &str) -> Vec<String> {
    let pack = load_pack(pack_name);
    let s = &r.summary;
    let item_disc: Cents = r.items.iter().map(|it| it.disc).sum();
    let mut fails = vec![];
    for c in pack
        .get("checksums")
        .and_then(|c| c.as_array())
        .into_iter()
        .flatten()
    {
        let name = c["name"].as_str().unwrap().to_string();
        if c.get("parts").is_some() {
            let tot = strs(c.get("total")).iter().find_map(|w| s.get(w).copied());
            let parts: Vec<Cents> = strs(c.get("parts"))
                .iter()
                .filter_map(|w| s.get(w).copied())
                .collect();
            if let Some(tot) = tot
                && !parts.is_empty()
                && parts.iter().copied().sum::<Cents>() != tot
            {
                fails.push(name);
            }
            continue;
        }
        let Some(got) = strs(c.get("printed"))
            .iter()
            .find_map(|w| s.get(w).copied())
        else {
            continue;
        };
        let want = match c["equals"].as_str() {
            Some("receipt_discounts") => Some(r.rdisc),
            Some("item_discounts+notes") => Some(item_disc + r.notes_cents),
            _ => None,
        };
        if want.is_some_and(|w| w != got) {
            fails.push(name);
        }
    }
    fails
}

pub fn parse_v2(engine: &str, lines: &[String], template: Option<&str>) -> Reading {
    let t = template.unwrap_or_else(|| template_of(lines));
    if V1_TEMPLATES.contains(&t) {
        let mut r = parse::parse(engine, lines, Some(t));
        r.grammar = "v1".into();
        return r;
    }
    assemble(engine, lines, t)
}

pub fn legacy_desc(raw_text: Option<&str>) -> String {
    let first = parse::norm(raw_text.unwrap_or("").split('\n').next().unwrap_or(""));
    let (v, ps, _) = lp(&first, false);
    parse::normalize_desc(if v.is_some() && ps > 0 {
        &first[..ps as usize]
    } else {
        ""
    })
}
